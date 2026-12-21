"""Day-to-day workflow pages (v1.10).

Comments with @mentions, notifications and personal alert rules, results search with saved searches and
bulk sign-off of passing results, bulk period sign-off, the wall display, the annual survey helper, in-app
help and the technologist quick-start, and protocol cards (phantom set-up text and photo).
"""
from __future__ import annotations

import hashlib
import re
import statistics
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from fastapi import File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import func

from .. import guidance, personal, records
from ..db import (
    AuditLog, Baseline, Notification, PeriodReview, ProtocolCard, QCSession, ServiceEvent, SessionComment, User,
    audit, now_local,
)
from ..security import ROLE_LABELS, SIGNER_ROLE

WHEN = func.coalesce(QCSession.acquired_at, QCSession.received_at)
MAX_SEARCHES = 20
MAX_BULK = 500
PHOTO_MAX = 5 * 1024 * 1024
SEARCH_KEYS = ("scanner", "modality", "protocol", "status", "reviewed", "since", "until", "text")


def _safe_url(u: str | None) -> str:
    u = (u or "").strip()
    return u if u.startswith("/") and not u.startswith("//") and "\\" not in u else "/"


def _prefs(user) -> dict:
    return dict(user.prefs) if isinstance(getattr(user, "prefs", None), dict) else {}


def _photo_kind(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    return None


def register(app, h) -> None:
    cfg, Session, render, require = h.cfg, h.Session, h.render, h.require

    def save_prefs(u, **changes) -> None:
        with Session() as db:
            row = db.get(User, u.id)
            p = dict(row.prefs) if isinstance(row.prefs, dict) else {}
            p.update(changes)
            row.prefs = p
            db.commit()
        u.prefs = p

    def flash(request: Request, text: str) -> None:
        request.session["flash"] = text[:600]

    # ================================================================ comments
    @app.post("/sessions/{session_id}/comment")
    def add_comment(request: Request, session_id: int, text: str = Form(...), kind: str = Form("note")):
        u = require(request)
        if u.role == "viewer":
            raise HTTPException(403, "Viewers cannot comment")
        text = text.strip()
        if not text:
            raise HTTPException(400, "Comment is empty")
        kind = kind if kind in ("note", "repeat") else "note"
        with Session() as db:
            sess = db.get(QCSession, session_id)
            if not sess:
                raise HTTPException(404)
            c = SessionComment(session_id=session_id, author=u.username, author_display=u.display,
                               text=text[:4000], kind=kind)
            db.add(c)
            db.flush()
            audit(db, u.username, "repeat_requested" if kind == "repeat" else "comment", text[:500],
                  scanner_id=sess.scanner_id, session_id=session_id)
            personal.on_comment(db, sess, c.id, u, text, cfg)
            db.commit()
            cid = c.id
        return RedirectResponse(f"/sessions/{session_id}#c{cid}", status_code=303)

    # ================================================================ notifications
    @app.get("/notifications", response_class=HTMLResponse)
    def notifications(request: Request, show: str = "all"):
        u = require(request)
        with Session() as db:
            q = db.query(Notification).filter_by(user_id=u.id)
            if show == "unread":
                q = q.filter(Notification.read_at.is_(None))
            items = q.order_by(Notification.created_at.desc()).limit(300).all()
        return render(request, "notifications.html", user=u, items=items, show=show, KINDS=personal.KINDS)

    @app.get("/notifications/{nid}/open")
    def notification_open(request: Request, nid: int):
        u = require(request)
        with Session() as db:
            n = db.get(Notification, nid)
            if not n or n.user_id != u.id:
                raise HTTPException(404)
            n.read_at = n.read_at or now_local()
            db.commit()
            url = _safe_url(n.url)
        return RedirectResponse(url, status_code=303)

    @app.post("/notifications/read")
    def notifications_read(request: Request):
        u = require(request)
        with Session() as db:
            db.query(Notification).filter(Notification.user_id == u.id, Notification.read_at.is_(None)) \
                .update({Notification.read_at: now_local()})
            db.commit()
        return RedirectResponse("/notifications", status_code=303)

    @app.get("/account/alerts", response_class=HTMLResponse)
    def alert_settings(request: Request, saved: int = 0):
        u = require(request)
        mods = sorted({s.modality for s in cfg.scanners.values()})
        return render(request, "alert_settings.html", user=u, r=personal.rules(u), KINDS=personal.KINDS,
                      CHOICES=personal.CHOICES, mods=mods, saved=saved, has_email=bool(u.email),
                      mail_on=bool(((cfg.alerts or {}).get("email") or {}).get("enabled")))

    @app.post("/account/alerts")
    async def alert_settings_save(request: Request):
        u = require(request)
        form = await request.form()
        out = {k: (str(form.get(k)) if str(form.get(k)) in personal.CHOICES else "off") for k in personal.KINDS}
        valid = {s.modality for s in cfg.scanners.values()}
        out["modalities"] = [m for m in form.getlist("modalities") if m in valid]
        for k, dflt in (("quiet_from", 20), ("quiet_to", 7), ("digest_hour", 7)):
            try:
                out[k] = int(form.get(k, dflt)) % 24
            except (TypeError, ValueError):
                out[k] = dflt
        out["quiet"] = form.get("quiet") == "1"
        save_prefs(u, alerts=out)
        with Session() as db:
            audit(db, u.username, "alert_settings", ", ".join(f"{k}={out[k]}" for k in personal.KINDS))
            db.commit()
        return RedirectResponse("/account/alerts?saved=1", status_code=303)

    # ================================================================ results search
    def _search(db, f: dict, limit: int = 300):
        q = db.query(QCSession)
        if f.get("scanner") in cfg.scanners:
            q = q.filter(QCSession.scanner_id == f["scanner"])
        elif f.get("modality"):
            ids = [s.id for s in cfg.scanners.values() if s.modality == f["modality"]]
            q = q.filter(QCSession.scanner_id.in_(ids or ["-"]))
        if f.get("protocol"):
            q = q.filter(QCSession.protocol_id == f["protocol"])
        st = f.get("status")
        if st in ("pass", "warn", "fail", "error"):
            q = q.filter(QCSession.status == st, QCSession.voided.is_(False))
        elif st == "problems":
            q = q.filter(QCSession.status.in_(("warn", "fail", "error")), QCSession.voided.is_(False))
        elif st == "voided":
            q = q.filter(QCSession.voided.is_(True))
        else:
            q = q.filter(QCSession.voided.is_(False))
        if f.get("reviewed") == "no":
            q = q.filter(QCSession.reviewed_at.is_(None))
        elif f.get("reviewed") == "yes":
            q = q.filter(QCSession.reviewed_at.isnot(None))
        for key, op in (("since", "ge"), ("until", "lt")):
            if f.get(key):
                try:
                    d = datetime.fromisoformat(f[key])
                except ValueError:
                    raise HTTPException(400, f"Bad date: {f[key]}")
                if key == "until":
                    d += timedelta(days=1)
                q = q.filter(WHEN >= d if op == "ge" else WHEN < d)
        if f.get("text"):
            t = f"%{f['text'][:100]}%"
            hit = db.query(SessionComment.session_id).filter(SessionComment.text.ilike(t))
            q = q.filter((QCSession.error.ilike(t)) | (QCSession.review_comment.ilike(t)) |
                         (QCSession.void_reason.ilike(t)) | (QCSession.id.in_(hit)))
        return q.order_by(WHEN.desc()).limit(limit).all()

    def _filters(params) -> dict:
        return {k: str(params.get(k) or "").strip()[:100] for k in SEARCH_KEYS if params.get(k)}

    @app.get("/results", response_class=HTMLResponse)
    def results(request: Request):
        u = require(request)
        f = _filters(request.query_params)
        with Session() as db:
            rows = _search(db, f)
            ncom = dict(db.query(SessionComment.session_id, func.count()).filter(
                SessionComment.session_id.in_([r.id for r in rows] or [0])).group_by(SessionComment.session_id).all())
        passing = [r for r in rows if r.status == "pass" and not r.reviewed_at and not r.voided]
        saved = [s for s in _prefs(u).get("searches") or [] if isinstance(s, dict)]
        return render(request, "results.html", user=u, rows=rows, f=f, qs=urlencode(f), saved=saved,
                      passing=passing, ncom=ncom, protocols=sorted(cfg.protocols.values(), key=lambda p: p.name),
                      mods=sorted({s.modality for s in cfg.scanners.values()}), max_bulk=MAX_BULK)

    @app.post("/results/save")
    async def results_save(request: Request):
        u = require(request)
        form = await request.form()
        name = str(form.get("name") or "").strip()[:60]
        if not name:
            raise HTTPException(400, "Give the search a name")
        f = _filters(form)
        searches = [s for s in _prefs(u).get("searches") or [] if isinstance(s, dict) and s.get("name") != name]
        if len(searches) >= MAX_SEARCHES:
            raise HTTPException(400, f"At most {MAX_SEARCHES} saved searches")
        searches.append({"name": name, "q": urlencode(f)})
        save_prefs(u, searches=searches)
        return RedirectResponse("/results?" + urlencode(f), status_code=303)

    @app.post("/results/saved/{i}/delete")
    def results_delete(request: Request, i: int):
        u = require(request)
        searches = [s for s in _prefs(u).get("searches") or [] if isinstance(s, dict)]
        if 0 <= i < len(searches):
            searches.pop(i)
            save_prefs(u, searches=searches)
        return RedirectResponse("/results", status_code=303)

    @app.post("/results/signoff")
    async def results_signoff(request: Request):
        """Sign off every passing, unreviewed result that the current filter shows. Warnings and failures are
        never included: they need individual review."""
        u = require(request, "review_session")
        form = await request.form()
        if form.get("attest") != "1":
            raise HTTPException(400, "Please confirm that you have looked at these results")
        f = _filters(form)
        ids = {int(x) for x in form.getlist("ids") if str(x).isdigit()}
        n = 0
        with Session() as db:
            for s in _search(db, f, limit=MAX_BULK * 2):
                if s.id not in ids or s.status != "pass" or s.reviewed_at or s.voided:
                    continue
                s.reviewed_by, s.reviewed_at, s.locked = u.display, now_local(), True
                s.review_comment = s.review_comment or "Bulk sign-off of passing results"
                audit(db, u.username, "session_signed", f"bulk sign-off of passing result as {ROLE_LABELS[u.role]}",
                      scanner_id=s.scanner_id, session_id=s.id)
                n += 1
                if n >= MAX_BULK:
                    break
            db.commit()
        flash(request, f"Signed off {n} passing result(s). Warnings and failures still need individual review.")
        return RedirectResponse("/results?" + urlencode(f), status_code=303)

    # ================================================================ bulk period sign-off
    @app.post("/reviews/bulk-sign")
    def reviews_bulk(request: Request, period: str = Form(...), d: str = Form(...), attest: str = Form(""),
                     comment: str = Form("")):
        u = require(request, "sign_period")
        role = SIGNER_ROLE.get(u.role) or ("physicist" if u.role == "admin" else None)
        if not role:
            raise HTTPException(403)
        if attest != "1":
            raise HTTPException(400, "Please confirm that you have reviewed the records")
        if period not in records.PERIODS:
            raise HTTPException(400)
        try:
            start, end = records.period_bounds(period, date.fromisoformat(d))
        except ValueError:
            raise HTTPException(400, "bad date")
        if end > now_local() and period != "survey":
            raise HTTPException(400, "Only completed periods can be bulk-signed")
        signed, skipped = [], []
        with Session() as db:
            for s in cfg.scanners.values():
                if not s.active or not records.signer_needed(cfg, s, role):
                    continue
                if period == "survey":      # each machine's own last completed survey year
                    start, end = records.last_completed("survey", now_local().date(), records.survey_anchor(s))
                if [r for r in records.active_reviews(db, s.id, period, start)
                        if r.signer_role == role and not r.invalidated_at]:
                    continue
                comp = records.compliance(db, cfg, s.id, start, end)
                why = []
                if not comp["complete"]:
                    why.append("missed tests")
                if not comp["all_failures_reviewed"]:
                    why.append("unreviewed failures")
                if any(not e.resolved_at for e in comp["events"]):
                    why.append("open faults")
                if why:
                    skipped.append(f"{s.name} ({', '.join(why)})")
                    continue
                records.sign_period(db, cfg, u, s.id, period, start, end, role,
                                    (comment.strip() or "Signed with bulk sign-off (no exceptions)"))
                signed.append(s.name)
            db.commit()
        label = "each machine's last completed survey year" if period == "survey" else records.period_label(period, start)
        msg = f"Signed {len(signed)} machine(s) with no exceptions for {label}."
        if skipped:
            msg += " Review individually: " + "; ".join(skipped) + "."
        flash(request, msg)
        return RedirectResponse(f"/reviews?period={period}", status_code=303)

    # ================================================================ wall display
    @app.get("/wall", response_class=HTMLResponse)
    def wall(request: Request, site: str = ""):
        u = require(request)
        now = now_local()
        cards = []
        with Session() as db:
            open_faults = {}
            for e in db.query(ServiceEvent).filter(ServiceEvent.resolved_at.is_(None)).all():
                open_faults[e.scanner_id] = open_faults.get(e.scanner_id, 0) + 1
            for s in cfg.scanners.values():
                if not s.active or (site and s.site != site):
                    continue
                tests = []
                for pid in s.protocols:
                    p = cfg.protocols[pid]
                    last = records.last_session(db, s.id, pid)
                    due = records.due_status(p, last.when if last else None, now, s.operating_days)
                    tests.append({"name": p.name, "status": last.status if last else None, "due": due,
                                  "when": last.when if last else None, "freq": p.frequency})
                worst = "fail" if any(t["status"] in ("fail", "error") for t in tests) else (
                    "warn" if any(t["status"] == "warn" or t["due"] == "overdue" for t in tests) else "pass")
                cards.append({"s": s, "tests": tests, "worst": worst, "faults": open_faults.get(s.id, 0)})
        order = {"fail": 0, "warn": 1, "pass": 2}
        cards.sort(key=lambda c: (order[c["worst"]], c["s"].site, c["s"].name))
        sites = sorted({s.site for s in cfg.scanners.values()})
        return h.templates.TemplateResponse(request, "wall.html", {
            "request": request, "cards": cards, "now": now, "site": site, "sites": sites, "cfg": cfg})

    # ================================================================ annual survey helper
    @app.get("/reports/{scanner_id}/annual", response_class=HTMLResponse)
    def annual(request: Request, scanner_id: str, year: int | None = None):
        u = require(request)
        if scanner_id not in cfg.scanners:
            raise HTTPException(404)
        s = cfg.scanners[scanner_id]
        anchor = records.survey_anchor(s)
        if year is None:
            year = records.last_completed("survey", now_local().date(), anchor)[0].year if anchor else (
                now_local().year - 1 if now_local().month <= 2 else now_local().year)
        # The survey year runs from the anniversary of the machine's survey date (calendar year if none is set)
        start, end = records.period_bounds("survey", date(year, 12, 31) if not anchor else
                                           records._anniv(year, anchor), anchor)
        with Session() as db:
            first = db.query(func.min(WHEN)).filter(QCSession.scanner_id == scanner_id).scalar()
            # Count expected tests only from the first record in this system (not before go-live)
            since = datetime.combine(first.date(), datetime.min.time()) if first and start < first < end else start
            comp = records.compliance(db, cfg, scanner_id, since, end)
            live = [x for x in comp["sessions"] if not x.voided]
            for x in live:
                _ = x.measurements
            baselines = {(b.protocol_id, b.metric_key): b.value
                         for b in db.query(Baseline).filter_by(scanner_id=scanner_id).all()}
            reviews = (db.query(PeriodReview).filter(PeriodReview.scanner_id == scanner_id,
                                                     PeriodReview.period_start >= start,
                                                     PeriodReview.period_start < end)
                       .order_by(PeriodReview.period_start, PeriodReview.signed_at).all())
            comments = {}
            for c in db.query(SessionComment).filter(SessionComment.session_id.in_([x.id for x in live] or [0])):
                comments.setdefault(c.session_id, []).append(c)
        protos = []
        for pc in comp["protocols"]:
            p = cfg.protocols[pc["id"]]
            pf = {i.get("key") for i in (p.items or []) if isinstance(i, dict) and i.get("type") == "passfail"}
            mine = sorted([x for x in live if x.protocol_id == p.id], key=lambda x: x.when)
            metrics = []
            for key, md in p.metrics.items():
                if key in pf:
                    continue
                vals = [(x.when, m.value, m.status) for x in mine for m in x.measurements
                        if m.metric_key == key and m.value is not None]
                if not vals:
                    continue
                v = [a[1] for a in vals]
                slope = None
                if len(v) >= 4:
                    t = [(a[0] - vals[0][0]).total_seconds() / (365.25 * 86400) for a in vals]
                    mt, mv = statistics.fmean(t), statistics.fmean(v)
                    den = sum((ti - mt) ** 2 for ti in t)
                    slope = sum((ti - mt) * (vi - mv) for ti, vi in zip(t, v)) / den if den else None
                metrics.append({"label": md.label, "units": md.units, "n": len(v), "mean": statistics.fmean(v),
                                "sd": statistics.stdev(v) if len(v) > 1 else None, "min": min(v), "max": max(v),
                                "latest": v[-1], "baseline": baselines.get((p.id, key)), "slope": slope,
                                "tol": md.describe() if md.scored else "",
                                "out": sum(1 for a in vals if a[2] in ("warn", "fail"))})
            fails = [x for x in mine if x.status in ("fail", "error", "warn")]
            protos.append({"pc": pc, "p": p, "metrics": metrics, "fails": fails,
                           "rate": (100.0 * pc["performed"] / pc["expected"]) if pc["expected"] else None})
        return render(request, "annual.html", user=u, scanner=s, year=year, comp=comp, protos=protos,
                      reviews=reviews, comments=comments, now=now_local(), since=since, start=start, end=end,
                      anchor=anchor)

    # ================================================================ help
    @app.get("/help", response_class=HTMLResponse)
    def help_index(request: Request):
        u = require(request)
        return render(request, "help.html", user=u, HELP=guidance.HELP)

    @app.get("/help/quickstart", response_class=HTMLResponse)
    def quickstart(request: Request):
        u = require(request)
        return render(request, "quickstart.html", user=u, reasons=guidance.reasons(cfg, "repeat"))

    # ================================================================ protocol cards
    cards_dir = cfg.data_dir / "cards"

    def _card(db, pid):
        p = cfg.protocols.get(pid)
        if not p:
            raise HTTPException(404)
        row = db.get(ProtocolCard, pid)
        dsetup, dscan = guidance.default_card(p)
        return p, row, {"setup": (row.setup if row and row.setup else dsetup),
                        "scan": (row.scan if row and row.scan else dscan),
                        "photo": bool(row and row.photo), "custom": bool(row and (row.setup or row.scan)),
                        "by": row.updated_by if row else None, "at": row.updated_at if row else None}

    @app.get("/protocols/{pid}/card", response_class=HTMLResponse)
    def card_page(request: Request, pid: str, scanner: str = ""):
        u = require(request)
        with Session() as db:
            p, row, card = _card(db, pid)
        machines = [s for s in cfg.scanners.values() if pid in s.protocols]
        return render(request, "protocol_card.html", user=u, p=p, card=card, machines=machines,
                      back=scanner if scanner in cfg.scanners else "")

    @app.post("/protocols/{pid}/card")
    async def card_save(request: Request, pid: str, setup: str = Form(""), scan: str = Form(""),
                        remove_photo: str = Form(""), photo: UploadFile | None = File(None)):
        u = require(request, "physics")
        if pid not in cfg.protocols:
            raise HTTPException(404)
        data = await photo.read(PHOTO_MAX + 1) if photo is not None and photo.filename else b""
        kind = None
        if data:
            if len(data) > PHOTO_MAX:
                raise HTTPException(413, "Photo is larger than 5 MB")
            kind = _photo_kind(data)
            if not kind:
                raise HTTPException(400, "Photo must be a JPEG or PNG image")
        with Session() as db:
            row = db.get(ProtocolCard, pid) or ProtocolCard(protocol_id=pid)
            db.add(row)
            row.setup, row.scan = setup.strip()[:5000] or None, scan.strip()[:5000] or None
            if remove_photo == "1" and row.photo:
                (cards_dir / row.photo).unlink(missing_ok=True)
                row.photo = None
            if data:
                cards_dir.mkdir(parents=True, exist_ok=True)
                name = hashlib.sha256(pid.encode()).hexdigest()[:24] + "." + kind
                if row.photo and row.photo != name:
                    (cards_dir / row.photo).unlink(missing_ok=True)
                (cards_dir / name).write_bytes(data)
                row.photo = name
            row.updated_by, row.updated_at = u.display, now_local()
            audit(db, u.username, "protocol_card", f"{cfg.protocols[pid].name}: card updated"
                  + (" (photo)" if data else ""))
            db.commit()
        return RedirectResponse(f"/protocols/{pid}/card", status_code=303)

    @app.get("/protocols/{pid}/card/photo")
    def card_photo(request: Request, pid: str):
        require(request)
        with Session() as db:
            row = db.get(ProtocolCard, pid)
            name = row.photo if row else None
        if not name or not re.fullmatch(r"[0-9a-f]{24}\.(jpg|png)", name) or not (cards_dir / name).exists():
            raise HTTPException(404)
        return FileResponse(cards_dir / name, media_type="image/png" if name.endswith("png") else "image/jpeg")
