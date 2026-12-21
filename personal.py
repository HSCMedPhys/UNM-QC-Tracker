"""Personal notifications and alert rules.

Every user gets in-app notifications (the bell in the menu).  Each person chooses, per kind of event, whether it
is e-mailed immediately, collected into one daily digest, or kept in the app only, and sets quiet hours during
which nothing is e-mailed (immediate items wait until quiet hours end).  E-mail goes only through the internal
relay (mailer.py).

Kinds:  fail      a result failed or had an analysis error
        warn      a result needs attention (warning)
        mention   someone @mentioned you in a comment
        missed    a daily test was not received by mid-morning
        signoff   a review period ended and still needs your signature
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from . import mailer, records
from .db import Notification, QCSession, User, now_local

KINDS = {
    "fail": "A result fails or has an analysis error",
    "warn": "A result has a warning",
    "mention": "Someone @mentions me in a comment",
    "missed": "A daily test has not been received by mid-morning",
    "signoff": "A review period ended and needs my signature",
}
CHOICES = {"immediate": "E-mail right away", "digest": "Daily digest e-mail", "off": "In the app only"}
DEFAULTS = {
    "physicist": {"fail": "immediate", "warn": "digest", "mention": "immediate", "missed": "off", "signoff": "digest"},
    "admin": {"fail": "immediate", "warn": "digest", "mention": "immediate", "missed": "off", "signoff": "digest"},
    "tech": {"fail": "immediate", "warn": "off", "mention": "immediate", "missed": "immediate", "signoff": "digest"},
    "physician": {"fail": "off", "warn": "off", "mention": "immediate", "missed": "off", "signoff": "digest"},
    "viewer": {"fail": "off", "warn": "off", "mention": "immediate", "missed": "off", "signoff": "off"},
}
MENTION = re.compile(r"(?<![\w@])@([A-Za-z0-9_.\-]{2,64})")


def rules(user) -> dict:
    """The user's alert rules with defaults filled in."""
    saved = ((getattr(user, "prefs", None) or {}).get("alerts") or {}) if isinstance(getattr(user, "prefs", None), dict) else {}
    base = DEFAULTS.get(user.role, DEFAULTS["viewer"])
    out = {k: saved.get(k) if saved.get(k) in CHOICES else base[k] for k in KINDS}
    out["modalities"] = [m for m in saved.get("modalities") or [] if isinstance(m, str)]
    out["quiet_from"] = int(saved.get("quiet_from", 20)) % 24
    out["quiet_to"] = int(saved.get("quiet_to", 7)) % 24
    out["quiet"] = bool(saved.get("quiet", True))
    out["digest_hour"] = int(saved.get("digest_hour", 7)) % 24
    return out


def in_quiet(r: dict, now: datetime) -> bool:
    if not r["quiet"] or r["quiet_from"] == r["quiet_to"]:
        return False
    h = now.hour
    return (r["quiet_from"] <= h or h < r["quiet_to"]) if r["quiet_from"] > r["quiet_to"] else (r["quiet_from"] <= h < r["quiet_to"])


def notify(db, user, kind: str, key: str, text: str, url: str | None) -> Notification | None:
    """Create one notification (once per key) with the delivery the user's rules ask for."""
    if db.query(Notification).filter_by(user_id=user.id, key=key).first():
        return None
    r = rules(user)
    n = Notification(user_id=user.id, key=key, kind=kind, text=text[:2000], url=url,
                     delivery={"immediate": "immediate", "digest": "digest"}.get(r[kind], "none"))
    db.add(n)
    db.flush()
    return n


def _watching(user, scanner) -> bool:
    r = rules(user)
    return not r["modalities"] or scanner.modality in r["modalities"]


def on_result(cfg, db, sess: QCSession) -> int:
    """Called when a result is stored or re-scored."""
    kind = "fail" if sess.status in ("fail", "error") else ("warn" if sess.status == "warn" else None)
    if not kind or sess.voided:
        return 0
    s = cfg.scanners.get(sess.scanner_id)
    p = cfg.protocols.get(sess.protocol_id)
    if not s:
        return 0
    n = 0
    for u in db.query(User).filter_by(active=True).all():
        if u.role == "viewer" or not _watching(u, s):
            continue
        if notify(db, u, kind, f"{kind}|{sess.id}",
                  f"{s.name} – {p.name if p else sess.protocol_id}: {sess.status.upper()} ({sess.when:%b %d %H:%M})",
                  f"/sessions/{sess.id}"):
            n += 1
    return n


def mentions(db, text: str) -> list:
    names = {m.lower() for m in MENTION.findall(text or "")}
    if not names:
        return []
    return [u for u in db.query(User).filter_by(active=True).all() if u.username.lower() in names]


def on_comment(db, sess: QCSession, comment_id: int, author, text: str, cfg) -> int:
    s = cfg.scanners.get(sess.scanner_id)
    n = 0
    for u in mentions(db, text):
        if u.id == author.id:
            continue
        if notify(db, u, "mention", f"mention|{comment_id}",
                  f"{author.display} mentioned you on {s.name if s else sess.scanner_id}: “{text[:200]}”",
                  f"/sessions/{sess.id}#c{comment_id}"):
            n += 1
    return n


def daily_events(cfg, db, now: datetime) -> int:
    """Missed daily QC (from mid-morning) and review periods awaiting signature (from the 2nd of the month)."""
    n = 0
    users = [u for u in db.query(User).filter_by(active=True).all() if u.role != "viewer"]
    if now.hour >= int((cfg.alerts or {}).get("missed_qc_hour") or 10):
        for s in cfg.scanners.values():
            if not s.active or s.modality == "DISPLAY" or not records._operating(now.date(), s.operating_days):
                continue
            missing = []
            for pid in s.protocols:
                p = cfg.protocols[pid]
                if p.frequency == "daily":
                    last = records.last_session(db, s.id, pid)
                    if records.due_status(p, last.when if last else None, now, s.operating_days) != "done":
                        missing.append(p.name)
            if missing:
                for u in users:
                    if u.role in ("tech", "physicist", "admin") and _watching(u, s):
                        if notify(db, u, "missed", f"missed|{s.id}|{now:%Y-%m-%d}",
                                  f"{s.name}: daily QC not received yet ({', '.join(missing)})", f"/scanners/{s.id}"):
                            n += 1
    from .security import SIGNER_ROLE
    for u in users:
        role = SIGNER_ROLE.get(u.role)
        if not role:
            continue
        ptype = records.signoff_period(cfg, role)
        groups = {}
        for s in cfg.scanners.values():
            if not (s.active and records.signer_needed(cfg, s, role) and _watching(u, s)):
                continue
            start, end = records.last_completed(ptype, now.date(), records.survey_anchor(s))
            if (now - end).days > 366:
                continue
            if not [r for r in records.active_reviews(db, s.id, ptype, start)
                    if r.signer_role == role and not r.invalidated_at]:
                groups.setdefault(start, []).append(s)
        for start, todo in groups.items():
            label = records.period_label(ptype, start)
            what = todo[0].name if len(todo) == 1 else f"{len(todo)} machines"
            if notify(db, u, "signoff", f"signoff|{ptype}|{start:%Y-%m-%d}",
                      f"{what} still need{'s' if len(todo) == 1 else ''} your {role} sign-off for {label}",
                      f"/reviews/{todo[0].id}?period={ptype}" if len(todo) == 1 else f"/reviews?period={ptype}"):
                n += 1
    return n


def deliver(cfg, db, now: datetime | None = None) -> int:
    """E-mail what is due: immediate items outside quiet hours, and each person's daily digest."""
    now = now or now_local()
    base = ((cfg.alerts or {}).get("base_url") or "").rstrip("/")
    sent = 0
    for u in db.query(User).filter(User.active.is_(True), User.email.isnot(None)).all():
        if not u.email:
            continue
        r = rules(u)
        pending = (db.query(Notification).filter(Notification.user_id == u.id, Notification.emailed_at.is_(None),
                                                 Notification.delivery != "none",
                                                 Notification.created_at >= now - timedelta(days=3))
                   .order_by(Notification.created_at).all())
        if not pending or in_quiet(r, now):
            continue
        now_items = [x for x in pending if x.delivery == "immediate"]
        digest_due = now.hour >= r["digest_hour"] and not (
            db.query(Notification).filter(Notification.user_id == u.id, Notification.delivery == "digest",
                                          Notification.emailed_at >= now.replace(hour=0, minute=0, second=0)).first())
        items = now_items + ([x for x in pending if x.delivery == "digest"] if digest_due else [])
        if not items:
            continue
        lines = [f"{x.created_at:%b %d %H:%M}  {x.text}" + (f"\n    {base}{x.url}" if base and x.url else "") for x in items]
        subject = (f"[QC] {items[0].text[:90]}" if len(items) == 1 else f"[QC] {len(items)} notifications")
        body = "\n".join(lines) + "\n\nChange what you receive under Account > Alert settings."
        if mailer.send(cfg, [u.email], subject, body):
            for x in items:
                x.emailed_at = now
            sent += 1
    return sent
