"""Periodic review, compliance summaries and record locking."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta

from sqlalchemy import func

from .config import AppConfig
from .db import PeriodReview, QCSession, ServiceEvent, audit, now_local

PERIODS = ("week", "month", "quarter", "year", "survey")
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _anniv(year: int, anchor) -> date:
    m, dd = (anchor.month, anchor.day) if anchor else (1, 1)
    try:
        return date(year, m, dd)
    except ValueError:              # 29 February in a non-leap year
        return date(year, m, 28)


def survey_anchor(scanner):
    """The machine's annual survey date (physicist sign-off years run from its anniversary), or None."""
    return getattr(scanner, "survey_date", None)


def period_bounds(ptype: str, d: date, anchor=None) -> tuple[datetime, datetime]:
    """[start, end) of the week (ISO, Monday start) / month / quarter / year / survey year containing d.

    A "survey" year runs from one anniversary of the machine's annual physics survey date (anchor) to the
    next; without an anchor it is the calendar year."""
    if isinstance(d, datetime):
        d = d.date()
    if ptype == "survey":
        start = _anniv(d.year, anchor)
        if start > d:
            start = _anniv(d.year - 1, anchor)
        end = _anniv(start.year + 1, anchor)
    elif ptype == "week":
        start = d - timedelta(days=d.weekday())
        end = start + timedelta(days=7)
    elif ptype == "month":
        start = d.replace(day=1)
        end = (start.replace(year=start.year + 1, month=1) if start.month == 12
               else start.replace(month=start.month + 1))
    elif ptype == "quarter":
        m = 3 * ((d.month - 1) // 3) + 1
        start = d.replace(month=m, day=1)
        end = start.replace(year=start.year + 1, month=1) if m == 10 else start.replace(month=m + 3)
    elif ptype == "year":
        start, end = d.replace(month=1, day=1), d.replace(year=d.year + 1, month=1, day=1)
    else:
        raise ValueError(f"unknown period type {ptype!r}")
    return datetime.combine(start, datetime.min.time()), datetime.combine(end, datetime.min.time())


def period_label(ptype: str, start: datetime) -> str:
    if ptype == "week":
        y, w, _ = start.isocalendar()
        return f"Week {w}, {y} ({start:%b %d})"
    if ptype == "month":
        return f"{start:%B %Y}"
    if ptype == "quarter":
        return f"Q{(start.month - 1) // 3 + 1} {start.year}"
    if ptype == "survey":
        return str(start.year) if (start.month, start.day) == (1, 1) else f"Survey year from {start:%b %d, %Y}"
    return str(start.year)


DEFAULT_SIGNOFF = {"tech": "month", "physician": "quarter", "physicist": "survey"}


def signoff_period(cfg, signer_role: str | None) -> str:
    """The review period a role normally signs (config `signoff:`; physicists annual by default)."""
    table = {**DEFAULT_SIGNOFF, **((getattr(cfg, "raw", None) or {}).get("signoff") or {})}
    p = table.get(signer_role or "", "month")
    return p if p in PERIODS else "month"


DEFAULT_SIGNERS_FOR = {"physician": ["MG"]}   # physician sign-off only for mammography (MQSA/EQUIP)


def signer_needed(cfg, scanner, signer_role: str) -> bool:
    """Whether this role's sign-off is expected for this machine (config `signoff_modalities:`)."""
    table = {**DEFAULT_SIGNERS_FOR, **((getattr(cfg, "raw", None) or {}).get("signoff_modalities") or {})}
    mods = table.get(signer_role)
    return mods is None or scanner.modality in mods


def last_completed(ptype: str, today: date | None = None, anchor=None) -> tuple[datetime, datetime]:
    """The most recent period of this type that has ended."""
    start, _ = period_bounds(ptype, today or date.today(), anchor)
    return period_bounds(ptype, (start - timedelta(days=1)).date(), anchor)


def previous_periods(ptype: str, n: int, today: date | None = None, anchor=None) -> list[tuple[datetime, datetime]]:
    today = today or date.today()
    out, d = [], today
    for _ in range(n):
        s, e = period_bounds(ptype, d, anchor)
        out.append((s, e))
        d = (s - timedelta(days=1)).date()
    return out


WHEN = func.coalesce(QCSession.acquired_at, QCSession.received_at)


DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def _operating(d, operating_days) -> bool:
    return not operating_days or DAY_NAMES[d.weekday()] in [x.lower()[:3] for x in operating_days]


def due_status(protocol, last: datetime | None, now: datetime, operating_days=None) -> str:
    """done | due | overdue | on_demand

    Daily tests follow the machine's operating days: on a day it does not operate nothing is due, and the
    Monday test is "due" (not overdue) after a Friday test when the machine is off at the weekend.
    """
    days = protocol.interval_days
    if days is None:
        return "on_demand"
    if last is None:
        return "overdue"
    if protocol.frequency == "daily":
        today = now.date()
        if last.date() >= today:
            return "done"
        prev = today - timedelta(days=1)
        for _ in range(7):
            if _operating(prev, operating_days):
                break
            prev -= timedelta(days=1)
        if not _operating(today, operating_days):
            return "done" if last.date() >= prev else "overdue"
        return "due" if last.date() >= prev else "overdue"
    age = (now - last).days
    if age < days:
        return "done"
    return "due" if age < days + max(1, days // 7) else "overdue"


def last_session(db, scanner_id: str, protocol_id: str):
    return (db.query(QCSession).filter_by(scanner_id=scanner_id, protocol_id=protocol_id, voided=False)
            .order_by(WHEN.desc()).first())


def sessions_in(db, scanner_id: str, start: datetime, end: datetime, include_void: bool = True):
    q = db.query(QCSession).filter(QCSession.scanner_id == scanner_id, WHEN >= start, WHEN < end)
    if not include_void:
        q = q.filter(QCSession.voided.is_(False))
    return q.order_by(WHEN).all()


def _slots(freq: str, start: datetime, end: datetime, operating: set[int], now: datetime):
    """Expected QC slots in the period up to now: list of (label, slot_start, slot_end)."""
    stop = min(end, now)
    slots = []
    if freq == "daily":
        d = start
        while d < stop:
            if d.weekday() in operating:
                slots.append((f"{d:%a %b %d}", d, d + timedelta(days=1)))
            d += timedelta(days=1)
    elif freq == "weekly":
        d = start - timedelta(days=start.weekday())
        while d < stop:
            # a week that straddles the period boundary counts as done if QC was done that week
            slots.append((f"week of {d:%b %d}", d, d + timedelta(days=7)))
            d += timedelta(days=7)
    elif freq == "monthly":
        d = start.replace(day=1)
        while d < stop:
            nxt = d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1)
            slots.append((f"{d:%B %Y}", d, nxt))
            d = nxt
    elif freq in ("quarterly", "semiannual", "annual"):
        months = {"quarterly": 3, "semiannual": 6, "annual": 12}[freq]
        m0 = ((start.month - 1) // months) * months + 1
        d = start.replace(month=m0, day=1)
        while d < end:
            mm = d.month - 1 + months
            nxt = d.replace(year=d.year + mm // 12, month=mm % 12 + 1)
            # a long interval is counted once, in the period in which it ends, and only once it is over
            if start < nxt <= end and nxt <= now:
                label = (f"Q{(d.month - 1) // 3 + 1} {d.year}" if months == 3 else
                         f"H{(d.month - 1) // 6 + 1} {d.year}" if months == 6 else str(d.year))
                slots.append((label, d, nxt))
            d = nxt
    return slots


def compliance(db, cfg: AppConfig, scanner_id: str, start: datetime, end: datetime) -> dict:
    scanner = cfg.scanners[scanner_id]
    operating = {WEEKDAYS.index(x[:3].lower()) for x in (scanner.operating_days or WEEKDAYS)}
    now = now_local()
    all_sessions = sessions_in(db, scanner_id, start, end)
    live = [s for s in all_sessions if not s.voided]
    protocols = []
    for pid in scanner.protocols:
        p = cfg.protocols[pid]
        mine = [s for s in live if s.protocol_id == pid]
        slots = _slots(p.frequency, start, end, operating, now)
        lo = min([a for _, a, _ in slots] + [start])
        hi = max([b for _, _, b in slots] + [end])
        around = [s for s in sessions_in(db, scanner_id, lo, hi, include_void=False) if s.protocol_id == pid]
        missed = [lab for lab, a, b in slots if not any(a <= s.when < b for s in around)]
        counts = {k: sum(1 for s in mine if s.status == k) for k in ("pass", "warn", "fail", "error")}
        protocols.append({
            "id": pid, "name": p.name, "frequency": p.frequency,
            "expected": len(slots), "performed": len(slots) - len(missed), "missed": missed,
            "n_sessions": len(mine), "counts": counts,
            "unreviewed": [s.id for s in mine if s.status in ("warn", "fail", "error") and not s.reviewed_at],
        })
    events = (db.query(ServiceEvent).filter(ServiceEvent.scanner_id == scanner_id)
              .filter(ServiceEvent.opened_at < end)
              .filter((ServiceEvent.resolved_at.is_(None)) | (ServiceEvent.resolved_at >= start))
              .order_by(ServiceEvent.opened_at).all())
    return {
        "scanner": scanner_id, "start": start, "end": end,
        "protocols": protocols, "sessions": all_sessions, "events": events,
        "n_voided": len(all_sessions) - len(live),
        "complete": all(not p["missed"] for p in protocols),
        "all_failures_reviewed": all(not p["unreviewed"] for p in protocols),
    }


def content_hash(comp: dict) -> str:
    """SHA-256 over everything a reviewer signs, so later changes are detectable."""
    rec = []
    for s in comp["sessions"]:
        rec.append([s.id, s.protocol_id, s.when.isoformat(), s.status, s.voided, s.reviewed_by,
                    sorted([m.metric_key, m.value, m.status] for m in s.measurements)])
    for e in comp["events"]:
        rec.append(["ev", e.id, e.description, e.resolved_at.isoformat() if e.resolved_at else None, e.resolution])
    return hashlib.sha256(json.dumps(rec, default=str, sort_keys=True).encode()).hexdigest()


def summary_snapshot(comp: dict) -> dict:
    return {
        "protocols": [{k: p[k] for k in ("id", "name", "frequency", "expected", "performed", "missed",
                                         "n_sessions", "counts", "unreviewed")} for p in comp["protocols"]],
        "n_sessions": len(comp["sessions"]), "n_voided": comp["n_voided"],
        "open_events": sum(1 for e in comp["events"] if not e.resolved_at),
    }


def active_reviews(db, scanner_id: str, ptype: str, start: datetime) -> list[PeriodReview]:
    return (db.query(PeriodReview).filter_by(scanner_id=scanner_id, period_type=ptype, period_start=start)
            .order_by(PeriodReview.signed_at).all())


def sign_period(db, cfg: AppConfig, user, scanner_id: str, ptype: str, start: datetime, end: datetime,
                signer_role: str, comment: str | None) -> PeriodReview:
    comp = compliance(db, cfg, scanner_id, start, end)
    rev = PeriodReview(
        scanner_id=scanner_id, period_type=ptype, period_start=start, period_end=end,
        signer_role=signer_role, username=user.username, signer_display=user.display,
        comment=comment or None, summary=summary_snapshot(comp), content_hash=content_hash(comp))
    db.add(rev)
    for s in comp["sessions"]:
        s.locked = True
    audit(db, user.username, "sign_period",
          f"{signer_role} signed {ptype} {period_label(ptype, start)} ({len(comp['sessions'])} sessions, "
          f"hash {rev.content_hash[:12]})", scanner_id=scanner_id, reason=comment)
    return rev


def invalidate_reviews_for(db, sess: QCSession, user: str, reason: str) -> int:
    """A locked record changed: mark every signature covering it as needing re-signature."""
    n = 0
    for r in (db.query(PeriodReview).filter(PeriodReview.scanner_id == sess.scanner_id,
                                            PeriodReview.period_start <= sess.when,
                                            PeriodReview.period_end > sess.when,
                                            PeriodReview.invalidated_at.is_(None)).all()):
        r.invalidated_at = now_local()
        r.invalidated_reason = f"Session {sess.id} changed by {user}: {reason}"
        n += 1
    if n:
        audit(db, user, "review_invalidated", f"{n} period signature(s) need re-signing",
              scanner_id=sess.scanner_id, session_id=sess.id, reason=reason)
    return n


def in_signed_period(db, scanner_id: str, when: datetime) -> bool:
    return db.query(PeriodReview).filter(PeriodReview.scanner_id == scanner_id,
                                         PeriodReview.period_start <= when, PeriodReview.period_end > when,
                                         PeriodReview.invalidated_at.is_(None)).first() is not None


def corrective_actions(db, cfg: AppConfig, scanner_ids, start: datetime, end: datetime) -> dict:
    """Time from each failed QC result to its corrective action.

    A failure is closed by the earliest of: the linked service/fault entry being resolved, or the next
    passing result of the same test on the same equipment. Accreditation surveyors ask for exactly
    this: what failed, what was done, and how long the equipment was out of tolerance."""
    rows = []
    fails = (db.query(QCSession).filter(QCSession.scanner_id.in_(list(scanner_ids)), QCSession.voided.is_(False),
                                        QCSession.status.in_(["fail", "error"]), WHEN >= start, WHEN < end)
             .order_by(WHEN).all())
    for f in fails:
        ev = (db.query(ServiceEvent).filter(ServiceEvent.session_id == f.id)
              .order_by(ServiceEvent.opened_at).first())
        nxt = (db.query(QCSession).filter(QCSession.scanner_id == f.scanner_id, QCSession.protocol_id == f.protocol_id,
                                          QCSession.voided.is_(False), QCSession.status.in_(["pass", "warn"]),
                                          WHEN > f.when).order_by(WHEN).first())
        closes = []
        if ev and ev.resolved_at:
            closes.append((ev.resolved_at, f"Service: {ev.resolution or 'resolved'}"))
        if nxt:
            closes.append((nxt.when, f"Passing repeat (session {nxt.id})"))
        closed_at, how = min(closes) if closes else (None, None)
        hours = (closed_at - f.when).total_seconds() / 3600 if closed_at else None
        rows.append({"session": f, "event": ev, "next_pass": nxt, "closed_at": closed_at, "how": how,
                     "hours": hours, "reviewed": f.reviewed_at is not None,
                     "action": (ev.description if ev else None) or f.review_comment})
    done = sorted(r["hours"] for r in rows if r["hours"] is not None)
    median = None
    if done:
        mid = len(done) // 2
        median = done[mid] if len(done) % 2 else (done[mid - 1] + done[mid]) / 2
    return {"rows": rows, "n": len(rows), "open": sum(1 for r in rows if r["closed_at"] is None),
            "median_hours": median,
            "within_24h": sum(1 for h in done if h <= 24), "within_7d": sum(1 for h in done if h <= 168)}
