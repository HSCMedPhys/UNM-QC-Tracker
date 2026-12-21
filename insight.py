"""Early warnings: trend forecasts that flag a measurement heading for its limit before it gets there.

For each scored automated measurement, the last results (up to `N_POINTS`, within `WINDOW_DAYS`) are
fitted with a straight line against time. A forecast is reported only when

  * the slope is statistically clear (|slope| > 3 standard errors), so ordinary scatter is ignored, and
  * the fitted line reaches the next limit (warn, or fail if already in warning) within `horizon` days.

This is deliberately conservative: it is meant to give the physicist a few days' notice of a slow drift
(CT number, SUV, central frequency, uniformity), not to second-guess single results, which the tolerance
and control-chart rules already cover.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta

from . import spc

N_POINTS = 10
MIN_POINTS = 5
WINDOW_DAYS = 90


def _limits(mdef, baseline: float | None) -> list[tuple[str, str, float]]:
    """(level, side, value) for each limit of the metric. side is 'high' or 'low'."""
    out = []
    if mdef.nominal is not None:
        for level, d in (("warn", mdef.warn), ("fail", mdef.fail)):
            if d is not None:
                out += [(level, "high", mdef.nominal + d), (level, "low", mdef.nominal - d)]
    elif mdef.baseline and baseline is not None:
        rel = mdef.baseline.get("relative", False)
        for level in ("warn", "fail"):
            d = mdef.baseline.get(level)
            if d is not None:
                dd = d * abs(baseline) if rel else d
                out += [(level, "high", baseline + dd), (level, "low", baseline - dd)]
    for level, side, v in (("warn", "low", mdef.warn_low), ("warn", "high", mdef.warn_high),
                           ("fail", "low", mdef.fail_low), ("fail", "high", mdef.fail_high)):
        if v is not None:
            out.append((level, side, float(v)))
    return out


def fit(points: list[tuple[datetime, float]]):
    """Least-squares line v = a + b * t (t in days from the last point). Returns (a, b, se_b) or None."""
    if len(points) < MIN_POINTS:
        return None
    t_last = points[-1][0]
    ts = [(t - t_last).total_seconds() / 86400 for t, _ in points]
    vs = [v for _, v in points]
    n = len(ts)
    mt, mv = sum(ts) / n, sum(vs) / n
    sxx = sum((t - mt) ** 2 for t in ts)
    if sxx <= 0 or (max(ts) - min(ts)) < 2:
        return None
    b = sum((t - mt) * (v - mv) for t, v in zip(ts, vs)) / sxx
    a = mv - b * mt
    resid = [v - (a + b * t) for t, v in zip(ts, vs)]
    s2 = sum(r * r for r in resid) / (n - 2) if n > 2 else 0.0
    se_b = math.sqrt(s2 / sxx) if s2 > 0 else 0.0
    return a, b, se_b


def forecast_metric(points, mdef, baseline=None, horizon: float = 21.0) -> dict | None:
    f = fit(points)
    if f is None:
        return None
    a, b, se_b = f
    if b == 0 or (se_b > 0 and abs(b) < 3 * se_b):
        return None
    lims = _limits(mdef, baseline)
    if not lims:
        return None
    now_v = a
    side = "high" if b > 0 else "low"

    def outside(level):
        for lv, sd, v in lims:
            if lv == level and ((sd == "high" and now_v > v) or (sd == "low" and now_v < v)):
                return True
        return False

    if outside("fail"):
        return None   # already failing: the tolerance check reports it
    target = "fail" if outside("warn") else "warn"
    cands = [v for lv, sd, v in lims if lv == target and sd == side]
    if not cands:
        if target == "warn":
            target = "fail"
            cands = [v for lv, sd, v in lims if lv == "fail" and sd == side]
        if not cands:
            return None
    limit = min(cands) if side == "high" else max(cands)
    days = (limit - a) / b
    if days <= 0 or days > horizon:
        return None
    return {"fitted_now": now_v, "slope_per_week": b * 7, "limit": limit, "level": target, "days": days,
            "n": len(points)}


def forecasts(db, cfg, scanner_ids, now: datetime, horizon: float = 21.0) -> list[dict]:
    from .db import Baseline
    out = []
    for sid in scanner_ids:
        s = cfg.scanners.get(sid)
        if not s:
            continue
        for pid in s.protocols:
            p = cfg.protocols.get(pid)
            if not p or p.kind != "image":
                continue
            for key, mdef in p.metrics.items():
                if not mdef.scored or mdef.manual:
                    continue
                rows = spc.history(db, sid, pid, key, since=now - timedelta(days=WINDOW_DAYS))[-N_POINTS:]
                if len(rows) < MIN_POINTS or rows[-1][1] < now - timedelta(days=14):
                    continue
                b = db.query(Baseline).filter_by(scanner_id=sid, protocol_id=pid, metric_key=key).one_or_none()
                fc = forecast_metric([(r[1], r[2]) for r in rows], mdef, b.value if b else None, horizon)
                if fc:
                    fc["days"] = max(0.0, fc["days"] - (now - rows[-1][1]).total_seconds() / 86400)
                    out.append({**fc, "scanner": s, "protocol": p.name, "metric": mdef.label, "units": mdef.units,
                                "session": rows[-1][0], "when": rows[-1][1], "last_value": rows[-1][2]})
    out.sort(key=lambda x: x["days"])
    return out
