"""Scheduled notices, all through the internal mail relay (nothing leaves the hospital network).

  * monitor reminders   the afternoon before a display test is due, ask the reader (contact_email on the
                        monitor, including home workstations) to leave the workstation on
  * monitor summary     each morning, tell managers which display tests were missed or failed
  * expiry digest       credentials, CE, contracts, accreditation, documents (see expiry.py)
  * monthly report      on the 1st, a summary of last month per site, with a CSV of every result
  * escalation          a failure still uncorrected after `escalate_after_hours` is e-mailed to the
                        equipment's Biomed / vendor contact (escalation_email), once

Config (alerts:):  monitor_reminder_hour (15), monitor_summary_hour (8), digest_hour, monthly_report_hour (6),
escalate_after_hours (24); email.managers, email.monthly_to, email.digest_to.
"""
from __future__ import annotations

import csv
import io
import logging
import threading
import time
from datetime import datetime, timedelta

from . import expiry, mailer, records
from .db import Equipment, NoticeLog, QCSession, ServiceEvent, audit, now_local

log = logging.getLogger("qcapp.notices")


def _once(db, key: str) -> bool:
    """True the first time a key is seen (and records it)."""
    if db.query(NoticeLog).filter_by(key=key).first():
        return False
    db.add(NoticeLog(key=key))
    db.flush()
    return True


def _log(db, key, to, subject):
    n = db.query(NoticeLog).filter_by(key=key).one()
    n.recipients, n.subject = ", ".join(to) if isinstance(to, list) else to, subject


def _base_url(cfg) -> str:
    return (cfg.alerts.get("base_url") or "").rstrip("/")


# ---------------------------------------------------------------- monitors
def displays_due(db, cfg, on: datetime) -> list[tuple]:
    """(equipment, scanner def, [protocols]) for displays with a non-daily test due on `on`."""
    out = []
    for e in db.query(Equipment).filter_by(modality="DISPLAY", active=True):
        s = cfg.scanners.get(e.id)
        if not s:
            continue
        due = []
        for pid in s.protocols:
            p = cfg.protocols[pid]
            if p.frequency in ("daily", "on_demand"):
                continue
            last = records.last_session(db, e.id, pid)
            if records.due_status(p, last.when if last else None, on, s.operating_days) != "done":
                due.append(p)
        if due:
            out.append((e, s, due))
    return out


def monitor_reminders(db, cfg, now: datetime) -> int:
    tomorrow = (now + timedelta(days=1)).replace(hour=8, minute=0)
    sent = 0
    for e, s, due in displays_due(db, cfg, tomorrow):
        if not e.contact_email:
            continue
        key = f"monitor-reminder|{e.id}|{tomorrow:%Y-%m-%d}"
        if not _once(db, key):
            continue
        subject = f"Please leave your workstation on tonight: {e.name}"
        body = (f"Display QC is scheduled tomorrow ({tomorrow:%A %b %d}) for:\n\n  {e.name} ({e.location or e.site})\n"
                f"  Tests: {', '.join(p.name for p in due)}\n\nPlease log off but leave the workstation and monitors "
                f"powered on tonight so the calibration software can run. Thank you.")
        mailer.send(cfg, [e.contact_email], subject, body)
        _log(db, key, [e.contact_email], subject)
        sent += 1
    return sent


def monitor_problems(db, cfg, now: datetime, days: int = 1) -> dict:
    since = now - timedelta(days=days)
    missed, failed = [], []
    for e, s, due in displays_due(db, cfg, now):
        missed += [(e, p) for p in due]
    for e in db.query(Equipment).filter_by(modality="DISPLAY", active=True):
        s = cfg.scanners.get(e.id)
        if not s:
            continue
        for pid in s.protocols:
            p = cfg.protocols[pid]
            last = records.last_session(db, e.id, pid)
            if p.frequency == "daily" and e.id in cfg.scanners:
                st = records.due_status(p, last.when if last else None, now, s.operating_days)
                if st == "overdue":
                    missed.append((e, p))
        for f in (db.query(QCSession).filter(QCSession.scanner_id == e.id, QCSession.voided.is_(False),
                                             QCSession.status.in_(["fail", "error"]), records.WHEN >= since)):
            failed.append((e, f))
    return {"missed": missed, "failed": failed}


def monitor_summary(db, cfg, now: datetime) -> bool:
    to = ((cfg.alerts or {}).get("email") or {}).get("managers") or []
    if not to:
        return False
    key = f"monitor-summary|{now:%Y-%m-%d}"
    probs = monitor_problems(db, cfg, now)
    if not (probs["missed"] or probs["failed"]) or not _once(db, key):
        return False
    lines = [f"Display QC exceptions as of {now:%Y-%m-%d %H:%M}", ""]
    if probs["failed"]:
        lines.append("FAILED:")
        lines += [f"  {e.name} ({e.site}) - {cfg.protocols[f.protocol_id].name} on {f.when:%b %d %H:%M}"
                  + (f"  {_base_url(cfg)}/sessions/{f.id}" if _base_url(cfg) else "") for e, f in probs["failed"]]
        lines.append("")
    if probs["missed"]:
        lines.append("MISSED / OVERDUE:")
        lines += [f"  {e.name} ({e.site}) - {p.name}" + (f"  [{e.contact_email}]" if e.contact_email else "")
                  for e, p in probs["missed"]]
    subject = f"[QC] Display QC: {len(probs['failed'])} failed, {len(probs['missed'])} missed"
    mailer.send(cfg, to, subject, "\n".join(lines))
    _log(db, key, to, subject)
    return True


# ---------------------------------------------------------------- monthly report
def monthly_summary(db, cfg, month_start: datetime) -> tuple[str, str, bytes]:
    start, end = records.period_bounds("month", month_start.date())
    label = records.period_label("month", start)
    lines = [f"{cfg.site_name}: QC summary for {label}", ""]
    rows = []
    by_site: dict[str, list] = {}
    for s in cfg.scanners.values():
        if s.active:
            by_site.setdefault(s.site, []).append(s)
    tot = {"exp": 0, "done": 0, "fail": 0}
    for site, items in sorted(by_site.items()):
        lines.append(f"== {site} ==")
        for s in items:
            comp = records.compliance(db, cfg, s.id, start, end)
            exp = sum(p["expected"] for p in comp["protocols"])
            done = sum(p["performed"] for p in comp["protocols"])
            fails = sum(p["counts"]["fail"] + p["counts"]["error"] for p in comp["protocols"])
            unrev = sum(len(p["unreviewed"]) for p in comp["protocols"])
            signed = sorted({r.signer_role for r in records.active_reviews(db, s.id, "month", start)
                             if not r.invalidated_at})
            open_ev = sum(1 for e in comp["events"] if not e.resolved_at)
            tot["exp"] += exp
            tot["done"] += done
            tot["fail"] += fails
            flag = "  <-- attention" if (done < exp or fails or open_ev) else ""
            lines.append(f"  {s.name:32} {done}/{exp} done, {fails} failed, {unrev} unreviewed, {open_ev} open faults, "
                         f"signed: {', '.join(signed) or 'none'}{flag}")
            for p in comp["protocols"]:
                rows.append([site, s.name, p["name"], p["frequency"], p["expected"], p["performed"],
                             "; ".join(p["missed"]), p["counts"]["pass"], p["counts"]["warn"],
                             p["counts"]["fail"] + p["counts"]["error"], len(p["unreviewed"]), ", ".join(signed)])
        lines.append("")
    ca = records.corrective_actions(db, cfg, [s.id for s in cfg.scanners.values()], start, end)
    pct = 100 * tot["done"] / tot["exp"] if tot["exp"] else 100
    lines.insert(2, f"Overall: {tot['done']}/{tot['exp']} scheduled tests done ({pct:.1f} %), {tot['fail']} failures, "
                    f"{ca['open']} still uncorrected, median time to fix "
                    f"{ca['median_hours']:.1f} h" if ca["median_hours"] is not None else
                    f"Overall: {tot['done']}/{tot['exp']} scheduled tests done ({pct:.1f} %), {tot['fail']} failures")
    lines.insert(3, "")
    if _base_url(cfg):
        lines.append(f"Details: {_base_url(cfg)}/reviews?period=month")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["site", "equipment", "test", "frequency", "expected", "performed", "missed", "pass", "warn", "fail",
                "unreviewed", "signed"])
    w.writerows(rows)
    return f"[QC] Monthly summary {label}", "\n".join(lines), buf.getvalue().encode()


def monthly_report(db, cfg, now: datetime) -> bool:
    email = (cfg.alerts or {}).get("email") or {}
    to = email.get("monthly_to") or email.get("managers") or []
    prev = (now.replace(day=1) - timedelta(days=1)).replace(day=1)
    key = f"monthly|{prev:%Y-%m}"
    if not to or not _once(db, key):
        return False
    subject, body, data = monthly_summary(db, cfg, prev)
    mailer.send(cfg, to, subject, body, attachments=[(f"qc_summary_{prev:%Y_%m}.csv", data, "text/csv")])
    _log(db, key, to, subject)
    return True


# ---------------------------------------------------------------- escalation
def uncorrected(db, s: QCSession) -> bool:
    nxt = (db.query(QCSession).filter(QCSession.scanner_id == s.scanner_id, QCSession.protocol_id == s.protocol_id,
                                      QCSession.voided.is_(False), QCSession.status.in_(["pass", "warn"]),
                                      records.WHEN > s.when).first())
    fixed = (db.query(ServiceEvent).filter(ServiceEvent.session_id == s.id, ServiceEvent.resolved_at.isnot(None))
             .first())
    return not nxt and not fixed


def escalation_text(cfg, e: Equipment, s: QCSession) -> tuple[str, str]:
    p = cfg.protocols.get(s.protocol_id)
    subject = f"[QC escalation] {e.name}: {p.name if p else s.protocol_id} failed {s.when:%b %d %H:%M}"
    lines = [f"Equipment: {e.name} ({e.manufacturer or ''} {e.model or ''}, S/N {e.serial or '-'})",
             f"Location: {e.site}, {e.location or ''}", f"Service contract: {e.service_contract or '-'}",
             f"Test: {p.name if p else s.protocol_id}", f"Failed: {s.when:%Y-%m-%d %H:%M}", ""]
    for m in s.measurements:
        if m.status in ("fail", "warn"):
            label = p.metrics[m.metric_key].label if p and m.metric_key in p.metrics else m.metric_key
            lines.append(f"  {m.status.upper():4} {label}: {m.value if m.value is not None else 'n/a'} ({m.tolerance_text})")
    if s.error:
        lines.append(f"  Note: {s.error}")
    lines += ["", "No corrective action has been recorded yet. Please contact the department."]
    if _base_url(cfg):
        lines.append(f"{_base_url(cfg)}/sessions/{s.id}")
    return subject, "\n".join(lines)


def escalate(db, cfg, s: QCSession, user: str = "system") -> bool:
    e = db.get(Equipment, s.scanner_id)
    if not e or not e.escalation_email or s.escalated_at:
        return False
    subject, body = escalation_text(cfg, e, s)
    mailer.send(cfg, [x.strip() for x in e.escalation_email.split(",")], subject, body)
    s.escalated_at = now_local()
    audit(db, user, "escalated", f"to {e.escalation_email}", scanner_id=s.scanner_id, session_id=s.id)
    return True


def escalations(db, cfg, now: datetime) -> int:
    hours = (cfg.alerts or {}).get("escalate_after_hours")
    if hours is None:
        return 0
    cutoff = now - timedelta(hours=float(hours))
    n = 0
    for s in (db.query(QCSession).filter(QCSession.voided.is_(False), QCSession.status.in_(["fail", "error"]),
                                         QCSession.escalated_at.is_(None), records.WHEN <= cutoff,
                                         records.WHEN >= now - timedelta(days=14))):
        if uncorrected(db, s) and escalate(db, cfg, s):
            n += 1
    return n


# ---------------------------------------------------------------- scheduler
# ---------------------------------------------------------------- proactive: physicist exceptions, missed QC
def physics_exceptions(db, cfg, now: datetime) -> dict:
    """Only what needs a physicist: unreviewed failures, drifts heading for a limit, unusual results, overdue tests."""
    from . import insight, spc
    ids = [s.id for s in cfg.scanners.values() if s.active]
    failures = (db.query(QCSession).filter(QCSession.status.in_(["fail", "error"]), QCSession.reviewed_at.is_(None),
                                            QCSession.voided.is_(False), QCSession.scanner_id.in_(ids))
                .order_by(QCSession.received_at.desc()).limit(50).all())
    signals = []
    for sid in ids:
        signals += [{**g, "scanner": cfg.scanners[sid]} for g in spc.grouped_signals(db, cfg, sid, now - timedelta(days=1))]
    overdue = []
    for s in cfg.scanners.values():
        if not s.active or s.modality == "DISPLAY":
            continue
        for pid in s.protocols:
            p = cfg.protocols[pid]
            if p.frequency == "daily":
                continue   # daily misses go to the technologists (missed_daily)
            last = records.last_session(db, s.id, pid)
            if records.due_status(p, last.when if last else None, now, s.operating_days) == "overdue":
                overdue.append((s, p))
    return {"failures": failures, "forecasts": insight.forecasts(db, cfg, ids, now), "signals": signals,
            "overdue": overdue}


def physics_digest(db, cfg, now: datetime) -> bool:
    email = (cfg.alerts or {}).get("email") or {}
    to = email.get("physics") or email.get("to_addrs") or []
    if not to:
        return False
    ex = physics_exceptions(db, cfg, now)
    if not any(ex.values()) or not _once(db, f"physics-digest|{now:%Y-%m-%d}"):
        return False
    base = _base_url(cfg)
    name = lambda sid: cfg.scanners[sid].name if sid in cfg.scanners else sid
    lines = [f"QC exceptions as of {now:%Y-%m-%d %H:%M}. Only items that need attention are listed.", ""]
    if ex["failures"]:
        lines.append(f"FAILURES / ERRORS AWAITING REVIEW ({len(ex['failures'])}):")
        lines += [f"  {name(f.scanner_id)} - {cfg.protocols[f.protocol_id].name if f.protocol_id in cfg.protocols else f.protocol_id}"
                  f" {f.status.upper()} {f.when:%b %d %H:%M}" + (f"  {base}/sessions/{f.id}" if base else "")
                  for f in ex["failures"]]
        lines.append("")
    if ex["forecasts"]:
        lines.append("TRENDING TOWARD A LIMIT:")
        lines += [f"  {f['scanner'].name} - {f['metric']}: {f['last_value']:.4g} {f['units']}, drifting "
                  f"{f['slope_per_week']:+.3g}/week, reaches {f['level']} limit {f['limit']:.4g} in ~{f['days']:.0f} days"
                  for f in ex["forecasts"]]
        lines.append("")
    if ex["signals"]:
        lines.append("UNUSUAL FOR THAT MACHINE (last 24 h):")
        lines += [f"  {g['scanner'].name} - {g['metric']}: {g['value']:.4g} {g['units']} ({', '.join(g['rules'])})"
                  for g in ex["signals"]]
        lines.append("")
    if ex["overdue"]:
        lines.append("OVERDUE (weekly or longer):")
        lines += [f"  {s.name} - {p.name}" for s, p in ex["overdue"]]
    subject = (f"[QC] {len(ex['failures'])} to review, {len(ex['forecasts'])} trending, "
               f"{len(ex['signals'])} unusual, {len(ex['overdue'])} overdue")
    mailer.send(cfg, to, subject, "\n".join(lines))
    _log(db, f"physics-digest|{now:%Y-%m-%d}", to, subject)
    return True


def missed_daily(db, cfg, now: datetime) -> int:
    """Mid-morning nudge: a daily test not received yet on an operating day goes to the machine's contact."""
    sent = 0
    managers = ((cfg.alerts or {}).get("email") or {}).get("managers") or []
    for s in cfg.scanners.values():
        if not s.active or s.modality == "DISPLAY" or not records._operating(now.date(), s.operating_days):
            continue
        missing = []
        for pid in s.protocols:
            p = cfg.protocols[pid]
            if p.frequency != "daily":
                continue
            last = records.last_session(db, s.id, pid)
            if records.due_status(p, last.when if last else None, now, s.operating_days) != "done":
                missing.append(p)
        if not missing:
            continue
        e = db.get(Equipment, s.id)
        to = [e.contact_email] if e is not None and e.contact_email else managers
        key = f"missed-daily|{s.id}|{now:%Y-%m-%d}"
        if not to or not _once(db, key):
            continue
        subject = f"[QC] {s.name}: daily QC not received yet"
        body = (f"As of {now:%H:%M}, these daily tests for {s.name} ({s.site}) have not been received:\n"
                + "\n".join(f"  - {p.name}" + (" (send the phantom images to PACS)" if p.kind == "image" else "")
                             for p in missing)
                + "\n\nIf the machine is down today, note it in the service log.")
        mailer.send(cfg, to, subject, body)
        _log(db, key, to, subject)
        sent += 1
    return sent


def run_due(cfg, Session, now: datetime | None = None) -> dict:
    """Run whatever is due now. Safe to call repeatedly (each notice is sent once)."""
    now = now or now_local()
    a = cfg.alerts or {}
    done = {}
    with Session() as db:
        if now.hour >= int(a.get("monitor_reminder_hour", 15)):
            done["monitor_reminders"] = monitor_reminders(db, cfg, now)
        if now.hour >= int(a.get("monitor_summary_hour", 8)):
            done["monitor_summary"] = monitor_summary(db, cfg, now)
        if now.day == 1 and now.hour >= int(a.get("monthly_report_hour", 6)):
            done["monthly_report"] = monthly_report(db, cfg, now)
        done["escalations"] = escalations(db, cfg, now)
        if a.get("physics_digest_hour") is not None and now.hour >= int(a["physics_digest_hour"]):
            done["physics_digest"] = physics_digest(db, cfg, now)
        if a.get("missed_qc_hour") is not None and now.hour >= int(a["missed_qc_hour"]):
            done["missed_daily"] = missed_daily(db, cfg, now)
        if a.get("digest_hour") is not None and now.hour >= int(a["digest_hour"]):
            if _once(db, f"digest|{now:%Y-%m-%d}"):
                done["digest"] = expiry.send_digest(cfg, Session)
        db.commit()
    from . import personal
    with Session() as db:
        try:
            done["personal_events"] = personal.daily_events(cfg, db, now)
            db.commit()
        except Exception:
            log.exception("Personal notification events failed")
            db.rollback()
        try:
            done["personal_emails"] = personal.deliver(cfg, db, now)
            db.commit()
        except Exception:
            log.exception("Personal e-mail delivery failed")
            db.rollback()
    return done


def start(cfg, Session) -> threading.Thread:
    def loop():
        while True:
            try:
                run_due(cfg, Session)
            except Exception:
                log.exception("Scheduled notices failed")
            time.sleep(300)
    t = threading.Thread(target=loop, name="notices", daemon=True)
    t.start()
    return t
