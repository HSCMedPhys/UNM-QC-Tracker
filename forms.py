"""Checklist / form sessions: turn submitted answers into scored measurements."""
from __future__ import annotations

from . import catalog
from .db import Measurement, QCSession
from .scoring import overall, score


def _num(v) -> float | None:
    v = str(v if v is not None else "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        raise ValueError(f"'{v}' is not a number")


def fill(sess: QCSession, p, form, username: str, num=_num) -> list[str]:
    """Apply submitted answers (a mapping) to a form session; returns a list of changes."""
    values, texts, changes = {}, {}, []
    for it in p.items:
        k = it["key"]
        if it["type"] == "number":
            values[k] = num(form.get(k))
        elif it["type"] == "passfail":
            v = form.get(k)
            values[k] = 1.0 if v == "pass" else 0.0 if v == "fail" else None
        elif it["type"] in ("text", "choice"):
            texts[k] = str(form.get(k) or "").strip()[:4000]
    for it in p.items:
        if it["type"] == "calc":
            values[it["key"]] = catalog.eval_formula(it["formula"], values)
    existing = {m.metric_key: m for m in sess.measurements}
    for k, mdef in p.metrics.items():
        m = existing.get(k)
        if m is None:
            m = Measurement(metric_key=k, manual=mdef.manual)
            sess.measurements.append(m)
        new = values.get(k)
        if m.value != new:
            if m.value is not None or sess.id:
                changes.append(f"{mdef.label}: {m.value} -> {new}")
            m.value = new
            m.entered_by = username
        m.status, m.reference = score(mdef, m.value)
        m.tolerance_text = "pass required" if any(i["key"] == k and i["type"] == "passfail" for i in p.items) \
            else mdef.describe()
    old_texts = (sess.header or {}).get("_form") or {}
    for k, v in texts.items():
        if old_texts.get(k, "") != v and sess.id:
            changes.append(f"{k}: '{old_texts.get(k, '')}' -> '{v}'")
    sess.header = {**(sess.header or {}), "_form": texts}
    sess.status = overall([m.status for m in sess.measurements])
    types = {i["key"]: i["type"] for i in p.items}
    unanswered = [p.metrics[m.metric_key].label for m in sess.measurements
                  if m.value is None and types.get(m.metric_key) == "passfail"]
    blank = [p.metrics[m.metric_key].label for m in sess.measurements
             if m.value is None and types.get(m.metric_key) == "number"]
    notes = []
    if unanswered:
        notes.append(f"Not answered: {', '.join(unanswered)}")
        if sess.status == "pass":
            sess.status = "warn"   # an unanswered check is not a pass
    if blank:
        notes.append(f"Left blank: {', '.join(blank)}")
    sess.error = "; ".join(notes) or None
    return changes

