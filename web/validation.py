"""Physicist tools for commissioning an analysis on a scanner before clinical use.

* Validation: compare automated values with the physicist's own manual measurements on real phantom
  images, confirm the ROI overlay placement, then sign the analysis off for that scanner.
* Analysis settings from the browser (ACR CT water-insert position), with re-analysis.
* Limits suggested from acceptance data (mean +/- k SD of the first results), applied as audited overrides.
"""
from __future__ import annotations

import statistics
from datetime import timedelta

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import catalog, spc
from ..db import Baseline, ParamOverride, QCSession, ToleranceOverride, ValidationRecord, audit, now_local

MIN_SESSIONS = 3   # recommended number of independent sessions compared before sign-off


def agreement_limit(mdef, value: float | None) -> float:
    """How close the automated value should be to a manual one: 10 % of the tolerance half-width."""
    return 2 * spc.sd_floor(mdef, value or 0.0)


def status(db, cfg, scanner_id: str, protocol_id: str) -> dict:
    recs = (db.query(ValidationRecord).filter_by(scanner_id=scanner_id, protocol_id=protocol_id, voided=False)
            .order_by(ValidationRecord.at).all())
    p = cfg.protocols[protocol_id]
    values = [r for r in recs if r.kind == "value"]
    worst, disagree = 0.0, 0
    for r in values:
        mdef = p.metrics.get(r.metric_key)
        if mdef is None or r.auto_value is None or r.manual_value is None:
            continue
        lim = agreement_limit(mdef, r.manual_value)
        ratio = abs(r.auto_value - r.manual_value) / lim if lim else 0.0
        worst = max(worst, ratio)
        disagree += ratio > 1
    signoffs = [r for r in recs if r.kind == "signoff"]
    sessions = {r.session_id for r in values}
    overlays = {r.session_id for r in recs if r.kind == "overlay"}
    return {"sessions": len(sessions), "n_values": len(values), "overlays": len(overlays), "worst": worst,
            "disagree": disagree, "signoff": signoffs[-1] if signoffs else None, "records": recs,
            "ready": len(sessions) >= MIN_SESSIONS and len(overlays) >= 1}


def unvalidated(db, cfg, scanner_ids=None) -> list[tuple]:
    out = []
    for s in cfg.scanners.values():
        if not s.active or (scanner_ids is not None and s.id not in scanner_ids):
            continue
        for pid in s.protocols:
            p = cfg.protocols.get(pid)
            if p and p.kind == "image" and not status(db, cfg, s.id, pid)["signoff"]:
                out.append((s, p))
    return out


def suggest(db, cfg, scanner_id: str, protocol_id: str, n: int = 20, k_warn: float = 3, k_fail: float = 5) -> list[dict]:
    """Limits from the first n results (the acceptance / commissioning data), shaped like the current limits."""
    p = cfg.protocols[protocol_id]
    out = []
    for key, m in p.metrics.items():
        if m.manual:
            continue
        rows = spc.history(db, scanner_id, protocol_id, key)[:n]
        vals = [r[2] for r in rows]
        if len(vals) < 5:
            out.append({"key": key, "m": m, "n": len(vals)})
            continue
        mean = statistics.fmean(vals)
        sd = max(statistics.stdev(vals), spc.sd_floor(m, mean))
        sug = {}
        if m.baseline:
            shape = "baseline"
        elif m.nominal is not None or (m.fail_low is not None and m.fail_high is not None):
            shape = "nominal"
            sug = {"nominal": mean, "warn": k_warn * sd, "fail": k_fail * sd}
        elif m.fail_high is not None or m.warn_high is not None:
            shape = "high"
            sug = {"warn_high": mean + k_warn * sd, "fail_high": mean + k_fail * sd}
        elif m.fail_low is not None or m.warn_low is not None:
            shape = "low"
            sug = {"warn_low": mean - k_warn * sd, "fail_low": mean - k_fail * sd}
        else:
            shape = "nominal"
            sug = {"nominal": mean, "warn": k_warn * sd, "fail": k_fail * sd}
        out.append({"key": key, "m": m, "n": len(vals), "mean": mean, "sd": sd, "shape": shape, "sug": sug,
                    "from": rows[0][1], "to": rows[-1][1]})
    return out


def register(app, h) -> None:
    cfg, Session, render, require, pipeline = h.cfg, h.Session, h.render, h.require, h.pipeline

    def _image_protocol(scanner_id, protocol_id):
        s, p = cfg.scanners.get(scanner_id), cfg.protocols.get(protocol_id)
        if not s or not p or protocol_id not in s.protocols or p.kind != "image":
            raise HTTPException(404)
        return s, p

    @app.get("/validation", response_class=HTMLResponse)
    def validation_page(request: Request):
        u = require(request)
        rows = []
        with Session() as db:
            for s in cfg.scanners.values():
                if not s.active:
                    continue
                for pid in s.protocols:
                    p = cfg.protocols.get(pid)
                    if p and p.kind == "image":
                        rows.append({"s": s, "p": p, **status(db, cfg, s.id, pid)})
        return render(request, "validation.html", user=u, rows=rows, detail=None, min_sessions=MIN_SESSIONS)

    @app.get("/validation/{scanner_id}/{protocol_id}", response_class=HTMLResponse)
    def validation_detail(request: Request, scanner_id: str, protocol_id: str):
        u = require(request)
        s, p = _image_protocol(scanner_id, protocol_id)
        with Session() as db:
            st = status(db, cfg, scanner_id, protocol_id)
            recent = (db.query(QCSession).filter_by(scanner_id=scanner_id, protocol_id=protocol_id, voided=False)
                      .order_by(QCSession.received_at.desc()).limit(10).all())
        lim = {r.id: agreement_limit(p.metrics[r.metric_key], r.manual_value)
               for r in st["records"] if r.kind == "value" and r.metric_key in p.metrics}
        return render(request, "validation.html", user=u, rows=None, detail={"s": s, "p": p, **st}, lim=lim,
                      recent=recent, min_sessions=MIN_SESSIONS)

    @app.post("/sessions/{session_id}/validate")
    async def validate_session(request: Request, session_id: int):
        u = require(request, "physics")
        form = await request.form()
        with Session() as db:
            sess = db.get(QCSession, session_id)
            if sess is None or sess.voided:
                raise HTTPException(404)
            p = cfg.protocols.get(sess.protocol_id)
            if not p or p.kind != "image":
                raise HTTPException(400, "Only automated (image) analyses are validated")
            n = 0
            note = str(form.get("note") or "").strip()[:2000] or None
            for m in sess.measurements:
                mdef = p.metrics.get(m.metric_key)
                raw = str(form.get(f"v_{m.metric_key}") or "").strip()
                if not mdef or mdef.manual or not raw:
                    continue
                try:
                    manual = float(raw)
                except ValueError:
                    raise HTTPException(400, f"'{raw}' is not a number")
                db.add(ValidationRecord(scanner_id=sess.scanner_id, protocol_id=sess.protocol_id, session_id=sess.id,
                                        kind="value", metric_key=m.metric_key, auto_value=m.value,
                                        manual_value=manual, note=note, by=u.display))
                n += 1
            if form.get("overlay_ok"):
                db.add(ValidationRecord(scanner_id=sess.scanner_id, protocol_id=sess.protocol_id, session_id=sess.id,
                                        kind="overlay", note=note, by=u.display))
            audit(db, u.username, "validation_entered", f"{n} manual values, overlay "
                  f"{'checked' if form.get('overlay_ok') else 'not checked'}", scanner_id=sess.scanner_id,
                  session_id=sess.id)
            db.commit()
            sid, pid = sess.scanner_id, sess.protocol_id
        return RedirectResponse(f"/validation/{sid}/{pid}", status_code=303)

    @app.post("/validation/{scanner_id}/{protocol_id}/sign")
    async def validation_sign(request: Request, scanner_id: str, protocol_id: str):
        u = require(request, "physics")
        _image_protocol(scanner_id, protocol_id)
        form = await request.form()
        statement = str(form.get("statement") or "").strip()
        if len(statement) < 10:
            raise HTTPException(400, "Write a short validation statement (what was compared and the result)")
        with Session() as db:
            st = status(db, cfg, scanner_id, protocol_id)
            if st["n_values"] == 0 or st["overlays"] == 0:
                raise HTTPException(400, "Compare at least one session with manual measurements and check its overlay first")
            db.add(ValidationRecord(scanner_id=scanner_id, protocol_id=protocol_id, kind="signoff", note=statement,
                                    by=u.display))
            audit(db, u.username, "validation_signed", f"{protocol_id}: {statement[:200]}", scanner_id=scanner_id)
            db.commit()
        return RedirectResponse(f"/validation/{scanner_id}/{protocol_id}", status_code=303)

    @app.post("/validation/records/{rid}/void")
    async def validation_void(request: Request, rid: int):
        u = require(request, "physics")
        form = await request.form()
        reason = str(form.get("reason") or "").strip()
        if not reason:
            raise HTTPException(400, "Give a reason")
        with Session() as db:
            r = db.get(ValidationRecord, rid)
            if r is None:
                raise HTTPException(404)
            r.voided = True
            audit(db, u.username, "validation_voided", f"record {rid} ({r.kind}): {reason}", scanner_id=r.scanner_id)
            db.commit()
            sid, pid = r.scanner_id, r.protocol_id
        return RedirectResponse(f"/validation/{sid}/{pid}", status_code=303)

    # --------------------------------------------------------- analysis settings set in the browser
    @app.post("/sessions/{session_id}/water-insert")
    async def set_water_insert(request: Request, session_id: int):
        u = require(request, "physics")
        form = await request.form()
        try:
            down, right = float(form.get("down_mm")), float(form.get("right_mm"))
        except (TypeError, ValueError):
            raise HTTPException(400, "Enter the insert centre in mm (down, right) from the phantom centre")
        if abs(down) > 100 or abs(right) > 100:
            raise HTTPException(400, "The insert must lie inside the 200 mm phantom")
        with Session() as db:
            sess = db.get(QCSession, session_id)
            if sess is None:
                raise HTTPException(404)
            pid = sess.protocol_id
            po = db.query(ParamOverride).filter_by(protocol_id=pid, key="acr_water_insert_mm").one_or_none()
            old = po.value if po else None
            if po is None:
                po = ParamOverride(protocol_id=pid, key="acr_water_insert_mm")
                db.add(po)
            po.value, po.set_by, po.set_at = [down, right], u.username, now_local()
            audit(db, u.username, "param_changed", f"{pid} acr_water_insert_mm: {old} -> {[down, right]}",
                  scanner_id=sess.scanner_id, session_id=sess.id)
            db.commit()
            locked = sess.locked
        catalog.reload(cfg, Session)
        if not locked:
            pipeline.reanalyse(session_id, u.username)
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    # --------------------------------------------------------- limits from acceptance data
    @app.get("/limits-suggest/{scanner_id}/{protocol_id}", response_class=HTMLResponse)
    def limits_suggest(request: Request, scanner_id: str, protocol_id: str, n: int = 20):
        u = require(request, "physics")
        s, p = _image_protocol(scanner_id, protocol_id)
        users = [x for x in cfg.scanners.values() if protocol_id in x.protocols]
        with Session() as db:
            rows = suggest(db, cfg, scanner_id, protocol_id, n=max(5, min(n, 200)))
        return render(request, "limits_suggest.html", user=u, s=s, p=p, rows=rows, n=n, shared=len(users) > 1)

    @app.post("/limits-suggest/{scanner_id}/{protocol_id}")
    async def limits_apply(request: Request, scanner_id: str, protocol_id: str):
        u = require(request, "physics")
        s, p = _image_protocol(scanner_id, protocol_id)
        form = await request.form()
        reason = str(form.get("reason") or "").strip()
        if not reason:
            raise HTTPException(400, "Give the reason / source of these limits")
        with Session() as db:
            rows = {r["key"]: r for r in suggest(db, cfg, scanner_id, protocol_id, n=int(form.get("n") or 20))}
            changed = []
            for key in form.getlist("apply"):
                r = rows.get(key)
                if not r or "shape" not in r:
                    continue
                if r["shape"] == "baseline":
                    b = db.query(Baseline).filter_by(scanner_id=scanner_id, protocol_id=protocol_id,
                                                     metric_key=key).one_or_none()
                    if b is None:
                        b = Baseline(scanner_id=scanner_id, protocol_id=protocol_id, metric_key=key)
                        db.add(b)
                    b.value, b.set_at, b.set_by = r["mean"], now_local(), u.username
                    b.note = f"acceptance mean of {r['n']} results: {reason}"
                    changed.append(f"{key} baseline {r['mean']:.4g}")
                    continue
                tol = {k: round(v, 6) for k, v in r["sug"].items()}
                o = db.query(ToleranceOverride).filter_by(protocol_id=protocol_id, metric_key=key).one_or_none()
                if o is None:
                    o = ToleranceOverride(protocol_id=protocol_id, metric_key=key, tolerance=tol)
                    db.add(o)
                o.tolerance, o.set_by, o.set_at = tol, u.username, now_local()
                o.note = f"from {r['n']} results on {scanner_id}: {reason}"
                changed.append(f"{key} {tol}")
            if changed:
                audit(db, u.username, "limits_from_data", f"{protocol_id}: " + "; ".join(changed) + f" ({reason})",
                      scanner_id=scanner_id)
            db.commit()
        catalog.reload(cfg, Session)
        return RedirectResponse(f"/limits-suggest/{scanner_id}/{protocol_id}?applied={len(changed)}", status_code=303)
