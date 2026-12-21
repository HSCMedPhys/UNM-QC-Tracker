"""Things that expire: staff credentials, CE requirements, service contracts, accreditation, documents.

Used by the dashboard panel, the staff pages and the optional daily e-mail digest (internal SMTP only).
"""
from __future__ import annotations

import logging
import smtplib
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage

from .db import (CEEntry, CERequirement, Credential, Document, Equipment, ExperienceEntry, ExperienceRequirement,
                 Staff, now_local)

log = logging.getLogger("qcapp.expiry")

DEFAULT_REQUIREMENTS = [
    # name, hours, months, category, modality, title
    ("ARRT continuing education (biennium)", 24, 24, None, None, "Technologist"),
    ("MQSA technologist CE", 15, 36, "Mammography", "MG", "Technologist"),
    ("MQSA interpreting physician CME", 15, 36, "Mammography", "MG", "Radiologist"),
    ("MQSA medical physicist CE", 15, 36, "Mammography", "MG", "Physicist"),
]
DEFAULT_EXPERIENCE = [
    # name, kind, modality, title, months, min_count, min_facilities, waived_by, source
    ("MQSA medical physicist continuing experience", "survey", "MG", "Physicist", 24, 6, 2, None,
     "21 CFR 900.12(a)(3)(iii)(B): at least 2 facilities and 6 units surveyed in 24 months"),
    ("MQSA interpreting physician continuing experience", "exams", "MG", "Radiologist", 24, 960, None, None,
     "21 CFR 900.12(a)(1)(ii)(A): 960 mammograms in 24 months"),
    ("MQSA technologist continuing experience", "exams", "MG", "Technologist", 24, 200, None, None,
     "21 CFR 900.12(a)(2)(iv)(A): 200 mammograms in 24 months"),
    ("ACR CT interpreting physician", "exams", "CT", "Radiologist", 36, 200, None, "ABR certification",
     "ACR CT accreditation: 200 CT exams in 36 months, or current ABR MOC"),
    ("ACR MRI interpreting physician", "exams", "MR", "Radiologist", 36, 200, None, "ABR certification",
     "ACR MRI accreditation: 200 MRI exams in 36 months, or current ABR MOC"),
    ("ACR ultrasound interpreting physician", "exams", "US", "Radiologist", 36, 200, None, "ABR certification",
     "ACR ultrasound accreditation: 200 studies in 36 months, or current ABR MOC"),
    ("ACR nuclear medicine / PET interpreting physician", "exams", "NM", "Radiologist", 36, 200, None,
     "ABR certification", "ACR NM/PET accreditation: 200 studies in 36 months, or current ABR/ABNM MOC"),
]
CREDENTIAL_KINDS = ["ARRT registration", "State license", "MQSA qualification", "ABR certification",
                    "ARDMS / CCI registration", "NMTCB registration", "BLS / CPR", "Radiation safety training",
                    "MRI safety training", "Board certification", "Other"]
STAFF_TITLES = ["Technologist", "Radiologist", "Physicist", "Manager", "Other"]


def seed_requirements(db) -> None:
    if db.query(CERequirement).count() == 0:
        for name, hours, months, cat, mod, title in DEFAULT_REQUIREMENTS:
            db.add(CERequirement(name=name, hours=hours, window_months=months, category=cat,
                                 applies_to_modality=mod, applies_to_title=title))


def seed_experience(db) -> None:
    if db.query(ExperienceRequirement).count() == 0:
        for name, kind, mod, title, months, n, fac, waived, src in DEFAULT_EXPERIENCE:
            db.add(ExperienceRequirement(name=name, kind=kind, modality=mod, applies_to_title=title,
                                         window_months=months, min_count=n, min_facilities=fac,
                                         waived_by=waived, source=src))


def _months_ahead(d: datetime, months: int) -> datetime:
    return _months_ago(d, -months)


def exp_applies(req: ExperienceRequirement, st: Staff) -> bool:
    if req.applies_to_title and (st.title or "").lower() != req.applies_to_title.lower():
        return False
    mods = st.modalities or []
    return req.modality in mods or (req.modality == "NM" and "PT" in mods)


def _measure(req, entries, since):
    """(count, facilities) in the window: exams summed; surveys as distinct units and distinct facilities."""
    inwin = [e for e in entries if e.date >= since]
    if req.kind == "survey":
        units = {((e.facility or "").strip().lower(), (e.unit or "").strip().lower()) for e in inwin}
        return len(units), len({f for f, _ in units})
    return sum(e.count or 0 for e in inwin), None


def experience_status(db, st: Staff, now: datetime | None = None) -> list[dict]:
    """Each applicable continuing-experience requirement: where the person stands, and the date they will fall
    below it if nothing more is logged (older entries leave the rolling window)."""
    now = now or now_local()
    entries = (db.query(ExperienceEntry).filter_by(staff_id=st.id, voided=False).all())
    creds = {c.kind: c for c in db.query(Credential).filter_by(staff_id=st.id, active=True)}
    out = []
    for req in db.query(ExperienceRequirement).order_by(ExperienceRequirement.name).all():
        if not exp_applies(req, st):
            continue
        mine = [e for e in entries if e.kind == req.kind and
                (e.modality == req.modality or (req.modality == "NM" and e.modality in ("NM", "PT")))]
        since = _months_ago(now, req.window_months)
        n, fac = _measure(req, mine, since)
        ok = n >= req.min_count and (not req.min_facilities or (fac or 0) >= req.min_facilities)
        waiver = creds.get(req.waived_by) if req.waived_by else None
        waived = bool(waiver and (waiver.expires is None or waiver.expires >= now))
        # when does it lapse? step through the dates on which entries age out of the window
        lapse = None
        if ok:
            for e in sorted(mine, key=lambda x: x.date):
                if e.date < since:
                    continue
                drop = _months_ahead(e.date, req.window_months) + timedelta(days=1)
                n2, f2 = _measure(req, mine, _months_ago(drop, req.window_months))
                if n2 < req.min_count or (req.min_facilities and (f2 or 0) < req.min_facilities):
                    lapse = drop
                    break
        if req.kind == "survey":
            text = f"{n} of {req.min_count} units, {fac or 0} of {req.min_facilities or 0} facilities"
        else:
            text = f"{n:,} of {req.min_count:,} exams"
        out.append({"req": req, "count": n, "facilities": fac, "since": since, "ok": ok or waived,
                    "met_by_count": ok, "waived": waived and not ok, "waiver": waiver, "text": text,
                    "lapse": lapse, "short": max(0, req.min_count - n)})
    return out


def _months_ago(d: datetime, months: int) -> datetime:
    m = d.month - 1 - months
    y = d.year + m // 12
    m = m % 12 + 1
    return d.replace(year=y, month=m, day=min(d.day, 28))


def applies(req: CERequirement, st: Staff) -> bool:
    if req.applies_to_title and (st.title or "").lower() != req.applies_to_title.lower():
        return False
    if req.applies_to_modality and req.applies_to_modality not in (st.modalities or []):
        return False
    return True


def ce_status(db, st: Staff, now: datetime | None = None) -> list[dict]:
    """Hours earned in each applicable requirement's rolling window."""
    now = now or now_local()
    out = []
    entries = db.query(CEEntry).filter_by(staff_id=st.id).all()
    for req in db.query(CERequirement).order_by(CERequirement.name).all():
        if not applies(req, st):
            continue
        since = _months_ago(now, req.window_months)
        got = sum(e.hours for e in entries if e.date >= since and
                  (not req.category or (e.category or "").lower() == req.category.lower()))
        out.append({"req": req, "hours": got, "needed": req.hours, "since": since,
                    "ok": got >= req.hours, "short": max(0.0, req.hours - got)})
    return out


def _state(expires: datetime | None, now: datetime, warn_days: int) -> str | None:
    if expires is None:
        return None
    if expires < now:
        return "expired"
    if expires < now + timedelta(days=warn_days):
        return "soon"
    return None


def upcoming(db, cfg, warn_days: int = 60, site: str | None = None) -> list[dict]:
    """Everything expired or expiring within warn_days, soonest first."""
    now = now_local()
    out = []
    for c, st in (db.query(Credential, Staff).join(Staff, Staff.id == Credential.staff_id)
                  .filter(Credential.active.is_(True), Staff.active.is_(True))):
        if site and st.site and st.site != site:
            continue
        state = _state(c.expires, now, warn_days)
        if state:
            out.append({"kind": "Credential", "what": c.kind, "who": st.name, "expires": c.expires,
                        "state": state, "url": f"/staff/{st.id}"})
    for st in db.query(Staff).filter_by(active=True):
        if site and st.site and st.site != site:
            continue
        for r in ce_status(db, st, now):
            if not r["ok"]:
                out.append({"kind": "CE", "what": f"{r['req'].name}: {r['hours']:g} of {r['needed']:g} h",
                            "who": st.name, "expires": None, "state": "short", "url": f"/staff/{st.id}"})
    for st in db.query(Staff).filter_by(active=True):
        if site and st.site and st.site != site:
            continue
        for r in experience_status(db, st, now):
            if not r["ok"]:
                out.append({"kind": "Experience", "what": f"{r['req'].name}: {r['text']} in {r['req'].window_months} months",
                            "who": st.name, "expires": None, "state": "short", "url": f"/staff/{st.id}"})
            elif r["lapse"] and not r["waived"] and r["lapse"] < now + timedelta(days=max(warn_days, 90)):
                out.append({"kind": "Experience", "what": f"{r['req'].name}: falls below on {r['lapse']:%Y-%m-%d} "
                            f"unless more is logged ({r['text']})", "who": st.name, "expires": r["lapse"],
                            "state": "soon", "url": f"/staff/{st.id}"})
    for e in db.query(Equipment).filter_by(active=True):
        if site and e.site != site:
            continue
        for label, d in (("Service contract", e.contract_expires), ("Accreditation", e.accreditation_expires)):
            state = _state(d, now, warn_days if label == "Service contract" else max(warn_days, 120))
            if state:
                out.append({"kind": label, "what": label, "who": e.name, "expires": d, "state": state,
                            "url": f"/equipment/{e.id}"})
    for d in db.query(Document).filter(Document.voided.is_(False), Document.expires.isnot(None)):
        state = _state(d.expires, now, warn_days)
        if state:
            # superseded if a newer document of the same type for the same equipment/person exists
            q = db.query(Document).filter(Document.voided.is_(False), Document.doc_type == d.doc_type,
                                          Document.id != d.id, Document.expires > d.expires)
            q = q.filter(Document.equipment_id == d.equipment_id if d.equipment_id else Document.equipment_id.is_(None))
            q = q.filter(Document.staff_id == d.staff_id if d.staff_id else Document.staff_id.is_(None))
            newer = q.first()
            if not newer:
                out.append({"kind": "Document", "what": d.title, "who": d.equipment_id or "", "expires": d.expires,
                            "state": state, "url": f"/documents?equipment={d.equipment_id or ''}"})
    order = {"expired": 0, "short": 1, "soon": 2}
    out.sort(key=lambda x: (order[x["state"]], x["expires"] or now))
    return out


def digest_text(cfg, items: list[dict]) -> tuple[str, str]:
    subject = f"[QC] {sum(1 for i in items if i['state'] == 'expired')} expired, " \
              f"{sum(1 for i in items if i['state'] != 'expired')} expiring / short"
    lines = ["Credentials, CE, contracts and documents needing attention:", ""]
    for i in items:
        when = f" {i['expires']:%Y-%m-%d}" if i["expires"] else ""
        lines.append(f"  {i['state'].upper():8} {i['kind']:16} {i['who']}: {i['what']}{when}")
    base = (cfg.alerts.get("base_url") or "").rstrip("/")
    if base:
        lines += ["", f"{base}/staff"]
    return subject, "\n".join(lines)


def send_digest(cfg, Session) -> bool:
    from . import mailer
    email = (cfg.alerts or {}).get("email") or {}
    with Session() as db:
        items = upcoming(db, cfg, int((cfg.alerts or {}).get("expiry_warn_days", 60)))
    if not items:
        return False
    subject, body = digest_text(cfg, items)
    return mailer.send(cfg, email.get("digest_to") or email.get("to_addrs") or [], subject, body)
