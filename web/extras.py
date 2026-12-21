"""Cross-machine comparison, shielding (lead aprons), ultrasound probes + disinfection, FDA EQUIP,
notices, escalation and the control-chart view."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta

from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import barcode, catalog, notices, records, spc
from ..db import (
    AuditLog, Equipment, Garment, GarmentInspection, HLDLog, ImageQualityReport, Measurement, NoticeLog,
    PeriodReview, QCSession, audit, now_local,
)

GARMENT_KINDS = {"apron": "Apron (full / wrap)", "vest_skirt": "Vest + skirt", "thyroid": "Thyroid shield",
                 "gonad": "Gonad / ovarian shield", "glasses": "Lead glasses", "gloves": "Lead gloves",
                 "drape": "Drape / table shield", "other": "Other"}
# Commonly used rejection criteria (Lambert & McKeon 2001); the physicist sets local policy.
REJECT_HELP = ("Reject if a defect is larger than 15 mm² over the thyroid or gonads, or larger than 670 mm² "
               "elsewhere on the body (Lambert & McKeon criteria; set your own policy).")
HLD_METHODS = ["trophon (hydrogen peroxide mist)", "Cidex OPA soak", "Revital-Ox / peracetic acid",
               "UV-C system", "Other"]
DEFICIENCIES = ["Positioning", "Compression", "Exposure", "Motion", "Artifact", "Labeling", "Other"]


def _date(v):
    v = (v or "").strip()
    if not v:
        return None
    try:
        return datetime.combine(date.fromisoformat(v), datetime.min.time())
    except ValueError:
        raise HTTPException(400, f"'{v}' is not a date")


def _f(v):
    v = str(v or "").strip()
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        raise HTTPException(400, f"'{v}' is not a number")


def register(app, h) -> None:
    cfg, Session, render, require, templates = h.cfg, h.Session, h.render, h.require, h.templates
    templates.env.globals.update(GARMENT_KINDS=GARMENT_KINDS, barcode_svg=barcode.svg)

    # ================================================================ compare machines
    def _comparable():
        """metric groups that can be compared: same analysis (or test) + same metric key."""
        groups = {}
        for s in cfg.scanners.values():
            if not s.active:
                continue
            for pid in s.protocols:
                p = cfg.protocols[pid]
                fam = p.analysis if p.kind == "image" else p.id
                for k, m in p.metrics.items():
                    g = groups.setdefault(f"{fam}:{k}", {"label": f"{m.label} ({m.units})" if m.units else m.label,
                                                          "family": fam, "key": k, "series": []})
                    g["series"].append((s.id, pid))
        return {k: v for k, v in groups.items() if len({x[0] for x in v["series"]}) > 1}

    @app.get("/compare", response_class=HTMLResponse)
    def compare_page(request: Request, metric: str = "", days: int = 180, site: str = ""):
        u = require(request)
        groups = _comparable()
        if not metric and groups:
            metric = next(iter(groups))
        return render(request, "compare.html", user=u, groups=groups, metric=metric, days=days, site=site)

    @app.get("/api/compare")
    def compare_api(request: Request, metric: str, days: int = 180, site: str = "", normalise: int = 0,
                    scanners: str = ""):
        require(request)
        g = _comparable().get(metric)
        if not g:
            raise HTTPException(404)
        since = now_local() - timedelta(days=days)
        out = []
        with Session() as db:
            for sid, pid in g["series"]:
                s = cfg.scanners[sid]
                if site and s.site != site:
                    continue
                if scanners and sid not in scanners.split(","):
                    continue
                rows = spc.history(db, sid, pid, g["key"], since=since)
                vals = [r[2] for r in rows]
                base = None
                if normalise and vals:
                    lim = spc.limits(db, sid, pid, g["key"])
                    base = lim["mean"] if lim else (sum(vals) / len(vals))
                out.append({"scanner": sid, "name": s.name, "site": s.site, "protocol": cfg.protocols[pid].name,
                            "points": [{"t": r[1].timestamp() * 1000, "v": (r[2] - base) if base is not None else r[2],
                                        "session": r[0]} for r in rows],
                            "mean": (sum(vals) / len(vals)) if vals else None,
                            "sd": (spc.statistics.stdev(vals) if len(vals) > 1 else None), "n": len(vals)})
        m = cfg.protocols[g["series"][0][1]].metrics[g["key"]]
        return {"label": g["label"], "units": m.units, "tolerance": m.describe(), "series": out,
                "normalised": bool(normalise)}

    # ================================================================ shielding
    def _garment_state(db, g: Garment, now):
        last = (db.query(GarmentInspection).filter_by(garment_id=g.id).order_by(GarmentInspection.at.desc()).first())
        due = (last.at + timedelta(days=365)) if last else None
        state = "removed" if g.status == "removed" else ("never" if not last else
                                                         ("overdue" if due < now else
                                                          ("soon" if due < now + timedelta(days=30) else "ok")))
        return last, due, state

    @app.get("/shielding", response_class=HTMLResponse)
    def shielding(request: Request, site: str = "", show_removed: int = 0, msg: str = ""):
        u = require(request)
        now = now_local()
        with Session() as db:
            q = db.query(Garment)
            if site:
                q = q.filter(Garment.site == site)
            if not show_removed:
                q = q.filter(Garment.status != "removed")
            rows = []
            for g in q.order_by(Garment.tag).all():
                last, due, state = _garment_state(db, g, now)
                rows.append({"g": g, "last": last, "due": due, "state": state})
        counts = {k: sum(1 for r in rows if r["state"] == k) for k in ("ok", "soon", "overdue", "never", "removed")}
        return render(request, "shielding.html", user=u, rows=rows, site=site, show_removed=show_removed,
                      counts=counts, msg=msg, now=now)

    @app.post("/shielding")
    async def garment_add(request: Request):
        u = require(request, "service_log")
        form = await request.form()
        with Session() as db:
            tag = str(form.get("tag") or "").strip().upper()
            if not tag:
                n = db.query(Garment).count() + 1
                tag = f"PPE-{n:04d}"
                while db.query(Garment).filter_by(tag=tag).first():
                    n += 1
                    tag = f"PPE-{n:04d}"
            if db.query(Garment).filter_by(tag=tag).first():
                raise HTTPException(400, f"Tag {tag} already exists")
            barcode.codes(tag)
            g = Garment(tag=tag, kind=str(form.get("kind") or "apron"), lead_mm=_f(form.get("lead_mm")),
                        size=str(form.get("size") or "").strip() or None,
                        manufacturer=str(form.get("manufacturer") or "").strip() or None,
                        serial=str(form.get("serial") or "").strip() or None,
                        site=str(form.get("site") or "").strip() or None,
                        location=str(form.get("location") or "").strip() or None,
                        purchased=_date(form.get("purchased")))
            db.add(g)
            audit(db, u.username, "garment_added", f"{tag} {g.kind} {g.lead_mm or ''} mm Pb")
            db.commit()
        return RedirectResponse(f"/shielding/{tag}", status_code=303)

    @app.get("/shielding/scan")
    def garment_scan(request: Request, tag: str = ""):
        """A USB barcode scanner types the tag and Enter into the scan box."""
        require(request)
        tag = tag.strip().upper()
        with Session() as db:
            g = db.query(Garment).filter_by(tag=tag).first()
        if not g:
            return RedirectResponse(f"/shielding?msg=Tag+{tag}+not+found", status_code=303)
        return RedirectResponse(f"/shielding/{tag}#inspect", status_code=303)

    @app.get("/shielding/labels", response_class=HTMLResponse)
    def garment_labels(request: Request, tags: str = ""):
        u = require(request)
        with Session() as db:
            q = db.query(Garment)
            if tags:
                q = q.filter(Garment.tag.in_([t.strip().upper() for t in tags.split(",")]))
            else:
                q = q.filter(Garment.status != "removed")
            items = q.order_by(Garment.tag).all()
        return templates.TemplateResponse(request, "labels.html", {"request": request, "user": u, "items": [
            {"code": g.tag, "line1": GARMENT_KINDS.get(g.kind, g.kind),
             "line2": f"{g.lead_mm or ''} mm Pb {g.size or ''}"} for g in items], "title": "Shielding labels"})

    @app.get("/shielding/report", response_class=HTMLResponse)
    def garment_report(request: Request, year: int | None = None, site: str = ""):
        u = require(request)
        year = year or now_local().year
        start, end = datetime(year, 1, 1), datetime(year + 1, 1, 1)
        with Session() as db:
            q = db.query(GarmentInspection, Garment).join(Garment, Garment.id == GarmentInspection.garment_id) \
                .filter(GarmentInspection.at >= start, GarmentInspection.at < end)
            if site:
                q = q.filter(Garment.site == site)
            insp = q.order_by(Garment.tag, GarmentInspection.at).all()
            invq = db.query(Garment)
            if site:
                invq = invq.filter(Garment.site == site)
            inv = invq.all()
            seen = {g.id for _, g in insp}
            not_insp = [g for g in inv if g.id not in seen and g.status != "removed"
                        and (g.purchased is None or g.purchased < end)]
        return templates.TemplateResponse(request, "shielding_report.html", {
            "request": request, "user": u, "insp": insp, "not_insp": not_insp, "year": year, "site": site,
            "n_inv": len([g for g in inv if g.status != "removed"]), "generated": now_local(),
            "REJECT_HELP": REJECT_HELP, "cfg": cfg})

    @app.get("/shielding/{tag}", response_class=HTMLResponse)
    def garment_page(request: Request, tag: str):
        u = require(request)
        now = now_local()
        with Session() as db:
            g = db.query(Garment).filter_by(tag=tag.upper()).first()
            if not g:
                raise HTTPException(404)
            insp = db.query(GarmentInspection).filter_by(garment_id=g.id).order_by(GarmentInspection.at.desc()).all()
            last, due, state = _garment_state(db, g, now)
        return render(request, "garment.html", user=u, g=g, insp=insp, due=due, state=state, now=now,
                      REJECT_HELP=REJECT_HELP)

    @app.post("/shielding/{tag}/inspect")
    async def garment_inspect(request: Request, tag: str):
        u = require(request, "service_log")
        form = await request.form()
        result = str(form.get("result") or "")
        if result not in ("pass", "fail"):
            raise HTTPException(400, "Choose pass or fail")
        with Session() as db:
            g = db.query(Garment).filter_by(tag=tag.upper()).first()
            if not g:
                raise HTTPException(404)
            action = str(form.get("action") or ("removed" if result == "fail" else "none"))
            i = GarmentInspection(garment_id=g.id, method=str(form.get("method") or "visual+fluoro"), result=result,
                                  defect_mm2=_f(form.get("defect_mm2")),
                                  defect_location=str(form.get("defect_location") or "") or None,
                                  notes=str(form.get("notes") or "").strip() or None, inspector=u.display,
                                  action=action, at=_date(form.get("date")) or now_local())
            db.add(i)
            if result == "fail" and action == "removed":
                g.status = "removed"
            audit(db, u.username, "garment_inspected", f"{g.tag}: {result}" + (f", {action}" if action != "none" else ""))
            db.commit()
        nxt = str(form.get("next") or "")
        return RedirectResponse("/shielding?msg=" + f"{tag}+recorded:+{result}" if nxt == "scan"
                                else f"/shielding/{tag}", status_code=303)

    @app.post("/shielding/{tag}/edit")
    async def garment_edit(request: Request, tag: str):
        u = require(request, "service_log")
        form = await request.form()
        with Session() as db:
            g = db.query(Garment).filter_by(tag=tag.upper()).first()
            if not g:
                raise HTTPException(404)
            g.site = str(form.get("site") or "").strip() or None
            g.location = str(form.get("location") or "").strip() or None
            g.status = "removed" if form.get("status") == "removed" else "in_service"
            g.notes = str(form.get("notes") or "").strip() or None
            audit(db, u.username, "garment_changed", f"{g.tag}: {g.status}, {g.location or ''}")
            db.commit()
        return RedirectResponse(f"/shielding/{tag}", status_code=303)

    # ================================================================ ultrasound probes + HLD
    @app.get("/probes", response_class=HTMLResponse)
    def probes(request: Request, msg: str = ""):
        u = require(request)
        with Session() as db:
            items = (db.query(Equipment).filter_by(modality="USPROBE").order_by(Equipment.parent_id, Equipment.name)
                     .all())
            units = db.query(Equipment).filter_by(modality="US", active=True).order_by(Equipment.name).all()
            last_hld = {}
            for p in items:
                last_hld[p.id] = db.query(HLDLog).filter_by(probe_id=p.id).order_by(HLDLog.at.desc()).first()
            recent = db.query(HLDLog).order_by(HLDLog.at.desc()).limit(30).all()
        return render(request, "probes.html", user=u, items=items, units=units, last_hld=last_hld, recent=recent,
                      msg=msg, methods=HLD_METHODS, now=now_local())

    @app.post("/probes")
    async def probe_add(request: Request):
        u = require(request, "physics")
        form = await request.form()
        name = str(form.get("name") or "").strip()
        if not name:
            raise HTTPException(400, "Name required")
        with Session() as db:
            parent = db.get(Equipment, str(form.get("parent_id") or ""))
            pid = catalog.slug(f"{parent.id if parent else 'probe'}_{name}")
            if db.get(Equipment, pid):
                raise HTTPException(400, "A probe with that name already exists on this unit")
            tag = str(form.get("barcode") or "").strip().upper() or pid.upper()[:30]
            barcode.codes(tag)
            e = Equipment(id=pid, name=name, modality="USPROBE", parent_id=parent.id if parent else None,
                          site=parent.site if parent else "Main", location=parent.name if parent else None,
                          model=str(form.get("model") or "").strip() or None,
                          serial=str(form.get("serial") or "").strip() or None, barcode=tag,
                          intracavitary=form.get("intracavitary") == "1",
                          tests=[t for t in ["us_probe_check"] if t in cfg.protocols] or None)
            db.add(e)
            audit(db, u.username, "probe_added", f"{name} on {parent.name if parent else '-'}", scanner_id=pid)
            db.commit()
        catalog.reload(cfg, Session)
        return RedirectResponse("/probes", status_code=303)

    @app.get("/probes/scan")
    def probe_scan(request: Request, tag: str = ""):
        require(request)
        with Session() as db:
            e = (db.query(Equipment).filter(Equipment.modality == "USPROBE",
                                            (Equipment.barcode == tag.strip().upper()) | (Equipment.id == tag.strip()))
                 .first())
        if not e:
            return RedirectResponse(f"/probes?msg=Probe+{tag}+not+found", status_code=303)
        return RedirectResponse(f"/probes/{e.id}#hld", status_code=303)

    @app.get("/probes/labels", response_class=HTMLResponse)
    def probe_labels(request: Request):
        u = require(request)
        with Session() as db:
            items = db.query(Equipment).filter_by(modality="USPROBE", active=True).order_by(Equipment.name).all()
        return templates.TemplateResponse(request, "labels.html", {"request": request, "user": u, "items": [
            {"code": e.barcode or e.id.upper(), "line1": e.name, "line2": f"{e.location or ''} S/N {e.serial or ''}"}
            for e in items], "title": "Probe labels"})

    @app.get("/probes/{pid}", response_class=HTMLResponse)
    def probe_page(request: Request, pid: str, days: int = 90):
        u = require(request)
        with Session() as db:
            e = db.get(Equipment, pid)
            if not e or e.modality != "USPROBE":
                raise HTTPException(404)
            log = (db.query(HLDLog).filter(HLDLog.probe_id == pid, HLDLog.at >= now_local() - timedelta(days=days))
                   .order_by(HLDLog.at.desc()).all())
        return render(request, "probe.html", user=u, e=e, log=log, methods=HLD_METHODS, days=days,
                      scanner=cfg.scanners.get(pid))

    @app.post("/probes/{pid}/hld")
    async def hld_add(request: Request, pid: str):
        u = require(request, "manual_entry")
        form = await request.form()
        with Session() as db:
            e = db.get(Equipment, pid)
            if not e or e.modality != "USPROBE":
                raise HTTPException(404)
            ok = form.get("indicator") == "pass"
            entry = HLDLog(probe_id=pid, method=str(form.get("method") or HLD_METHODS[0]),
                           cycle_id=str(form.get("cycle_id") or "").strip() or None, indicator_pass=ok,
                           exposure_min=_f(form.get("exposure_min")), temperature_c=_f(form.get("temperature_c")),
                           accession=str(form.get("accession") or "").strip() or None, operator=u.display,
                           notes=str(form.get("notes") or "").strip() or None)
            db.add(entry)
            audit(db, u.username, "hld_logged", f"{e.name}: {entry.method}, indicator {'pass' if ok else 'FAIL'}",
                  scanner_id=pid, reason=None if ok else "Indicator failed: probe must be reprocessed before use")
            db.commit()
        if form.get("next") == "scan":
            return RedirectResponse(f"/probes?msg={e.name}+disinfection+logged" + ("" if ok else
                                    "+-+INDICATOR+FAILED,+reprocess+before+use"), status_code=303)
        return RedirectResponse(f"/probes/{pid}", status_code=303)

    @app.get("/probes/{pid}/hld.csv")
    def hld_csv(request: Request, pid: str):
        require(request)
        with Session() as db:
            log = db.query(HLDLog).filter_by(probe_id=pid).order_by(HLDLog.at).all()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "probe", "method", "cycle_or_lot", "indicator", "exposure_min", "temp_c", "accession",
                    "operator", "notes"])
        for x in log:
            w.writerow([x.at, pid, x.method, x.cycle_id or "", "pass" if x.indicator_pass else "FAIL",
                        x.exposure_min or "", x.temperature_c or "", x.accession or "", x.operator, x.notes or ""])
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={pid}_disinfection_log.csv"})

    # ================================================================ FDA EQUIP (mammography)
    def _mg_units():
        return [s for s in cfg.scanners.values() if s.active and s.modality == "MG"]

    @app.get("/equip", response_class=HTMLResponse)
    def equip(request: Request, quarters: int = 5):
        u = require(request)
        now = now_local()
        periods = records.previous_periods("quarter", quarters, now.date())
        units = _mg_units()
        grid = []
        with Session() as db:
            for s in units:
                cells = []
                for st, en in periods:
                    revs = [r for r in records.active_reviews(db, s.id, "quarter", st)
                            if r.signer_role == "physician" and not r.invalidated_at]
                    comp = records.compliance(db, cfg, s.id, st, en)
                    ca = records.corrective_actions(db, cfg, [s.id], st, en)
                    cells.append({"start": st, "review": revs[-1] if revs else None, "complete": comp["complete"],
                                  "missed": sum(len(x["missed"]) for x in comp["protocols"]),
                                  "fails": ca["n"], "open": ca["open"], "current": st <= now < en})
                grid.append({"s": s, "cells": cells})
            iq = db.query(ImageQualityReport).order_by(ImageQualityReport.at.desc()).limit(100).all()
        return render(request, "equip.html", user=u, grid=grid, periods=periods, iq=iq, deficiencies=DEFICIENCIES,
                      units=units, now=now)

    @app.post("/equip/iq")
    async def iq_add(request: Request):
        u = require(request, "service_log")
        form = await request.form()
        with Session() as db:
            r = ImageQualityReport(equipment_id=str(form.get("equipment_id") or "") or None, reported_by=u.display,
                                   technologist=str(form.get("technologist") or "").strip() or None,
                                   accession=str(form.get("accession") or "").strip() or None,
                                   deficiency=str(form.get("deficiency") or "Other"),
                                   description=str(form.get("description") or "").strip() or None,
                                   corrective_action=str(form.get("corrective_action") or "").strip() or None,
                                   at=_date(form.get("date")) or now_local())
            if r.corrective_action:
                r.closed_at, r.closed_by = now_local(), u.display
            db.add(r)
            audit(db, u.username, "image_quality_report", f"{r.deficiency}: {r.description or ''}"[:300],
                  scanner_id=r.equipment_id)
            db.commit()
        return RedirectResponse("/equip#iq", status_code=303)

    @app.post("/equip/iq/{rid}/close")
    def iq_close(request: Request, rid: int, corrective_action: str = Form(...)):
        u = require(request, "service_log")
        with Session() as db:
            r = db.get(ImageQualityReport, rid)
            if not r:
                raise HTTPException(404)
            r.corrective_action, r.closed_at, r.closed_by = corrective_action.strip(), now_local(), u.display
            audit(db, u.username, "image_quality_closed", f"#{rid}: {corrective_action[:200]}", scanner_id=r.equipment_id)
            db.commit()
        return RedirectResponse("/equip#iq", status_code=303)

    @app.get("/equip/summary", response_class=HTMLResponse)
    def equip_summary(request: Request, months: int = 15):
        """Printable record for the MQSA inspector's EQUIP questions."""
        u = require(request)
        now = now_local()
        since = (now - timedelta(days=31 * months)).replace(day=1, hour=0, minute=0, second=0)
        units = _mg_units()
        with Session() as db:
            reviews = (db.query(PeriodReview).filter(PeriodReview.scanner_id.in_([s.id for s in units]),
                                                     PeriodReview.period_type == "quarter",
                                                     PeriodReview.signer_role == "physician",
                                                     PeriodReview.period_start >= since)
                       .order_by(PeriodReview.scanner_id, PeriodReview.period_start).all())
            ca = records.corrective_actions(db, cfg, [s.id for s in units], since, now + timedelta(seconds=1))
            iq = (db.query(ImageQualityReport).filter(ImageQualityReport.at >= since)
                  .order_by(ImageQualityReport.at).all())
            audit(db, u.username, "equip_summary_viewed", f"{months} months")
            db.commit()
        return templates.TemplateResponse(request, "equip_summary.html", {
            "request": request, "user": u, "units": units, "reviews": reviews, "ca": ca, "iq": iq, "since": since,
            "generated": now, "cfg": cfg})

    # ================================================================ notices, escalation
    @app.get("/notices", response_class=HTMLResponse)
    def notices_page(request: Request):
        u = require(request, "physics")
        now = now_local()
        with Session() as db:
            due = notices.displays_due(db, cfg, now + timedelta(days=1))
            probs = notices.monitor_problems(db, cfg, now)
            sent = db.query(NoticeLog).order_by(NoticeLog.sent_at.desc()).limit(50).all()
            subj, body, _ = notices.monthly_summary(db, cfg, (now.replace(day=1) - timedelta(days=1)).replace(day=1))
            ex = notices.physics_exceptions(db, cfg, now)
        return render(request, "notices.html", user=u, due=due, probs=probs, sent=sent, monthly_subject=subj, ex=ex,
                      monthly_body=body, email_on=bool(((cfg.alerts or {}).get("email") or {}).get("enabled")))

    @app.post("/notices/run")
    def notices_run(request: Request):
        u = require(request, "admin")
        done = notices.run_due(cfg, Session)
        with Session() as db:
            audit(db, u.username, "notices_run", str(done))
            db.commit()
        return RedirectResponse("/notices", status_code=303)

    @app.get("/monthly-summary.csv")
    def monthly_csv(request: Request, month: str = ""):
        require(request)
        d = date.fromisoformat(month + "-01") if month else (now_local().replace(day=1) - timedelta(days=1)).date()
        with Session() as db:
            _, _, data = notices.monthly_summary(db, cfg, datetime.combine(d, datetime.min.time()))
        return Response(data, media_type="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=qc_summary_{d:%Y_%m}.csv"})

    @app.post("/sessions/{session_id}/escalate")
    def escalate_now(request: Request, session_id: int):
        u = require(request, "service_log")
        with Session() as db:
            s = db.get(QCSession, session_id)
            if not s:
                raise HTTPException(404)
            e = db.get(Equipment, s.scanner_id)
            if not e or not e.escalation_email:
                raise HTTPException(400, "No Biomed / vendor e-mail is set on this equipment (Equipment page)")
            s.escalated_at = None
            notices.escalate(db, cfg, s, u.username)
            db.commit()
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    # ================================================================ control chart view
    @app.get("/scanners/{scanner_id}/control", response_class=HTMLResponse)
    def control_view(request: Request, scanner_id: str, protocol: str = ""):
        u = require(request)
        s = cfg.scanners.get(scanner_id)
        if not s:
            raise HTTPException(404)
        pids = [protocol] if protocol in s.protocols else s.protocols
        tables = []
        with Session() as db:
            for pid in pids:
                p = cfg.protocols[pid]
                for key, m in p.metrics.items():
                    if any(i.get("key") == key and i.get("type") == "passfail" for i in p.items):
                        continue
                    lim = spc.limits(db, scanner_id, pid, key, mdef=m)
                    rows = spc.history(db, scanner_id, pid, key)
                    sig = spc.signals([r[2] for r in rows], lim)
                    tables.append({"pid": pid, "pname": p.name, "key": key, "m": m, "lim": lim, "n": len(rows),
                                   "last": rows[-1][2] if rows else None,
                                   "n_signals": sum(1 for x in sig if x)})
        return render(request, "control.html", user=u, scanner=s, tables=tables, protocol=protocol)
