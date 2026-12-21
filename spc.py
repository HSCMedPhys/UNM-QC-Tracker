"""Statistical process control: control limits from each machine's own history.

Tolerances (pass / warn / fail) say whether a result is acceptable. Control limits say whether a
result is *unusual for this machine*: mean ± 3 SD of a reference set of results, by default the
first 20 results after the baseline was set (or the first 20 ever). A drift inside tolerance but
outside the machine's normal scatter is often the first sign of a problem.

Rules flagged (Western Electric / Nelson):
  1. one point beyond 3 SD
  2. 2 of 3 consecutive points beyond 2 SD on the same side
  3. 8 consecutive points on the same side of the mean (shift), averaging at least 1 SD from it
  4. 6 consecutive points steadily increasing or decreasing (trend), changing by at least 2 SD

Rules 3 and 4 carry a minimum size so that tiny, physically meaningless shifts in very stable
measurements do not raise alarms; the SD itself has a floor (sd_floor) for the same reason.
"""
from __future__ import annotations

import statistics
from datetime import datetime

from sqlalchemy import func

from .db import Baseline, Measurement, QCSession

N_REFERENCE = 20
MIN_REFERENCE = 8
WHEN = func.coalesce(QCSession.acquired_at, QCSession.received_at)

RULES = {1: "beyond 3 SD", 2: "2 of 3 beyond 2 SD", 3: "8 in a row on one side (shift)",
         4: "6 in a row rising/falling (trend)"}


def history(db, scanner: str, protocol: str, metric: str, since: datetime | None = None):
    q = (db.query(QCSession.id, WHEN, Measurement.value)
         .join(Measurement, Measurement.session_id == QCSession.id)
         .filter(QCSession.scanner_id == scanner, QCSession.protocol_id == protocol,
                 QCSession.voided.is_(False), Measurement.metric_key == metric, Measurement.value.isnot(None)))
    if since is not None:
        q = q.filter(WHEN >= since)
    return q.order_by(WHEN).all()


def sd_floor(mdef, mean: float) -> float:
    """Smallest SD used for control limits.

    A quantised or very stable measurement (e.g. phantom diameter to the pixel) can have an SD near zero,
    which would make every later result "unusual". The floor is 5 % of the tolerance half-width, so a
    3 SD band is never narrower than 15 % of the allowed range; without tolerances, 0.1 % of the mean.
    """
    if mdef is not None:
        if mdef.nominal is not None and mdef.fail is not None:
            return 0.05 * mdef.fail
        if mdef.fail_low is not None and mdef.fail_high is not None:
            return 0.05 * (mdef.fail_high - mdef.fail_low) / 2
        if mdef.baseline and mdef.baseline.get("fail") is not None:
            f = float(mdef.baseline["fail"])
            return 0.05 * (f * abs(mean) if mdef.baseline.get("relative") else f)
        for lim in (mdef.fail_low, mdef.fail_high, mdef.warn_low, mdef.warn_high):
            if lim is not None and lim != mean:
                return 0.05 * abs(lim - mean)
    return 0.001 * abs(mean) or 1e-9


def limits(db, scanner: str, protocol: str, metric: str, n: int = N_REFERENCE, mdef=None) -> dict | None:
    b = db.query(Baseline).filter_by(scanner_id=scanner, protocol_id=protocol, metric_key=metric).one_or_none()
    ref = history(db, scanner, protocol, metric, since=b.set_at.replace(hour=0, minute=0, second=0) if b else None)
    if len(ref) < MIN_REFERENCE and b:
        ref = history(db, scanner, protocol, metric)
    ref = ref[:n]
    if len(ref) < MIN_REFERENCE:
        return None
    vals = [r[2] for r in ref]
    mean = statistics.fmean(vals)
    sd = max(statistics.stdev(vals), sd_floor(mdef, mean))
    return {"mean": mean, "sd": sd, "ucl": mean + 3 * sd, "lcl": mean - 3 * sd, "n": len(vals),
            "from": ref[0][1], "to": ref[-1][1]}


def signals(values: list[float], lim: dict | None) -> list[list[int]]:
    """For each point, the list of rule numbers it triggers."""
    out = [[] for _ in values]
    if not lim:
        return out
    m, sd = lim["mean"], lim["sd"]
    z = [(v - m) / sd for v in values]
    for i, zi in enumerate(z):
        if abs(zi) > 3:
            out[i].append(1)
        if i >= 2:
            w = z[i - 2:i + 1]
            for side in (1, -1):
                if sum(1 for x in w if x * side > 2) >= 2 and zi * side > 2:
                    out[i].append(2)
        if i >= 7:
            w = z[i - 7:i + 1]
            if (all(x > 0 for x in w) or all(x < 0 for x in w)) and abs(sum(w) / len(w)) >= 1.0:
                out[i].append(3)
        if i >= 5:
            w = values[i - 5:i + 1]
            if ((all(b > a for a, b in zip(w, w[1:])) or all(b < a for a, b in zip(w, w[1:])))
                    and abs(w[-1] - w[0]) >= 2 * sd):
                out[i].append(4)
    return out


def recent_signals(db, cfg, scanner_id: str, since: datetime) -> list[dict]:
    """Points in the window that break a control rule, newest first (one entry per session+metric)."""
    s = cfg.scanners.get(scanner_id)
    found = []
    if not s:
        return found
    for pid in s.protocols:
        p = cfg.protocols.get(pid)
        if not p:
            continue
        types = {i.get("key"): i.get("type") for i in (p.items or [])}
        for key, mdef in p.metrics.items():
            if not suitable(p, mdef, types.get(key)):
                continue
            lim = limits(db, scanner_id, pid, key, mdef=mdef)
            if not lim:
                continue
            rows = history(db, scanner_id, pid, key)
            if len({round(r[2], 6) for r in rows[-N_REFERENCE:]}) <= 3:
                continue   # ordinal / quantised (e.g. hole size, pass = 1): control-chart rules do not apply
            sig = signals([r[2] for r in rows], lim)
            for r, rules in zip(rows, sig):
                if rules and r[1] >= since:
                    found.append({"session": r[0], "when": r[1], "protocol": p.name, "metric": mdef.label,
                                  "value": r[2], "rules": [RULES[x] for x in rules], "mean": lim["mean"],
                                  "sd": lim["sd"], "units": mdef.units})
    found.sort(key=lambda x: x["when"], reverse=True)
    return found


def suitable(protocol, mdef, item_type=None) -> bool:
    """Control-chart rules suit continuous measurements with real tolerances, not checkboxes or sanity bounds."""
    if not mdef.scored or item_type in ("passfail", "choice", "text"):
        return False
    if protocol.kind == "form":
        return any(v is not None for v in (mdef.nominal, mdef.warn_low, mdef.warn_high, mdef.baseline))
    return True


def grouped_signals(db, cfg, scanner_id: str, since: datetime) -> list[dict]:
    """One entry per machine + measurement: the newest flagged point and how many were flagged."""
    out = {}
    for g in recent_signals(db, cfg, scanner_id, since):
        k = (g["protocol"], g["metric"])
        if k not in out:
            out[k] = {**g, "count": 1}
        else:
            out[k]["count"] += 1
            out[k]["rules"] = sorted(set(out[k]["rules"]) | set(g["rules"]))
    return list(out.values())
