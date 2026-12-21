"""QC programme pages: equipment inventory, checklist entry, test builder, limits, staff credentials and CE,
documents / attachments, accreditation packets and the corrective-action report."""
from __future__ import annotations

import csv
import hashlib
import io
import re
import uuid
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from .. import catalog, expiry, forms, records
from ..config import FREQUENCIES, MODALITIES, TOLERANCE_FIELDS
from ..db import (
    AuditLog, CEEntry, CERequirement, Credential, ExperienceEntry, ExperienceRequirement, Document, Equipment, Measurement, PeriodReview, QCSession,
    ServiceEvent, Staff, TestTemplate, ToleranceOverride, audit, now_local,
)
from ..scoring import overall, score

DOC_TYPES = {
    "annual_survey": "Annual physicist survey", "acceptance_test": "Acceptance test",
    "accreditation_certificate": "Accreditation certificate", "accreditation_submission": "Accreditation submission",
    "mqsa_inspection": "MQSA inspection report", "service_report": "Service report",
    "corrective_action": "Corrective action record", "shielding": "Shielding / radiation survey",
    "credential": "Credential / certificate", "ce_certificate": "CE certificate", "policy": "Policy / procedure",
    "qc_attachment": "QC attachment", "other": "Other",
}
ALLOWED_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".docx", ".doc", ".xlsx", ".xls", ".csv",
               ".txt", ".dcm", ".zip", ".pptx", ".msg", ".eml"}
LIMIT_FIELDS = ("nominal", "warn", "fail", "warn_low", "warn_high", "fail_low", "fail_high")


def _date(v: str | None) -> datetime | None:
    v = (v or "").strip()
    if not v:
        return None
    try:
        return datetime.combine(date.fromisoformat(v), datetime.min.time())
    except ValueError:
        raise HTTPException(400, f"'{v}' is not a date (YYYY-MM-DD)")


def _num(v) -> float | None:
    v = str(v if v is not None else "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        raise HTTPException(400, f"'{v}' is not a number")


def _norm(tol: dict) -> dict:
    out = {k: float(v) for k, v in tol.items() if k not in ("baseline", "previous") and v is not None}
    pv = tol.get("previous")
    if pv and (pv.get("warn") is not None or pv.get("fail") is not None):
        out["previous"] = {"units": pv.get("units", "abs"),
                           **{k: round(float(pv[k]), 9) for k in ("warn", "fail") if pv.get(k) is not None}}
    b = tol.get("baseline")
    if b:
        out["baseline"] = {"warn": b.get("warn"), "fail": b.get("fail"), "relative": bool(b.get("relative"))}
        if out["baseline"]["warn"] is not None:
            out["baseline"]["warn"] = round(float(out["baseline"]["warn"]), 9)
        if out["baseline"]["fail"] is not None:
            out["baseline"]["fail"] = round(float(out["baseline"]["fail"]), 9)
    return out


def register(app, h) -> None:
    cfg, Session, pipeline, render, require = h.cfg, h.Session, h.pipeline, h.render, h.require
    templates = h.templates
    doc_dir = cfg.data_dir / "documents"
    doc_dir.mkdir(parents=True, exist_ok=True)
    max_mb = int(cfg.web.get("max_upload_mb", 50))
    templates.env.globals.update(MODALITIES=MODALITIES, DOC_TYPES=DOC_TYPES, FREQUENCIES=FREQUENCIES,
                                 ITEM_TYPES=catalog.ITEM_TYPES, sites=lambda: catalog.sites(cfg))

    def back(request: Request, default: str) -> RedirectResponse:
        ref = request.headers.get("referer") or ""
        m = re.match(r"^https?://[^/]+(/[^\s]*)$", ref)
        return RedirectResponse(m.group(1) if m else default, status_code=303)

    # ================================================================ equipment inventory
    @app.get("/equipment", response_class=HTMLResponse)
    def equipment_list(request: Request, site: str = "", modality: str = "", show_inactive: int = 0):
        u = require(request)
        with Session() as db:
            q = db.query(Equipment)
            if site:
                q = q.filter(Equipment.site == site)
            if modality:
                q = q.filter(Equipment.modality == modality)
            if not show_inactive:
                q = q.filter(Equipment.active.is_(True))
            items = q.order_by(Equipment.site, Equipment.modality, Equipment.name).all()
        return render(request, "equipment_list.html", user=u, items=items, site=site, modality=modality,
                      show_inactive=show_inactive, now=now_local())

    @app.get("/equipment/new", response_class=HTMLResponse)
    def equipment_new(request: Request):
        u = require(request, "physics")
        return render(request, "equipment_edit.html", user=u, e=None, error=None, templates_=[], assigned=[])

    def _save_equipment(e: Equipment, form) -> list[str]:
        changes = []
        fields = ["name", "modality", "site", "location", "manufacturer", "model", "serial", "service_vendor",
                  "service_contract", "service_phone", "notes", "barcode", "contact_email", "escalation_email"]
        for f in fields:
            if f in ("name", "modality") and e.from_config:
                continue  # defined in the config file
            if f in form:
                v = str(form[f]).strip() or None
                if f == "site":
                    v = v or "Main"
                if getattr(e, f) != v:
                    changes.append(f)
                    setattr(e, f, v)
        for f in ("install_date", "contract_expires", "accreditation_expires", "survey_date"):
            if f in form:
                v = _date(form[f])
                if getattr(e, f) != v:
                    changes.append(f)
                    setattr(e, f, v)
        if "operating_days" in form or "has_days" in form:
            days = form.getlist("operating_days") if hasattr(form, "getlist") else []
            if (e.operating_days or []) != days:
                e.operating_days = days or None
                changes.append("operating days")
        if "intracavitary_form" in form:
            ic = form.get("intracavitary") == "1"
            if bool(e.intracavitary) != ic:
                e.intracavitary = ic
                changes.append("endocavity")
        active = form.get("active", "1") == "1"
        if e.active != active:
            e.active = active
            changes.append("activated" if active else "retired")
        return changes

    @app.post("/equipment/new")
    async def equipment_create(request: Request):
        u = require(request, "physics")
        form = await request.form()
        eid = catalog.slug(str(form.get("id") or form.get("name") or ""))
        if not form.get("name") or form.get("modality") not in MODALITIES:
            raise HTTPException(400, "Name and modality are required")
        with Session() as db:
            if db.get(Equipment, eid):
                eid = f"{eid}_{uuid.uuid4().hex[:4]}"
            e = Equipment(id=eid, name=str(form["name"]).strip(), modality=str(form["modality"]))
            db.add(e)
            _save_equipment(e, form)
            # default tests for the modality (e.g. monitor daily + weekly for a reading monitor)
            tests = [t.id for t in db.query(TestTemplate).filter_by(modality=e.modality, active=True)
                     if t.frequency in ("daily", "weekly")]
            if e.modality == "DISPLAY" and "display_weekly_mammo" in tests:
                # a mammography reading station gets the 420 cd/m² weekly test instead of the general one
                mammo = any(w in f"{e.name} {e.location or ''}".lower() for w in ("mammo", "breast", "tomo", "mg"))
                tests.remove("display_weekly" if mammo and "display_weekly" in tests else "display_weekly_mammo")
            e.tests = tests or None
            audit(db, u.username, "equipment_added", f"{e.name} ({e.modality}, {e.site})", scanner_id=eid)
            db.commit()
        catalog.reload(cfg, Session)
        return RedirectResponse(f"/equipment/{eid}", status_code=303)

    @app.get("/equipment/{eid}", response_class=HTMLResponse)
    def equipment_page(request: Request, eid: str):
        u = require(request)
        with Session() as db:
            e = db.get(Equipment, eid)
            if not e:
                raise HTTPException(404)
            tmpl = db.query(TestTemplate).filter_by(active=True).order_by(TestTemplate.modality, TestTemplate.name).all()
            docs = db.query(Document).filter_by(equipment_id=eid).order_by(Document.uploaded_at.desc()).all()
            events = (db.query(ServiceEvent).filter_by(scanner_id=eid).order_by(ServiceEvent.opened_at.desc())
                      .limit(20).all())
        sd = cfg.scanners.get(eid)
        return render(request, "equipment_edit.html", user=u, e=e, error=None, templates_=tmpl,
                      assigned=e.tests or [], scanner=sd, docs=docs, events=events,
                      image_tests=[cfg.protocols[p] for p in (cfg.base_scanners[eid].protocols
                                                             if eid in cfg.base_scanners else [])]
                      + [cfg.protocols[p] for p in (e.tests or []) if p.startswith("ph_") and p in cfg.protocols])

    @app.post("/equipment/{eid}")
    async def equipment_save(request: Request, eid: str):
        u = require(request, "physics")
        form = await request.form()
        with Session() as db:
            e = db.get(Equipment, eid)
            if not e:
                raise HTTPException(404)
            changes = _save_equipment(e, form)
            if form.get("tests_form") == "1":
                tests = list(form.getlist("tests"))
                # phantom-builder tests are assigned on the phantom's page; keep them
                tests += [t for t in (e.tests or []) if t.startswith("ph_") and t not in tests]
                if tests != (e.tests or []):
                    changes.append(f"tests -> {', '.join(tests) or 'none'}")
                    e.tests = tests or None
            if changes:
                audit(db, u.username, "equipment_changed", f"{e.name}: {', '.join(changes)}", scanner_id=eid)
            db.commit()
        catalog.reload(cfg, Session)
        return RedirectResponse(f"/equipment/{eid}", status_code=303)

    # ================================================================ checklist / form entry
    def _form_protocol(scanner_id: str, protocol_id: str):
        s = cfg.scanners.get(scanner_id)
        p = cfg.protocols.get(protocol_id)
        if not s or not p or p.kind != "form" or protocol_id not in s.protocols:
            raise HTTPException(404, "That test is not assigned to this equipment")
        return s, p

    def _apply_form(db, sess: QCSession, p, form, user) -> list[str]:
        return forms.fill(sess, p, form, user.username, _num)

    @app.get("/forms/{scanner_id}/{protocol_id}", response_class=HTMLResponse)
    def form_new(request: Request, scanner_id: str, protocol_id: str):
        u = require(request, "manual_entry")
        s, p = _form_protocol(scanner_id, protocol_id)
        values, texts, last_vals, last_texts, last = {}, {}, {}, {}, None
        with Session() as db:
            last = (db.query(QCSession).filter_by(scanner_id=scanner_id, protocol_id=protocol_id, voided=False,
                                                  source="form").order_by(QCSession.acquired_at.desc()).first())
            if last:
                last_vals = {m.metric_key: m.value for m in last.measurements}
                last_texts = (last.header or {}).get("_form") or {}
                for it in p.items:
                    k, t = it.get("key"), it.get("type")
                    if it.get("carry") is False:
                        continue
                    # Settings (choices, text) carry over; numbers only when the item says carry: true.
                    # Pass/fail items are never pre-filled, so nothing is ticked without being checked.
                    if t in ("choice", "text") and last_texts.get(k):
                        texts[k] = last_texts[k]
                    elif t == "number" and it.get("carry") and last_vals.get(k) is not None:
                        values[k] = last_vals[k]
            eq = db.get(Equipment, scanner_id)
            machine = {k: getattr(eq, k) for k in ("manufacturer", "model", "serial", "location")
                       if eq is not None and getattr(eq, k, None)}
        return render(request, "form_entry.html", user=u, scanner=s, p=p, sess=None, values=values, texts=texts,
                      today=now_local(), last=last, last_vals=last_vals, last_texts=last_texts,
                      prefilled=bool(values or texts), machine=machine)

    @app.post("/forms/{scanner_id}/{protocol_id}")
    async def form_submit(request: Request, scanner_id: str, protocol_id: str):
        u = require(request, "manual_entry")
        s, p = _form_protocol(scanner_id, protocol_id)
        form = await request.form()
        when = now_local()
        if form.get("performed"):
            try:
                when = datetime.fromisoformat(str(form["performed"]))
            except ValueError:
                raise HTTPException(400, "Bad date/time")
            if when > now_local() + timedelta(minutes=5):
                raise HTTPException(400, "Date is in the future")
        with Session() as db:
            sess = QCSession(scanner_id=scanner_id, protocol_id=protocol_id, group_key=f"form|{uuid.uuid4().hex}",
                             acquired_at=when, source="form", n_images=0, analysis_version="form",
                             header={"PerformedBy": u.display})
            db.add(sess)
            _apply_form(db, sess, p, form, u)
            db.flush()
            audit(db, u.username, "form_entered", f"{p.name}: {sess.status}", scanner_id=scanner_id,
                  session_id=sess.id)
            if records.in_signed_period(db, scanner_id, when):
                sess.locked = True
                audit(db, "system", "entered_into_signed_period", "locked: the period was already signed",
                      scanner_id=scanner_id, session_id=sess.id)
            db.commit()
            sid = sess.id
        pipeline._maybe_alert(sid)
        return RedirectResponse(f"/sessions/{sid}", status_code=303)

    @app.get("/sessions/{session_id}/form", response_class=HTMLResponse)
    def form_edit(request: Request, session_id: int):
        u = require(request, "manual_entry")
        with Session() as db:
            sess = db.get(QCSession, session_id)
            if not sess or sess.source != "form":
                raise HTTPException(404)
            _ = sess.measurements
        if sess.locked or sess.voided:
            raise HTTPException(409, "Locked or voided record")
        s, p = _form_protocol(sess.scanner_id, sess.protocol_id)
        values = {m.metric_key: m.value for m in sess.measurements}
        return render(request, "form_entry.html", user=u, scanner=s, p=p, sess=sess, values=values,
                      texts=(sess.header or {}).get("_form") or {}, today=sess.when)

    @app.post("/sessions/{session_id}/form")
    async def form_update(request: Request, session_id: int):
        u = require(request, "manual_entry")
        form = await request.form()
        with Session() as db:
            sess = db.get(QCSession, session_id)
            if not sess or sess.source != "form":
                raise HTTPException(404)
            if sess.locked or sess.voided:
                raise HTTPException(409, "Locked or voided record")
            s, p = _form_protocol(sess.scanner_id, sess.protocol_id)
            changes = _apply_form(db, sess, p, form, u)
            if changes:
                audit(db, u.username, "form_changed", "; ".join(changes)[:4000], scanner_id=sess.scanner_id,
                      session_id=session_id, reason=str(form.get("reason") or "").strip() or None)
            db.commit()
        pipeline._maybe_alert(session_id)
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    # ================================================================ test builder
    @app.get("/tests", response_class=HTMLResponse)
    def tests_index(request: Request):
        u = require(request)
        with Session() as db:
            tmpl = db.query(TestTemplate).order_by(TestTemplate.modality, TestTemplate.name).all()
            overrides = {(o.protocol_id, o.metric_key) for o in db.query(ToleranceOverride)}
            usage = {}
            for e in db.query(Equipment).filter_by(active=True):
                for t in (e.tests or []):
                    usage[t] = usage.get(t, 0) + 1
        image = [p for p in cfg.base_protocols.values()]
        return render(request, "tests.html", user=u, tmpl=tmpl, image=image, overrides=overrides, usage=usage)

    def _items_from_form(form) -> list[dict]:
        rows = []
        idx = sorted({int(k.split("_", 2)[1]) for k in form.keys() if re.match(r"^i_\d+_label$", k)})
        for i in idx:
            g = lambda f: str(form.get(f"i_{i}_{f}") or "").strip()
            label = g("label")
            if not label:
                continue  # blank rows are ignored; clearing the label deletes an item
            it = {"key": g("key") or catalog.slug(label)[:30], "label": label, "type": g("type") or "passfail"}
            try:
                order = float(g("order") or i)
            except ValueError:
                order = i
            for f in ("units", "formula", "help"):
                if g(f):
                    it[f] = g(f)
            if g("choices"):
                it["choices"] = [c.strip() for c in g("choices").split(",") if c.strip()]
            for f in LIMIT_FIELDS:
                if g(f):
                    it[f] = g(f)
            rows.append((order, it))
        items = [it for _, it in sorted(rows, key=lambda r: r[0])]
        for it in items:
            for f in LIMIT_FIELDS:
                if f in it:
                    try:
                        it[f] = float(it[f])
                    except ValueError:
                        pass  # reported by validate_items
        return items

    @app.get("/tests/new", response_class=HTMLResponse)
    def test_new(request: Request, copy_from: str = ""):
        u = require(request, "physics")
        t = None
        if copy_from:
            with Session() as db:
                src = db.get(TestTemplate, copy_from)
                if src:
                    t = TestTemplate(id="", name=f"{src.name} (copy)", modality=src.modality, frequency=src.frequency,
                                     description=src.description, items=src.items)
        return render(request, "test_edit.html", user=u, t=t, errors=[], is_new=True)

    @app.get("/tests/{tid}", response_class=HTMLResponse)
    def test_edit(request: Request, tid: str):
        u = require(request)
        with Session() as db:
            t = db.get(TestTemplate, tid)
            if not t:
                raise HTTPException(404)
            history = (db.query(AuditLog).filter(AuditLog.action.in_(["test_created", "test_changed"]),
                                                 AuditLog.detail.like(f"{tid}:%")).order_by(AuditLog.at.desc()).all())
        return render(request, "test_edit.html", user=u, t=t, errors=[], is_new=False, history=history)

    @app.post("/tests/save")
    async def test_save(request: Request):
        u = require(request, "physics")
        form = await request.form()
        items = _items_from_form(form)
        errors = catalog.validate_items(items)
        name = str(form.get("name") or "").strip()
        modality, frequency = str(form.get("modality")), str(form.get("frequency"))
        if not name:
            errors.insert(0, "Name is required")
        if modality not in MODALITIES or frequency not in FREQUENCIES:
            errors.insert(0, "Choose a modality and frequency")
        tid = str(form.get("id") or "").strip()
        is_new = not tid
        with Session() as db:
            if is_new:
                tid = catalog.slug(name)
                if db.get(TestTemplate, tid) or tid in cfg.base_protocols:
                    tid = f"{tid}_{uuid.uuid4().hex[:4]}"
            t = db.get(TestTemplate, tid)
            if errors:
                draft = TestTemplate(id="" if is_new else tid, name=name, modality=modality, frequency=frequency,
                                     description=form.get("description"), items=items,
                                     active=form.get("active", "1") == "1")
                return render(request, "test_edit.html", user=u, t=draft, errors=errors, is_new=is_new)
            if t is None:
                t = TestTemplate(id=tid, name=name, modality=modality, frequency=frequency, items=items, version=1)
                db.add(t)
                action, detail = "test_created", f"{tid}: {name} ({len(items)} items, {frequency})"
            else:
                diff = []
                if t.name != name:
                    diff.append(f"name '{t.name}' -> '{name}'")
                if t.frequency != frequency:
                    diff.append(f"frequency {t.frequency} -> {frequency}")
                old = {i["key"]: i for i in t.items}
                new = {i["key"]: i for i in items}
                for k in new.keys() - old.keys():
                    diff.append(f"added '{new[k]['label']}'")
                for k in old.keys() - new.keys():
                    diff.append(f"removed '{old[k]['label']}'")
                for k in new.keys() & old.keys():
                    if new[k] != old[k]:
                        lim = {f: new[k].get(f) for f in LIMIT_FIELDS if new[k].get(f) != old[k].get(f)}
                        diff.append(f"changed '{new[k]['label']}'" + (f" limits {lim}" if lim else ""))
                active = form.get("active", "1") == "1"
                if t.active != active:
                    diff.append("activated" if active else "retired")
                t.version += 1
                action, detail = "test_changed", f"{tid}: v{t.version}: " + ("; ".join(diff) or "no change")
            t.name, t.modality, t.frequency, t.items = name, modality, frequency, items
            t.description = str(form.get("description") or "").strip() or None
            t.active = form.get("active", "1") == "1"
            t.updated_at, t.updated_by = now_local(), u.username
            audit(db, u.username, action, detail[:4000], reason=str(form.get("reason") or "").strip() or None)
            db.commit()
        catalog.reload(cfg, Session)
        return RedirectResponse(f"/tests/{tid}", status_code=303)

    @app.get("/tests/limits/{protocol_id}", response_class=HTMLResponse)
    def limits_page(request: Request, protocol_id: str):
        u = require(request)
        base = cfg.base_protocols.get(protocol_id)
        if not base:
            raise HTTPException(404)
        with Session() as db:
            ov = {o.metric_key: o for o in db.query(ToleranceOverride).filter_by(protocol_id=protocol_id)}
            history = (db.query(AuditLog).filter(AuditLog.action == "limits_changed",
                                                 AuditLog.detail.like(f"{protocol_id}:%"))
                       .order_by(AuditLog.at.desc()).all())
        return render(request, "limits.html", user=u, base=base, current=cfg.protocols[protocol_id], ov=ov,
                      history=history)

    @app.post("/tests/limits/{protocol_id}")
    async def limits_save(request: Request, protocol_id: str):
        u = require(request, "physics")
        base = cfg.base_protocols.get(protocol_id)
        if not base:
            raise HTTPException(404)
        form = await request.form()
        reason = str(form.get("reason") or "").strip()
        if not reason:
            raise HTTPException(400, "A reason is required to change limits")
        changes = []
        with Session() as db:
            for key, bm in base.metrics.items():
                cur = cfg.protocols[protocol_id].metrics[key]
                if form.get(f"{key}__reset") == "1":
                    o = db.query(ToleranceOverride).filter_by(protocol_id=protocol_id, metric_key=key).one_or_none()
                    if o:
                        db.delete(o)
                        changes.append(f"{key} reset to config file ({bm.describe()})")
                    continue
                tol = {f: _num(form.get(f"{key}__{f}")) for f in LIMIT_FIELDS}
                tol = {f: v for f, v in tol.items() if v is not None}
                if bm.baseline or form.get(f"{key}__b_warn") or form.get(f"{key}__b_fail"):
                    bw, bf = _num(form.get(f"{key}__b_warn")), _num(form.get(f"{key}__b_fail"))
                    if bw is not None or bf is not None:
                        rel = form.get(f"{key}__b_rel") == "1"
                        tol["baseline"] = {"warn": bw / 100 if rel and bw is not None else bw,
                                           "fail": bf / 100 if rel and bf is not None else bf, "relative": rel}
                if bm.previous or cur.previous:
                    pw, pf = _num(form.get(f"{key}__p_warn")), _num(form.get(f"{key}__p_fail"))
                    if pw is not None or pf is not None:
                        tol["previous"] = {"warn": pw, "fail": pf,
                                           "units": (cur.previous or bm.previous or {}).get("units", "abs")}
                tol = _norm(tol)
                old = _norm({f: getattr(cur, f) for f in TOLERANCE_FIELDS if getattr(cur, f) is not None})
                if tol == old:
                    continue
                file_tol = _norm({f: getattr(bm, f) for f in TOLERANCE_FIELDS if getattr(bm, f) is not None})
                o = db.query(ToleranceOverride).filter_by(protocol_id=protocol_id, metric_key=key).one_or_none()
                if tol == file_tol:
                    if o:
                        db.delete(o)
                else:
                    if o is None:
                        o = ToleranceOverride(protocol_id=protocol_id, metric_key=key, tolerance=tol)
                        db.add(o)
                    o.tolerance, o.set_by, o.set_at, o.note = tol, u.username, now_local(), reason
                probe = type(cur)(key=key, label=cur.label, units=cur.units, **tol)
                changes.append(f"{cur.label}: {cur.describe()} -> {probe.describe()}")
            if changes:
                audit(db, u.username, "limits_changed", f"{protocol_id}: " + "; ".join(changes), reason=reason)
            db.commit()
        catalog.reload(cfg, Session)
        return RedirectResponse(f"/tests/limits/{protocol_id}", status_code=303)

    # ================================================================ staff, credentials, CE
    def _staff_rows(db, site=""):
        q = db.query(Staff).filter_by(active=True)
        if site:
            q = q.filter((Staff.site == site) | (Staff.site.is_(None)))
        now = now_local()
        rows = []
        for st in q.order_by(Staff.name):
            creds = db.query(Credential).filter_by(staff_id=st.id, active=True).all()
            ce = expiry.ce_status(db, st, now)
            xp = expiry.experience_status(db, st, now)
            soonest = min([c.expires for c in creds if c.expires], default=None)
            rows.append({"st": st, "creds": creds, "ce": ce, "xp": xp, "soonest": soonest,
                         "xp_short": [r for r in xp if not r["ok"]],
                         "expired": [c for c in creds if c.expires and c.expires < now],
                         "soon": [c for c in creds if c.expires and now <= c.expires < now + timedelta(days=60)],
                         "ce_short": [r for r in ce if not r["ok"]]})
        return rows

    @app.get("/staff", response_class=HTMLResponse)
    def staff_index(request: Request, site: str = ""):
        u = require(request, "staff_view")
        with Session() as db:
            expiry.seed_requirements(db)
            expiry.seed_experience(db)
            db.commit()
            rows = _staff_rows(db, site)
            reqs = db.query(CERequirement).order_by(CERequirement.name).all()
            xreqs = db.query(ExperienceRequirement).order_by(ExperienceRequirement.name).all()
        return render(request, "staff.html", user=u, rows=rows, reqs=reqs, xreqs=xreqs, site=site, now=now_local(),
                      titles=expiry.STAFF_TITLES, kinds=expiry.CREDENTIAL_KINDS,
                      imported=request.query_params.get("imported"), import_errors=request.query_params.get("errors"))

    @app.post("/staff")
    async def staff_add(request: Request):
        u = require(request, "staff")
        form = await request.form()
        if not str(form.get("name") or "").strip():
            raise HTTPException(400, "Name is required")
        with Session() as db:
            st = Staff(name=str(form["name"]).strip(), title=str(form.get("title") or "") or None,
                       modalities=list(form.getlist("modalities")) or None,
                       site=str(form.get("site") or "").strip() or None,
                       email=str(form.get("email") or "").strip() or None,
                       username=str(form.get("username") or "").strip() or None)
            db.add(st)
            db.flush()
            audit(db, u.username, "staff_added", f"{st.name} ({st.title})")
            db.commit()
            sid = st.id
        return RedirectResponse(f"/staff/{sid}", status_code=303)

    @app.get("/staff/{sid}", response_class=HTMLResponse)
    def staff_page(request: Request, sid: int):
        u = require(request, "staff_view")
        with Session() as db:
            st = db.get(Staff, sid)
            if not st:
                raise HTTPException(404)
            creds = db.query(Credential).filter_by(staff_id=sid).order_by(Credential.active.desc(), Credential.expires).all()
            ce = db.query(CEEntry).filter_by(staff_id=sid).order_by(CEEntry.date.desc()).all()
            status = expiry.ce_status(db, st)
            expiry.seed_experience(db)
            db.commit()
            xp = expiry.experience_status(db, st)
            xentries = (db.query(ExperienceEntry).filter_by(staff_id=sid)
                        .order_by(ExperienceEntry.voided, ExperienceEntry.date.desc()).limit(200).all())
            facilities = sorted({e.site for e in db.query(Equipment).filter_by(active=True) if e.site})
            units = [e for e in db.query(Equipment).filter_by(active=True, modality="MG")]
            docs = db.query(Document).filter_by(staff_id=sid).order_by(Document.uploaded_at.desc()).all()
        return render(request, "staff_person.html", user=u, st=st, creds=creds, ce=ce, status=status, docs=docs,
                      xp=xp, xentries=xentries, facilities=facilities, mg_units=units,
                      kinds=expiry.CREDENTIAL_KINDS, titles=expiry.STAFF_TITLES, now=now_local())

    @app.post("/staff/{sid}")
    async def staff_edit(request: Request, sid: int):
        u = require(request, "staff")
        form = await request.form()
        with Session() as db:
            st = db.get(Staff, sid)
            if not st:
                raise HTTPException(404)
            st.name = str(form.get("name") or st.name).strip()
            st.title = str(form.get("title") or "") or None
            st.modalities = list(form.getlist("modalities")) or None
            st.site = str(form.get("site") or "").strip() or None
            st.email = str(form.get("email") or "").strip() or None
            st.active = form.get("active", "1") == "1"
            audit(db, u.username, "staff_changed", f"{st.name}")
            db.commit()
        return RedirectResponse(f"/staff/{sid}", status_code=303)

    @app.post("/staff/{sid}/credential")
    async def credential_add(request: Request, sid: int):
        u = require(request, "staff")
        form = await request.form()
        with Session() as db:
            st = db.get(Staff, sid)
            if not st:
                raise HTTPException(404)
            c = Credential(staff_id=sid, kind=str(form.get("kind") or "Other"),
                           number=str(form.get("number") or "").strip() or None,
                           issued=_date(form.get("issued")), expires=_date(form.get("expires")),
                           notes=str(form.get("notes") or "").strip() or None)
            # renewing: retire the previous credential of the same kind
            for old in db.query(Credential).filter_by(staff_id=sid, kind=c.kind, active=True):
                old.active = False
            db.add(c)
            audit(db, u.username, "credential_added", f"{st.name}: {c.kind} expires {c.expires:%Y-%m-%d}"
                  if c.expires else f"{st.name}: {c.kind}")
            db.commit()
        return RedirectResponse(f"/staff/{sid}", status_code=303)

    @app.post("/staff/{sid}/ce")
    async def ce_add(request: Request, sid: int):
        u = require(request, "ce_entry")
        form = await request.form()
        hours = _num(form.get("hours"))
        if not hours or hours <= 0 or not str(form.get("title") or "").strip():
            raise HTTPException(400, "Title and hours are required")
        with Session() as db:
            st = db.get(Staff, sid)
            if not st:
                raise HTTPException(404)
            if u.role not in ("admin", "physicist") and st.username != u.username:
                raise HTTPException(403, "You can only add CE for yourself")
            e = CEEntry(staff_id=sid, date=_date(form.get("date")) or now_local(), hours=hours,
                        category=str(form.get("category") or "").strip() or None,
                        title=str(form["title"]).strip(), provider=str(form.get("provider") or "").strip() or None,
                        entered_by=u.username)
            db.add(e)
            audit(db, u.username, "ce_added", f"{st.name}: {hours:g} h {e.category or ''} '{e.title}'")
            db.commit()
        return RedirectResponse(f"/staff/{sid}", status_code=303)

    def _can_log(u, st):
        return u.role in ("admin", "physicist") or (st.username and st.username == u.username)

    @app.post("/staff/{sid}/experience")
    async def experience_add(request: Request, sid: int):
        u = require(request, "ce_entry")
        form = await request.form()
        kind = "survey" if form.get("kind") == "survey" else "exams"
        with Session() as db:
            st = db.get(Staff, sid)
            if not st:
                raise HTTPException(404)
            if not _can_log(u, st):
                raise HTTPException(403, "You can only log experience for yourself")
            d = _date(form.get("date"))
            if not d:
                raise HTTPException(400, "Date is required")
            if kind == "survey":
                fac, unit = str(form.get("facility") or "").strip(), str(form.get("unit") or "").strip()
                if not fac or not unit:
                    raise HTTPException(400, "Facility and unit are required for a survey")
                e = ExperienceEntry(staff_id=sid, kind="survey", date=d, modality=str(form.get("modality") or "MG"),
                                    count=1, facility=fac, unit=unit, notes=str(form.get("notes") or "").strip() or None,
                                    source="manual", entered_by=u.username)
                what = f"survey of {unit} at {fac} on {d:%Y-%m-%d}"
            else:
                n = int(_num(form.get("count")) or 0)
                if n <= 0:
                    raise HTTPException(400, "Number of exams is required")
                e = ExperienceEntry(staff_id=sid, kind="exams", date=d, modality=str(form.get("modality") or "MG"),
                                    count=n, notes=str(form.get("notes") or "").strip() or None, source="manual",
                                    entered_by=u.username)
                what = f"{n} {e.modality} exams, period ending {d:%Y-%m-%d}"
            db.add(e)
            audit(db, u.username, "experience_added", f"{st.name}: {what}")
            db.commit()
        return RedirectResponse(f"/staff/{sid}#experience", status_code=303)

    @app.post("/staff/{sid}/experience/{eid}/void")
    async def experience_void(request: Request, sid: int, eid: int):
        u = require(request, "ce_entry")
        form = await request.form()
        reason = str(form.get("reason") or "").strip()
        if not reason:
            raise HTTPException(400, "A reason is required")
        with Session() as db:
            st, e = db.get(Staff, sid), db.get(ExperienceEntry, eid)
            if not st or not e or e.staff_id != sid:
                raise HTTPException(404)
            if not _can_log(u, st):
                raise HTTPException(403)
            e.voided, e.void_reason = True, reason
            audit(db, u.username, "experience_voided", f"{st.name}: entry {eid}", reason=reason)
            db.commit()
        return RedirectResponse(f"/staff/{sid}#experience", status_code=303)

    @app.post("/staff-experience/import")
    async def experience_import(request: Request):
        """Paste monthly exam counts from RIS: one line per person and period.
        name or login, period end date (YYYY-MM-DD or YYYY-MM), modality, count"""
        u = require(request, "staff")
        form = await request.form()
        text = str(form.get("rows") or "")
        added, errors = 0, []
        with Session() as db:
            people = db.query(Staff).filter_by(active=True).all()
            by_key = {}
            for p in people:
                by_key[p.name.strip().lower()] = p
                if p.username:
                    by_key[p.username.strip().lower()] = p
            for i, line in enumerate(text.splitlines(), 1):
                if not line.strip() or line.lower().startswith(("name", "#")):
                    continue
                parts = [x.strip() for x in (line.split("\t") if "\t" in line else line.split(","))]
                if len(parts) < 4:
                    errors.append(f"line {i}: need 4 columns")
                    continue
                who, when, mod, cnt = parts[:4]
                st = by_key.get(who.lower())
                if not st:
                    errors.append(f"line {i}: no staff member '{who}'")
                    continue
                if len(when) == 7:   # YYYY-MM -> last day of that month
                    y, m = int(when[:4]), int(when[5:7])
                    d = datetime(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
                else:
                    d = _date(when)
                n = _num(cnt)
                if not d or not n or n <= 0:
                    errors.append(f"line {i}: bad date or count")
                    continue
                db.add(ExperienceEntry(staff_id=st.id, kind="exams", date=d, modality=mod.upper()[:16], count=int(n),
                                       source="import", entered_by=u.username))
                added += 1
            if added:
                audit(db, u.username, "experience_imported", f"{added} exam-count row(s)")
            db.commit()
        from urllib.parse import quote
        return RedirectResponse(f"/staff?imported={added}&errors={quote('; '.join(errors[:10]))}#experience", status_code=303)

    @app.post("/staff-experience/requirements")
    async def xreq_save(request: Request):
        u = require(request, "staff")
        form = await request.form()
        with Session() as db:
            if form.get("delete"):
                r = db.get(ExperienceRequirement, int(form["delete"]))
                if r:
                    audit(db, u.username, "experience_requirement_removed", r.name)
                    db.delete(r)
            else:
                kind = "survey" if form.get("kind") == "survey" else "exams"
                r = ExperienceRequirement(
                    name=str(form.get("name") or "").strip(), kind=kind, modality=str(form.get("modality") or "MG"),
                    applies_to_title=str(form.get("title") or "") or None,
                    window_months=int(_num(form.get("window_months")) or 24), min_count=int(_num(form.get("min_count")) or 0),
                    min_facilities=int(_num(form.get("min_facilities")) or 0) or None if kind == "survey" else None,
                    waived_by=str(form.get("waived_by") or "") or None, source=str(form.get("source") or "").strip() or None)
                if not r.name or r.min_count <= 0:
                    raise HTTPException(400, "Name and a minimum number are required")
                db.add(r)
                audit(db, u.username, "experience_requirement_added", f"{r.name}: {r.min_count} / {r.window_months} months")
            db.commit()
        return RedirectResponse("/staff#experience", status_code=303)

    @app.post("/staff-requirements")
    async def req_save(request: Request):
        u = require(request, "staff")
        form = await request.form()
        with Session() as db:
            if form.get("delete"):
                r = db.get(CERequirement, int(form["delete"]))
                if r:
                    audit(db, u.username, "ce_requirement_removed", r.name)
                    db.delete(r)
            else:
                r = CERequirement(name=str(form.get("name") or "").strip(), hours=_num(form.get("hours")) or 0,
                                  window_months=int(_num(form.get("window_months")) or 24),
                                  category=str(form.get("category") or "").strip() or None,
                                  applies_to_modality=str(form.get("modality") or "") or None,
                                  applies_to_title=str(form.get("title") or "") or None)
                if not r.name or r.hours <= 0:
                    raise HTTPException(400, "Name and hours are required")
                db.add(r)
                audit(db, u.username, "ce_requirement_added", f"{r.name}: {r.hours:g} h / {r.window_months} months")
            db.commit()
        return RedirectResponse("/staff", status_code=303)

    # ================================================================ documents / attachments
    @app.get("/documents", response_class=HTMLResponse)
    def documents(request: Request, equipment: str = "", doc_type: str = "", show_void: int = 0):
        u = require(request)
        with Session() as db:
            q = db.query(Document)
            if equipment:
                q = q.filter(Document.equipment_id == equipment)
            if doc_type:
                q = q.filter(Document.doc_type == doc_type)
            if not show_void:
                q = q.filter(Document.voided.is_(False))
            if not h.can(u.role, "staff_view"):
                q = q.filter(Document.staff_id.is_(None))
            docs = q.order_by(Document.uploaded_at.desc()).limit(500).all()
            equipment_rows = db.query(Equipment).order_by(Equipment.site, Equipment.name).all()
        return render(request, "documents.html", user=u, docs=docs, equipment=equipment, doc_type=doc_type,
                      equipment_rows=equipment_rows, show_void=show_void, max_mb=max_mb, now=now_local())

    @app.post("/documents")
    async def document_upload(request: Request, file: UploadFile = File(...), title: str = Form(""),
                              doc_type: str = Form("other"), doc_date: str = Form(""), expires: str = Form(""),
                              equipment_id: str = Form(""), session_id: str = Form(""),
                              service_event_id: str = Form(""), staff_id: str = Form("")):
        u = require(request, "documents")
        if staff_id and not h.can(u.role, "staff_view"):
            raise HTTPException(403)
        name = Path(file.filename or "file").name
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED_EXT:
            raise HTTPException(400, f"File type {ext or '(none)'} not allowed. Allowed: {', '.join(sorted(ALLOWED_EXT))}")
        if doc_type not in DOC_TYPES:
            doc_type = "other"
        stored = f"{uuid.uuid4().hex}{ext}"
        dest = doc_dir / stored
        sha, size = hashlib.sha256(), 0
        with dest.open("wb") as out:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > max_mb * 1024 * 1024:
                    out.close()
                    dest.unlink(missing_ok=True)
                    raise HTTPException(413, f"File larger than {max_mb} MB")
                sha.update(chunk)
                out.write(chunk)
        dest.chmod(0o440)
        with Session() as db:
            sid_ = int(session_id) if session_id.strip().isdigit() else None
            if sid_ and not equipment_id:
                s = db.get(QCSession, sid_)
                equipment_id = s.scanner_id if s else ""
            evid = int(service_event_id) if service_event_id.strip().isdigit() else None
            if evid and not equipment_id:
                ev = db.get(ServiceEvent, evid)
                equipment_id = ev.scanner_id if ev else ""
            d = Document(title=title.strip() or name, doc_type=doc_type, filename=name, stored_as=stored, size=size,
                         sha256=sha.hexdigest(), equipment_id=equipment_id or None, session_id=sid_,
                         service_event_id=evid, staff_id=int(staff_id) if staff_id.strip().isdigit() else None,
                         doc_date=_date(doc_date), expires=_date(expires), uploaded_by=u.username)
            db.add(d)
            db.flush()
            audit(db, u.username, "document_uploaded", f"{DOC_TYPES[doc_type]}: {d.title} ({name}, {size} bytes, "
                  f"sha256 {d.sha256[:12]})", scanner_id=d.equipment_id, session_id=sid_)
            db.commit()
        return back(request, "/documents")

    def _doc(db, doc_id: int, u) -> Document:
        d = db.get(Document, doc_id)
        if not d:
            raise HTTPException(404)
        if d.staff_id and not h.can(u.role, "staff_view"):
            raise HTTPException(403)
        return d

    @app.get("/documents/{doc_id}/download")
    def document_download(request: Request, doc_id: int):
        u = require(request)
        with Session() as db:
            d = _doc(db, doc_id, u)
        p = (doc_dir / d.stored_as).resolve()
        if p.parent != doc_dir.resolve() or not p.exists():
            raise HTTPException(404, "File missing from storage")
        # always a download, never rendered in the browser
        return FileResponse(p, media_type="application/octet-stream", filename=d.filename,
                            headers={"Content-Disposition": f'attachment; filename="{d.filename}"'})

    @app.post("/documents/{doc_id}/void")
    def document_void(request: Request, doc_id: int, reason: str = Form(...)):
        u = require(request, "physics")
        if not reason.strip():
            raise HTTPException(400, "A reason is required")
        with Session() as db:
            d = _doc(db, doc_id, u)
            d.voided, d.void_reason = True, reason.strip()
            audit(db, u.username, "document_voided", d.title, scanner_id=d.equipment_id, session_id=d.session_id,
                  reason=reason.strip())
            db.commit()
        return back(request, "/documents")

    # ================================================================ corrective action / packets
    def _scope(site: str):
        return [s.id for s in cfg.scanners.values() if s.active and (not site or s.site == site)]

    @app.get("/corrective-actions", response_class=HTMLResponse)
    def corrective(request: Request, days: int = 365, site: str = "", equipment: str = "", format: str = ""):
        u = require(request)
        end = now_local() + timedelta(seconds=1)
        start = end - timedelta(days=days)
        ids = [equipment] if equipment else _scope(site)
        with Session() as db:
            rep = records.corrective_actions(db, cfg, ids, start, end)
        if format == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["session", "failed_at", "equipment", "test", "status", "action", "closed_at", "closed_by",
                        "hours_to_close", "reviewed"])
            for r in rep["rows"]:
                s = r["session"]
                w.writerow([s.id, s.when, s.scanner_id, s.protocol_id, s.status, r["action"] or "",
                            r["closed_at"] or "", r["how"] or "", "" if r["hours"] is None else f"{r['hours']:.1f}",
                            int(r["reviewed"])])
            return Response(buf.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": "attachment; filename=corrective_actions.csv"})
        return render(request, "corrective.html", user=u, rep=rep, days=days, site=site, equipment=equipment)

    def _packet_data(db, eid: str, months: int):
        e = db.get(Equipment, eid)
        if not e or eid not in cfg.scanners:
            raise HTTPException(404)
        end = now_local()
        start = (end.replace(day=1) - timedelta(days=31 * (months - 1))).replace(day=1, hour=0, minute=0, second=0)
        first = (db.query(QCSession).filter_by(scanner_id=eid, voided=False)
                 .order_by(QCSession.acquired_at).first())
        if first and first.when.replace(day=1, hour=0, minute=0, second=0) > start:
            start = first.when.replace(day=1, hour=0, minute=0, second=0, microsecond=0)  # no months before QC began
        monthly = []
        d = start
        while d < end:
            s0, e0 = records.period_bounds("month", d.date())
            comp = records.compliance(db, cfg, eid, s0, e0)
            revs = [r for r in records.active_reviews(db, eid, "month", s0) if not r.invalidated_at]
            monthly.append({"start": s0, "comp": comp, "signed": sorted({r.signer_role for r in revs})})
            d = e0
        docs = (db.query(Document).filter(Document.equipment_id == eid, Document.voided.is_(False))
                .order_by(Document.doc_type, Document.doc_date.desc()).all())
        surveys = [x for x in docs if x.doc_type in ("annual_survey", "acceptance_test", "mqsa_inspection")]
        reviews = (db.query(PeriodReview).filter(PeriodReview.scanner_id == eid, PeriodReview.period_start >= start)
                   .order_by(PeriodReview.period_start).all())
        ca = records.corrective_actions(db, cfg, [eid], start, end + timedelta(seconds=1))
        events = (db.query(ServiceEvent).filter(ServiceEvent.scanner_id == eid, ServiceEvent.opened_at >= start)
                  .order_by(ServiceEvent.opened_at).all())
        last_survey = max((x.doc_date or x.uploaded_at for x in docs if x.doc_type == "annual_survey"), default=None)
        return {"e": e, "scanner": cfg.scanners[eid], "start": start, "end": end, "monthly": monthly, "docs": docs,
                "surveys": surveys, "reviews": reviews, "ca": ca, "events": events, "last_survey": last_survey,
                "survey_overdue": (last_survey is None or (end - last_survey).days > 425), "generated": end}

    @app.get("/equipment/{eid}/packet", response_class=HTMLResponse)
    def packet(request: Request, eid: str, months: int = 12):
        u = require(request)
        with Session() as db:
            data = _packet_data(db, eid, max(1, min(months, 36)))
            audit(db, u.username, "packet_viewed", f"{months} months", scanner_id=eid)
            db.commit()
        return templates.TemplateResponse(request, "packet.html", {"request": request, "user": u, **data,
                                                                   "months": months, "in_zip": False})

    @app.get("/equipment/{eid}/packet.zip")
    def packet_zip(request: Request, eid: str, months: int = 12):
        """Everything a surveyor asks for in one file: the packet page, CSV of results, and stored documents."""
        u = require(request)
        with Session() as db:
            data = _packet_data(db, eid, max(1, min(months, 36)))
            html = templates.get_template("packet.html").render({"request": request, "user": u, **data,
                                                                 "months": months, "in_zip": True, "cfg": cfg})
            rows = (db.query(QCSession, Measurement).join(Measurement, Measurement.session_id == QCSession.id)
                    .filter(QCSession.scanner_id == eid, QCSession.acquired_at >= data["start"])
                    .order_by(QCSession.acquired_at).all())
            audit(db, u.username, "packet_downloaded", f"{months} months, {len(data['docs'])} documents",
                  scanner_id=eid)
            db.commit()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("00_accreditation_packet.html", html)
            c = io.StringIO()
            w = csv.writer(c)
            w.writerow(["session", "date", "test", "session_status", "voided", "metric", "value", "status",
                        "tolerance", "reviewed_by"])
            for s, m in rows:
                w.writerow([s.id, s.when, s.protocol_id, s.status, int(s.voided), m.metric_key, m.value, m.status,
                            m.tolerance_text, s.reviewed_by or ""])
            z.writestr("01_qc_results.csv", c.getvalue())
            manifest = ["file,sha256,type,title"]
            for i, d in enumerate(data["docs"], start=1):
                p = doc_dir / d.stored_as
                if p.exists():
                    arc = f"documents/{i:03d}_{d.doc_type}_{d.filename}"
                    z.write(p, arc)
                    manifest.append(f'"{arc}",{d.sha256},{d.doc_type},"{d.title}"')
            z.writestr("02_documents_manifest.csv", "\n".join(manifest))
        fname = f"{eid}_accreditation_packet_{now_local():%Y%m%d}.zip"
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})
