"""Build-your-own dashboard tiles.

A tile is a small saved spec on a person's dashboard view:

    {"kind": "status_bar", "title": "CT results", "modalities": ["CT"], "scanners": [], "days": 90,
     "metric": "ct_water:water_hu", "status": "fail", "size": "normal"}

Number tiles are rendered as HTML.  Chart tiles are computed here into Chart.js-ready data (labels, datasets,
axis titles and a click target for every point) and embedded in the page, so the browser needs no extra request
and nothing is fetched from outside the server.
"""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from .. import records, spc
from ..db import QCSession, ServiceEvent
from ..records import WHEN, due_status

STAT_KINDS = {
    "results": "Number of results (choose pass, warning, fail or all)",
    "pass_rate": "Pass rate (%)",
    "overdue": "Tests due or overdue now",
    "unreviewed": "Warnings and failures not yet signed off",
    "open_faults": "Open faults in the service log",
    "latest": "Latest value of a measurement, per machine",
}
CHART_KINDS = {
    "status_bar": "Bar: pass / warning / fail count per machine",
    "status_mix": "Doughnut: share of pass / warning / fail",
    "pass_rate_trend": "Line: weekly pass rate per machine",
    "measurement_trend": "Line: one measurement over time, machines overlaid",
    "histogram": "Histogram: spread of one measurement's values",
    "compliance": "Bar: % of scheduled QC performed per machine",
    "fix_time": "Bar: median hours from failure to correction per machine",
}
KINDS = {**STAT_KINDS, **CHART_KINDS}
NEEDS_METRIC = {"latest", "measurement_trend", "histogram"}
STATUS_COLORS = {"pass": "#2e7d4f", "warn": "#c27c0e", "fail": "#b8322a", "error": "#7a1f1a", "info": "#0f6f6a"}
PALETTE = ["#0f6f6a", "#b8322a", "#2e7d4f", "#c27c0e", "#6d3fa8", "#0f9aa8", "#c2410c", "#64748b"]
MAX_SERIES = 8


def clean(spec: dict, cfg) -> dict | None:
    kind = spec.get("kind")
    if kind not in KINDS:
        return None
    out = {"kind": kind, "title": str(spec.get("title") or "")[:60],
           "modalities": [m for m in spec.get("modalities") or [] if isinstance(m, str)][:20],
           "scanners": [s for s in spec.get("scanners") or [] if s in cfg.scanners][:40],
           "days": int(spec.get("days")) if str(spec.get("days", "")).isdigit() and 1 <= int(spec["days"]) <= 730 else 90,
           "metric": str(spec.get("metric") or "")[:120],
           "status": spec.get("status") if spec.get("status") in ("pass", "warn", "fail", "all") else "fail",
           "size": spec.get("size") if spec.get("size") in ("normal", "wide") else "normal"}
    if kind in NEEDS_METRIC and ":" not in out["metric"]:
        return None
    return out


def default_title(t: dict, cfg) -> str:
    if t["title"]:
        return t["title"]
    base = KINDS[t["kind"]].split(":")[-1].split("(")[0].strip()
    if t["kind"] == "results":
        base = {"all": "All results", "pass": "Passing results", "warn": "Warnings", "fail": "Failures"}[t["status"]]
    if t["kind"] in NEEDS_METRIC:
        base = metric_label(cfg, t["metric"]) or base
    return base[0].upper() + base[1:]


def metric_label(cfg, fam_key: str) -> str:
    fam, _, key = fam_key.partition(":")
    for s in cfg.scanners.values():
        for pid in s.protocols:
            p = cfg.protocols[pid]
            if (p.analysis if p.kind == "image" else p.id) == fam and key in p.metrics:
                m = p.metrics[key]
                return f"{m.label} ({m.units})" if m.units else m.label
    return ""


def metric_choices(cfg, scanners) -> dict:
    """fam:key -> label, for measurements found on the given machines (pass/fail items excluded)."""
    out = {}
    for s in scanners:
        for pid in s.protocols:
            p = cfg.protocols[pid]
            pf = {i.get("key") for i in (p.items or []) if isinstance(i, dict) and i.get("type") == "passfail"}
            fam = p.analysis if p.kind == "image" else p.id
            for k, m in p.metrics.items():
                if k not in pf:
                    out.setdefault(f"{fam}:{k}", (f"{m.label} ({m.units})" if m.units else m.label) + f" — {p.name}")
    return dict(sorted(out.items(), key=lambda kv: kv[1]))


def _scope(t: dict, view: dict, cfg, in_view, site: str = "") -> list:
    machines = [s for s in cfg.scanners.values() if s.active and (not site or s.site == site)]
    if t["scanners"]:
        return [s for s in machines if s.id in t["scanners"]]
    if t["modalities"]:
        return [s for s in machines if s.modality in t["modalities"]]
    return [s for s in machines if in_view(view, s)]


def _series(cfg, scanners, fam_key):
    fam, _, key = fam_key.partition(":")
    out = []
    for s in scanners:
        for pid in s.protocols:
            p = cfg.protocols[pid]
            if (p.analysis if p.kind == "image" else p.id) == fam and key in p.metrics:
                out.append((s, p, key))
    return out


def compute(db, cfg, t: dict, view: dict, now: datetime, in_view, site: str = "") -> dict:
    scanners = _scope(t, view, cfg, in_view, site)
    ids = [s.id for s in scanners]
    since = now - timedelta(days=t["days"])
    title = default_title(t, cfg)
    sub = f"last {t['days']} days" if t["kind"] not in ("overdue", "open_faults", "latest") else ""
    res = {"kind": t["kind"], "title": title, "sub": sub, "n_machines": len(scanners), "size": t["size"]}
    sessions = []
    if t["kind"] in ("results", "pass_rate", "status_bar", "status_mix", "pass_rate_trend"):
        sessions = (db.query(QCSession.id, QCSession.scanner_id, QCSession.status, WHEN)
                    .filter(QCSession.scanner_id.in_(ids), QCSession.voided.is_(False), WHEN >= since).all())

    def bucket(st):
        return "fail" if st in ("fail", "error") else ("warn" if st == "warn" else "pass")

    k = t["kind"]
    if k == "results":
        n = sum(1 for x in sessions if t["status"] == "all" or bucket(x.status) == t["status"])
        res.update(value=n, tone=("hot" if n and t["status"] in ("fail", "warn") else ""), url="/#review")
    elif k == "pass_rate":
        n = len(sessions)
        ok = sum(1 for x in sessions if bucket(x.status) == "pass")
        res.update(value=f"{100 * ok / n:.0f}%" if n else "—", detail=f"{ok} of {n} results passed",
                   tone=("hot" if n and ok / n < 0.9 else ""), url="/corrective-actions")
    elif k == "overdue":
        n = 0
        for s in scanners:
            for pid in s.protocols:
                p = cfg.protocols[pid]
                last = (db.query(QCSession).filter_by(scanner_id=s.id, protocol_id=pid, voided=False)
                        .order_by(WHEN.desc()).first())
                if due_status(p, last.when if last else None, now, s.operating_days) in ("due", "overdue"):
                    n += 1
        res.update(value=n, tone="hot" if n else "", url="/#machines")
    elif k == "unreviewed":
        n = (db.query(QCSession).filter(QCSession.scanner_id.in_(ids), QCSession.voided.is_(False),
                                        QCSession.status.in_(["fail", "error", "warn"]),
                                        QCSession.reviewed_at.is_(None), WHEN >= since).count())
        res.update(value=n, tone="hot" if n else "", url="/#review")
    elif k == "open_faults":
        n = (db.query(ServiceEvent).filter(ServiceEvent.scanner_id.in_(ids), ServiceEvent.resolved_at.is_(None)).count())
        res.update(value=n, tone="hot" if n else "", url="/service")
    elif k == "latest":
        rows = []
        for s, p, key in _series(cfg, scanners, t["metric"])[:MAX_SERIES]:
            h = spc.history(db, s.id, p.id, key)
            if h:
                sid_, when, v = h[-1]
                m = db.get(QCSession, sid_)
                st = next((x.status for x in m.measurements if x.metric_key == key), "info") if m else "info"
                rows.append({"name": s.name, "value": v, "units": p.metrics[key].units, "when": when,
                             "status": st, "url": f"/sessions/{sid_}"})
        res.update(rows=rows)
    elif k == "status_bar":
        cnt = defaultdict(Counter)
        for x in sessions:
            cnt[x.scanner_id][bucket(x.status)] += 1
        names = [s for s in scanners if cnt[s.id]] or scanners
        res["chart"] = {"type": "bar", "stacked": True, "x": "Machine", "y": "Number of results",
                        "labels": [s.name for s in names],
                        "datasets": [{"label": lab, "data": [cnt[s.id][st] for s in names],
                                      "color": STATUS_COLORS[st], "links": [f"/scanners/{s.id}" for s in names]}
                                     for st, lab in (("pass", "Pass"), ("warn", "Warning"), ("fail", "Fail / error"))]}
    elif k == "status_mix":
        c = Counter(bucket(x.status) for x in sessions)
        res["chart"] = {"type": "doughnut", "labels": ["Pass", "Warning", "Fail / error"],
                        "datasets": [{"label": "Results", "data": [c["pass"], c["warn"], c["fail"]],
                                      "colors": [STATUS_COLORS["pass"], STATUS_COLORS["warn"], STATUS_COLORS["fail"]],
                                      "links": ["/", "/#review", "/corrective-actions"]}]}
    elif k == "pass_rate_trend":
        start = (since - timedelta(days=since.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        weeks = []
        d = start
        while d <= now:
            weeks.append(d)
            d += timedelta(days=7)
        per = defaultdict(lambda: defaultdict(Counter))
        for x in sessions:
            wk = int((x[3] - start).days // 7)
            per[x.scanner_id][wk][bucket(x.status)] += 1
        ds = []
        for i, s in enumerate([s for s in scanners if per[s.id]][:MAX_SERIES]):
            data = []
            for w in range(len(weeks)):
                c = per[s.id][w]
                n = sum(c.values())
                data.append(round(100 * c["pass"] / n, 1) if n else None)
            ds.append({"label": s.name, "data": data, "color": PALETTE[i % len(PALETTE)],
                       "links": [f"/reviews/{s.id}?period=week&d={w:%Y-%m-%d}" for w in weeks]})
        res["chart"] = {"type": "line", "x": "Week starting", "y": "Pass rate (%)", "ymin": 0, "ymax": 100,
                        "labels": [f"{w:%m-%d}" for w in weeks], "datasets": ds}
    elif k == "measurement_trend":
        ds = []
        for i, (s, p, key) in enumerate(_series(cfg, scanners, t["metric"])[:MAX_SERIES]):
            h = spc.history(db, s.id, p.id, key, since=since)
            ds.append({"label": s.name, "color": PALETTE[i % len(PALETTE)],
                       "points": [{"x": w.timestamp() * 1000, "y": v} for _, w, v in h],
                       "links": [f"/sessions/{sid_}" for sid_, _, _ in h]})
        res["chart"] = {"type": "scatter_line", "x": "Date acquired", "y": metric_label(cfg, t["metric"]),
                        "datasets": ds}
    elif k == "histogram":
        ser = []
        for s, p, key in _series(cfg, scanners, t["metric"])[:MAX_SERIES]:
            vals = [v for _, _, v in spc.history(db, s.id, p.id, key, since=since)]
            if vals:
                ser.append((s, vals))
        allv = [v for _, vals in ser for v in vals]
        if allv:
            lo, hi = min(allv), max(allv)
            nb = 12
            width = (hi - lo) / nb or 1.0
            edges = [lo + i * width for i in range(nb + 1)]
            labels = [f"{edges[i]:.4g}–{edges[i + 1]:.4g}" for i in range(nb)]
            ds = []
            for i, (s, vals) in enumerate(ser):
                c = [0] * nb
                for v in vals:
                    c[min(int((v - lo) / width), nb - 1)] += 1
                ds.append({"label": s.name, "data": c, "color": PALETTE[i % len(PALETTE)],
                           "links": [f"/scanners/{s.id}"] * nb})
            res["detail"] = f"{len(allv)} results · mean {statistics.fmean(allv):.4g}" + (
                f" · SD {statistics.stdev(allv):.3g}" if len(allv) > 1 else "")
        else:
            labels, ds = [], []
        res["chart"] = {"type": "bar", "stacked": True, "x": metric_label(cfg, t["metric"]), "y": "Number of results",
                        "labels": labels, "datasets": ds}
    elif k == "compliance":
        labels, data, links = [], [], []
        for s in scanners:
            comp = records.compliance(db, cfg, s.id, since, now)
            exp = sum(p["expected"] for p in comp["protocols"])
            done = sum(p["performed"] for p in comp["protocols"])
            if exp:
                labels.append(s.name)
                data.append(round(100 * done / exp, 1))
                links.append(f"/reviews/{s.id}?period=month")
        res["chart"] = {"type": "bar", "x": "Machine", "y": "Scheduled QC performed (%)", "ymin": 0, "ymax": 100,
                        "labels": labels, "datasets": [{"label": "Performed", "data": data, "color": PALETTE[0],
                                                        "links": links}]}
    elif k == "fix_time":
        ca = records.corrective_actions(db, cfg, ids, since, now + timedelta(seconds=1))
        per = defaultdict(list)
        for r in ca["rows"]:
            if r["hours"] is not None:
                per[r["session"].scanner_id].append(r["hours"])
        names = [s for s in scanners if per[s.id]]
        res["chart"] = {"type": "bar", "x": "Machine", "y": "Median hours to correct",
                        "labels": [s.name for s in names],
                        "datasets": [{"label": "Median hours", "data": [round(statistics.median(per[s.id]), 1) for s in names],
                                      "color": STATUS_COLORS["fail"],
                                      "links": [f"/corrective-actions?equipment={s.id}" for s in names]}]}
        res["detail"] = f"{ca['n']} failures, {ca['open']} still open"
    return res
