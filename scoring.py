"""Score measured values against protocol tolerances."""
from __future__ import annotations

import copy

from .config import TOLERANCE_FIELDS, MetricDef

CONTEXT_LABELS = {"3t": "3 T limits", "low_field": "below 1.5 T limits",
                  "processed": "processed image: baseline-only limits"}


def contexts(header: dict | None) -> list[str]:
    """Which alternative limit sets apply to a session, from its DICOM header."""
    h = header or {}
    out = []
    try:
        b0 = float(h.get("MagneticFieldStrength")) if h.get("MagneticFieldStrength") not in (None, "") else None
    except (TypeError, ValueError):
        b0 = None
    if b0 is not None:
        if b0 >= 2.5:
            out.append("3t")
        elif b0 < 1.4:
            out.append("low_field")
    if str(h.get("PresentationIntentType", "")).upper() == "FOR PRESENTATION" or h.get("_processed_roles"):
        out.append("processed")
    return out


def effective(metric: MetricDef, ctx: list[str]) -> tuple[MetricDef, str | None]:
    """The metric with the limits of the first matching context applied (all tolerance fields replaced)."""
    for c in ctx:
        alt = (metric.when or {}).get(c)
        if alt:
            m = copy.copy(metric)
            for f in TOLERANCE_FIELDS:
                setattr(m, f, None)
            for f, v in alt.items():
                if f in TOLERANCE_FIELDS:
                    setattr(m, f, v)
            return m, c
    return metric, None

ORDER = {"pass": 0, "info": 0, "missing": 0, "warn": 1, "fail": 2, "error": 3}


def change(metric: MetricDef, value: float, previous: float) -> float:
    """Size of the change since the previous result, in the units of metric.previous."""
    pu = (metric.previous or {}).get("units", "abs")
    d = abs(value - previous)
    if pu == "ppm":
        return d / abs(previous) * 1e6 if previous else float("inf")
    if pu == "relative":
        return d / abs(previous) if previous else float("inf")
    return d


def score(metric: MetricDef, value: float | None, baseline: float | None = None,
          previous: float | None = None) -> tuple[str, float | None]:
    """Return (status, reference value used)."""
    st, ref = _score(metric, value, baseline)
    if metric.previous and value is not None and previous is not None:
        dev = change(metric, value, previous)
        w, f = metric.previous.get("warn"), metric.previous.get("fail")
        ps = "fail" if f is not None and dev > f else "warn" if w is not None and dev > w else "pass"
        st = ps if st in ("info", "missing") else max(st, ps, key=lambda x: ORDER.get(x, 0))
        if ref is None:
            ref = previous
    return st, ref


def _score(metric: MetricDef, value: float | None, baseline: float | None = None) -> tuple[str, float | None]:
    if value is None:
        return ("missing" if metric.scored else "info"), None
    if not metric.scored:
        return "info", None
    if metric.previous and not any(v is not None for v in (metric.warn, metric.fail, metric.warn_low, metric.warn_high,
                                                             metric.fail_low, metric.fail_high, metric.baseline)):
        return "info", None   # only scored against the previous result (first result: nothing to compare)

    # Deviation from nominal
    if metric.nominal is not None and (metric.warn is not None or metric.fail is not None):
        dev = abs(value - metric.nominal)
        if metric.fail is not None and dev > metric.fail:
            return "fail", metric.nominal
        if metric.warn is not None and dev > metric.warn:
            return "warn", metric.nominal
        status, ref = "pass", metric.nominal
    elif metric.baseline and baseline is None:
        status, ref = "info", None  # no baseline yet: only absolute bounds below can flag it
    elif metric.baseline:
        rel = metric.baseline.get("relative", False)
        side = metric.baseline.get("side")   # "high": only increases count (e.g. non-uniformity); "low": decreases
        diff = value - baseline
        dev = max(diff, 0.0) if side == "high" else max(-diff, 0.0) if side == "low" else abs(diff)
        if rel:
            dev = dev / abs(baseline) if baseline else float("inf")
        w, f = metric.baseline.get("warn"), metric.baseline.get("fail")
        if f is not None and dev > f:
            return "fail", baseline
        if w is not None and dev > w:
            return "warn", baseline
        status, ref = "pass", baseline
    else:
        status, ref = "pass", None

    # Absolute bounds (may be combined with either form above)
    if metric.fail_low is not None and value < metric.fail_low:
        return "fail", ref
    if metric.fail_high is not None and value > metric.fail_high:
        return "fail", ref
    if metric.warn_low is not None and value < metric.warn_low:
        status = "warn"
    if metric.warn_high is not None and value > metric.warn_high:
        status = "warn"
    return status, ref


def overall(statuses: list[str]) -> str:
    if not statuses:
        return "pass"
    worst = max(statuses, key=lambda s: ORDER.get(s, 0))
    return "pass" if worst in ("info", "missing") else worst
