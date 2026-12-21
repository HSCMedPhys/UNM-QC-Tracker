"""Web front end (browser, role-based logins) and JSON API."""
from __future__ import annotations

import csv
import io
import os
import secrets
import shutil
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from starlette.middleware.sessions import SessionMiddleware

from .. import insight, catalog, expiry, guidance, records, spc
from . import dashprefs, validation
from ..records import due_status
from ..config import AppConfig
from ..db import (
    AuditLog, Baseline, Document, Measurement, Notification, PeriodReview, ProtocolCard, QCSession, ServiceEvent,
    SessionComment, UnmatchedSeries, User, audit, now_local,
)
from ..pipeline import Pipeline
from ..security import (
    PERMISSIONS, ROLE_LABELS, ROLES, SIGNER_ROLE, can, hash_password, password_problems, verify_password,
)

HERE = Path(__file__).parent
WHEN = func.coalesce(QCSession.acquired_at, QCSession.received_at)


class Sha256SessionMiddleware(SessionMiddleware):
    """Session cookies signed with HMAC-SHA256 (Starlette's default is SHA-1), so every algorithm the app
    uses is FIPS 140-approved: PBKDF2-HMAC-SHA256 passwords, SHA-256 record hashes, HMAC-SHA256 sessions."""
    def __init__(self, app, secret_key, **kw):
        super().__init__(app, secret_key, **kw)
        import hashlib

        import itsdangerous
        self.signer = itsdangerous.TimestampSigner(str(secret_key), digest_method=hashlib.sha256,
                                                   key_derivation="hmac")


def fips_kernel() -> bool:
    try:
        return Path("/proc/sys/crypto/fips_enabled").read_text().strip() == "1"
    except OSError:
        return False


class Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


def _secret(cfg: AppConfig) -> str:
    if os.environ.get("QC_SECRET_KEY"):
        return os.environ["QC_SECRET_KEY"]
    p = cfg.data_dir / "secret.key"
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text(secrets.token_hex(32))
        p.chmod(0o600)
    return p.read_text().strip()


def bootstrap_users(cfg: AppConfig, Session) -> None:
    """Create users listed in the config file (first start / automation)."""
    with Session() as db:
        for u in cfg.web.get("users") or []:
            if not db.query(User).filter_by(username=u["username"]).first():
                db.add(User(username=u["username"], full_name=u.get("full_name", ""),
                            credentials=u.get("credentials"), email=u.get("email"),
                            role=u.get("role", "viewer"), password_hash=u["password_hash"]))
                audit(db, "system", "user_created", f"{u['username']} ({u.get('role')}) from config")
        db.commit()


def create_app(cfg: AppConfig, Session, pipeline: Pipeline) -> FastAPI:
    # API docs are off by default: the Swagger UI page loads scripts from a public CDN.
    app = FastAPI(title="Imaging QC", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        # Everything is served from this server; nothing is loaded from the internet.
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        if cfg.web.get("secure_cookies"):
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        return resp

    app.add_middleware(Sha256SessionMiddleware, secret_key=_secret(cfg),
                       max_age=int(cfg.web.get("session_hours", 8)) * 3600, same_site="lax",
                       https_only=bool(cfg.web.get("secure_cookies")))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    bootstrap_users(cfg, Session)
    from ..auth_ldap import authenticate as _ldap_auth
    app.state.ldap_authenticate = _ldap_auth  # replaceable in tests

    def fmt(v, digits=3):
        if v is None:
            return "—"
        if abs(v) >= 1e5:
            return f"{v:,.0f}"
        return f"{v:.{digits}g}" if abs(v) < 1000 else f"{v:.1f}"

    templates.env.filters["fmt"] = fmt

    def _mentions(text):
        import re as _re

        from markupsafe import Markup, escape
        return Markup(_re.sub(r"(?<![\w@])(@[A-Za-z0-9_.\-]{2,64})", r'<b class="at">\1</b>', str(escape(text or ""))))

    templates.env.filters["mentions"] = _mentions
    templates.env.filters["dt"] = lambda d: d.strftime("%Y-%m-%d %H:%M") if d else "—"
    templates.env.filters["d"] = lambda d: d.strftime("%Y-%m-%d") if d else "—"
    labels = {"pass": "pass", "warn": "warn", "fail": "fail", "error": "error", **(cfg.web.get("status_labels") or {})}
    templates.env.globals["L"] = lambda st: labels.get(st, st)
    templates.env.globals["APP_NAME"] = str(cfg.web.get("app_name") or "Imaging QC")
    templates.env.globals.update(cfg=cfg, ROLE_LABELS=ROLE_LABELS, period_label=records.period_label,
                                 timedelta=timedelta)

    @app.exception_handler(Redirect)
    async def _redirect(request: Request, exc: Redirect):
        return RedirectResponse(exc.url, status_code=303)

    # -------------------------------------------------------------- auth
    def _header_sso(request: Request) -> None:
        """Windows integrated / SAML login done by an on-prem reverse proxy (e.g. IIS, Apache
        mod_auth_gssapi or mod_auth_mellon) that passes the authenticated user in a header."""
        conf = cfg.web.get("header_auth") or {}
        if not conf.get("enabled") or request.session.get("uid"):
            return
        if not request.client or request.client.host not in (conf.get("trusted_proxies") or ["127.0.0.1"]):
            return
        name = (request.headers.get(conf.get("header", "X-Remote-User")) or "").strip()
        name = name.split("\\")[-1].split("@")[0].lower()
        if not name:
            return
        with Session() as db:
            u = db.query(User).filter_by(username=name).one_or_none()
            if u is None and conf.get("auto_create_role"):
                u = User(username=name, password_hash="!sso", auth="sso", role=conf["auto_create_role"])
                db.add(u)
                audit(db, "system", "user_created", f"{name} ({u.role}) via single sign-on")
            if u and u.active:
                audit(db, u.username, "login", "single sign-on")
                db.commit()
                request.session.update(uid=u.id, seen=datetime.now().timestamp())

    def current_user(request: Request) -> User | None:
        _header_sso(request)
        uid = request.session.get("uid")
        if not uid:
            return None
        last = request.session.get("seen", 0)
        now = datetime.now().timestamp()
        if last and now - last > int(cfg.web.get("idle_minutes", 30)) * 60:
            request.session.clear()
            return None
        request.session["seen"] = now
        with Session() as db:
            u = db.get(User, uid)
            return u if u and u.active else None

    def require(request: Request, perm: str = "view") -> User:
        u = current_user(request)
        if u is None:
            with Session() as db:
                if db.query(User).count() == 0:
                    raise Redirect("/setup")
            raise Redirect(f"/login?next={request.url.path}")
        if u.must_change_password and request.url.path not in ("/account", "/logout"):
            raise Redirect("/account?force=1")
        if not can(u.role, perm):
            raise HTTPException(status_code=403, detail=f"Your role ({ROLE_LABELS[u.role]}) cannot do this")
        return u

    def render(request: Request, name: str, **ctx):
        u = ctx.get("user") or current_user(request)
        ctx.update(user=u, request=request, can=lambda p: bool(u) and can(u.role, p))
        with Session() as db:
            ctx["inbox_count"] = db.query(UnmatchedSeries).filter_by(resolved=False).count()
            ctx["open_faults"] = db.query(ServiceEvent).filter(ServiceEvent.resolved_at.is_(None)).count()
            ctx["notif_count"] = (db.query(Notification).filter(Notification.user_id == u.id,
                                                                Notification.read_at.is_(None)).count() if u else 0)
        try:
            ctx["flash_msg"] = request.session.pop("flash", None)
        except AssertionError:
            ctx["flash_msg"] = None
        ctx.setdefault("page_help", guidance.help_for(request.url.path))
        return templates.TemplateResponse(request, name, ctx)

    @app.get("/setup", response_class=HTMLResponse)
    def setup_form(request: Request):
        with Session() as db:
            if db.query(User).count():
                raise Redirect("/login")
        return render(request, "setup.html", error=None)

    @app.post("/setup")
    def setup(request: Request, username: str = Form(...), full_name: str = Form(""),
              credentials: str = Form(""), password: str = Form(...)):
        with Session() as db:
            if db.query(User).count():
                raise Redirect("/login")
            if problem := password_problems(password):
                return render(request, "setup.html", error=problem)
            u = User(username=username.strip(), full_name=full_name.strip(), credentials=credentials.strip() or None,
                     role="admin", password_hash=hash_password(password))
            db.add(u)
            audit(db, username, "user_created", f"{username} (admin) via first-run setup")
            db.commit()
            request.session.update(uid=u.id, seen=datetime.now().timestamp())
        return RedirectResponse("/", status_code=303)

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/"):
        return render(request, "login.html", next=next, error=None)

    @app.post("/login")
    def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
        now = now_local()
        with Session() as db:
            u = db.query(User).filter_by(username=username.strip()).one_or_none()
            if u and u.locked_until and u.locked_until > now:
                return render(request, "login.html", next=next,
                              error=f"Account locked after repeated failures. Try again after {u.locked_until:%H:%M}.")
            ldap_conf = cfg.web.get("ldap") or {}
            ok = False
            if ldap_conf.get("enabled") and (u is None or u.auth == "ldap"):
                info = app.state.ldap_authenticate(ldap_conf, username.strip(), password)
                if info:
                    if u is None:
                        u = User(username=info["username"], password_hash="!ldap", auth="ldap", role=info["role"])
                        db.add(u)
                        audit(db, "system", "user_created", f"{info['username']} ({info['role']}) from directory")
                    if ldap_conf.get("sync_roles", True) and u.role != info["role"]:
                        audit(db, "system", "user_changed", f"{u.username}: role {u.role}->{info['role']} from directory")
                        u.role = info["role"]
                    u.full_name = info.get("full_name") or u.full_name
                    u.email = info.get("email") or u.email
                    u.site = info.get("site") or u.site
                    db.flush()
                    ok = u.active
            elif u and u.auth == "local":
                ok = u.active and verify_password(password, u.password_hash)
            if not ok:
                if u:
                    u.failed_logins += 1
                    if u.failed_logins >= int(cfg.web.get("max_failed_logins", 5)):
                        u.locked_until = now + timedelta(minutes=int(cfg.web.get("lockout_minutes", 15)))
                        u.failed_logins = 0
                        audit(db, username, "account_locked", "too many failed logins")
                audit(db, username, "login_failed")
                db.commit()
                return render(request, "login.html", next=next, error="Wrong username or password")
            u.failed_logins, u.locked_until = 0, None
            audit(db, u.username, "login")
            db.commit()
            request.session.clear()
            request.session.update(uid=u.id, seen=datetime.now().timestamp())
        return RedirectResponse(next if next.startswith("/") and not next.startswith("//") else "/", status_code=303)

    @app.get("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/account", response_class=HTMLResponse)
    def account(request: Request, force: int = 0):
        u = require(request)
        return render(request, "account.html", user=u, force=force, msg=None, error=None)

    @app.post("/account", response_class=HTMLResponse)
    def account_save(request: Request, current: str = Form(...), new: str = Form(...), again: str = Form(...)):
        u = require(request)
        error = None
        if u.auth != "local":
            error = "This account signs in with the hospital directory; change the password there."
        elif not verify_password(current, u.password_hash):
            error = "Current password is wrong"
        elif new != again:
            error = "New passwords do not match"
        else:
            error = password_problems(new)
        if error:
            return render(request, "account.html", user=u, force=0, msg=None, error=error)
        with Session() as db:
            dbu = db.get(User, u.id)
            dbu.password_hash, dbu.must_change_password = hash_password(new), False
            audit(db, u.username, "password_changed")
            db.commit()
            u = dbu
        return render(request, "account.html", user=u, force=0, msg="Password changed.", error=None)

    # -------------------------------------------------------------- user admin
    @app.get("/users", response_class=HTMLResponse)
    def users_page(request: Request):
        require(request, "admin")
        with Session() as db:
            users = db.query(User).order_by(User.active.desc(), User.username).all()
        return render(request, "users.html", users=users, roles=ROLES, error=None, temp=None)

    @app.post("/users", response_class=HTMLResponse)
    def users_add(request: Request, username: str = Form(...), full_name: str = Form(""),
                  credentials: str = Form(""), email: str = Form(""), role: str = Form(...)):
        admin = require(request, "admin")
        if role not in ROLES:
            raise HTTPException(400, "Unknown role")
        temp = secrets.token_urlsafe(9)
        with Session() as db:
            if db.query(User).filter_by(username=username.strip()).first():
                users = db.query(User).order_by(User.username).all()
                return render(request, "users.html", users=users, roles=ROLES, error="Username already exists", temp=None)
            db.add(User(username=username.strip(), full_name=full_name.strip(), credentials=credentials.strip() or None,
                        email=email.strip() or None, role=role, password_hash=hash_password(temp),
                        must_change_password=True))
            audit(db, admin.username, "user_created", f"{username} ({role})")
            db.commit()
            users = db.query(User).order_by(User.active.desc(), User.username).all()
        return render(request, "users.html", users=users, roles=ROLES, error=None,
                      temp={"username": username, "password": temp})

    @app.post("/users/{user_id}", response_class=HTMLResponse)
    def users_edit(request: Request, user_id: int, role: str = Form(...), active: str = Form("0"),
                   full_name: str = Form(""), credentials: str = Form(""), reset: str = Form("0")):
        admin = require(request, "admin")
        temp = None
        with Session() as db:
            u = db.get(User, user_id)
            if not u or role not in ROLES:
                raise HTTPException(404)
            changes = []
            if u.role != role:
                changes.append(f"role {u.role}->{role}")
                u.role = role
            if u.active != (active == "1"):
                changes.append("activated" if active == "1" else "deactivated")
                u.active = active == "1"
            if (full_name, credentials or None) != (u.full_name, u.credentials):
                u.full_name, u.credentials = full_name.strip(), credentials.strip() or None
                changes.append("name/credentials")
            if reset == "1":
                temp = {"username": u.username, "password": secrets.token_urlsafe(9)}
                u.password_hash, u.must_change_password = hash_password(temp["password"]), True
                u.locked_until, u.failed_logins = None, 0
                changes.append("password reset")
            if u.id == admin.id and (u.role != "admin" or not u.active):
                raise HTTPException(400, "You cannot remove your own admin access")
            audit(db, admin.username, "user_changed", f"{u.username}: {', '.join(changes) or 'no change'}")
            db.commit()
            users = db.query(User).order_by(User.active.desc(), User.username).all()
        return render(request, "users.html", users=users, roles=ROLES, error=None, temp=temp)

    # -------------------------------------------------------------- dashboard
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, site: str | None = None, view: int | None = None, all: int = 0):
        u = require(request)
        now = now_local()
        prefs = dashprefs.load(u)
        if view is not None and 0 <= view < len(prefs["views"]) and view != prefs["active"]:
            prefs["active"] = view           # remember the last view this person looked at
            with Session() as db:
                db.get(User, u.id).prefs = prefs
                db.commit()
        vw = prefs["views"][prefs["active"]]
        panels = dashprefs.visible(vw)
        focus = "" if all else dashprefs.describe(vw, cfg)
        if site is None:
            site = u.site if u.site in catalog.sites(cfg) else ""
        cards = []
        everywhere = [s for s in cfg.scanners.values() if s.active and (all or dashprefs.in_view(vw, s))]
        scope = [s for s in everywhere if not site or s.site == site]
        with Session() as db:
            for s in everywhere:
                rows = []
                for pid in s.protocols:
                    p = cfg.protocols[pid]
                    last = (db.query(QCSession).filter_by(scanner_id=s.id, protocol_id=pid, voided=False)
                            .order_by(WHEN.desc()).first())
                    rows.append({"protocol": p, "last": last, "due": due_status(p, last.when if last else None, now, s.operating_days)})
                worst = "pass"
                for r in rows:
                    st = r["last"].status if r["last"] else "none"
                    if st in ("fail", "error") or r["due"] == "overdue":
                        worst = "fail"
                    elif (st == "warn" or r["due"] == "due") and worst != "fail":
                        worst = "warn"
                cards.append({"scanner": s, "rows": rows, "worst": worst})
            ids = [s.id for s in scope]
            recent_bad = (db.query(QCSession).filter(QCSession.status.in_(["fail", "error", "warn"]))
                          .filter(QCSession.reviewed_at.is_(None), QCSession.voided.is_(False),
                                  QCSession.scanner_id.in_(ids))
                          .order_by(QCSession.received_at.desc()).limit(25).all())
            recent = (db.query(QCSession).filter_by(voided=False).filter(QCSession.scanner_id.in_(ids))
                      .order_by(QCSession.received_at.desc()).limit(15).all())
            # periods waiting for this user's signature (last completed month)
            pending = []
            role = SIGNER_ROLE.get(u.role)
            sign_period = records.signoff_period(cfg, role)
            if role:
                for s in [x for x in scope if records.signer_needed(cfg, x, role)]:
                    s0, e0 = records.last_completed(sign_period, now.date(), records.survey_anchor(s))
                    signed = [r for r in records.active_reviews(db, s.id, sign_period, s0)
                              if r.signer_role == role and not r.invalidated_at]
                    if not signed:
                        pending.append({"scanner": s, "start": s0})
            expiring = []
            if "expiring" in panels:
                expiring = [x for x in expiry.upcoming(db, cfg, int(cfg.alerts.get("expiry_warn_days", 60)), site or None)
                            if can(u.role, "staff_view") or x["kind"] not in ("Credential", "CE", "Experience")]
            latest = []
            if "latest" in panels:
                for s in scope:
                    for pid in s.protocols:
                        p = cfg.protocols[pid]
                        if p.kind != "image":
                            continue
                        last = (db.query(QCSession).filter_by(scanner_id=s.id, protocol_id=pid, voided=False)
                                .order_by(WHEN.desc()).first())
                        if last:
                            vals = [{"label": p.metrics[m.metric_key].label, "units": p.metrics[m.metric_key].units,
                                     "value": m.value, "status": m.status}
                                    for m in last.measurements if m.metric_key in p.metrics and m.value is not None]
                            latest.append({"scanner": s, "protocol": p, "session": last, "values": vals})
        # per-site summary for the multi-site strip
        summary = {}
        for c in cards:
            d = summary.setdefault(c["scanner"].site, {"pass": 0, "warn": 0, "fail": 0, "n": 0})
            d[c["worst"]] += 1
            d["n"] += 1
        cards = [c for c in cards if not site or c["scanner"].site == site]
        todo = [{"scanner": c["scanner"], **r} for c in cards for r in c["rows"]
                if r["due"] in ("due", "overdue")]
        todo.sort(key=lambda r: (r["due"] != "overdue", r["scanner"].site, r["scanner"].name))
        signals, forecasts, today, not_validated = [], [], [], []
        overdue = [r for r in todo if r["due"] == "overdue"]
        with Session() as db:
            if "signals" in panels or "tiles" in panels:
                for c in cards:
                    for g in spc.grouped_signals(db, cfg, c["scanner"].id, now - timedelta(days=7)):
                        signals.append({**g, "scanner": c["scanner"]})
                signals.sort(key=lambda g: g["when"], reverse=True)
            if "forecasts" in panels or "tiles" in panels:
                forecasts = insight.forecasts(db, cfg, [c["scanner"].id for c in cards], now)
            if "tiles" in panels and can(u.role, "physics"):
                not_validated = validation.unvalidated(db, cfg, {c["scanner"].id for c in cards})
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        today = [x for x in recent if x.when and x.when >= start]
        # pinned charts: drop any whose machine or test has since been removed
        pins, comparable = [], ns.dash_comparable(None if all else vw)
        for pn in vw["pinned"]:
            if pn["kind"] == "trend":
                s, p = cfg.scanners.get(pn["scanner"]), cfg.protocols.get(pn["protocol"])
                if s and p and pn["metric"] in p.metrics and (not site or s.site == site):
                    pins.append({**pn, "s": s, "p": p, "m": p.metrics[pn["metric"]]})
            elif pn["metric"] in comparable:
                g = comparable[pn["metric"]]
                sids = [x for x in g["scanners"] if not site or cfg.scanners[x].site == site]
                if len(sids) > 1:
                    pins.append({**pn, "label": g["label"], "scanners": ",".join(sorted(sids))})
        built = []
        if "custom" in panels and vw["tiles"]:
            from . import tiles as tilemod
            with Session() as db:
                for t in vw["tiles"]:
                    spec = tilemod.clean(t, cfg)
                    if spec:
                        try:
                            built.append(tilemod.compute(db, cfg, spec, vw if not all else {**vw, "modalities": [], "scanners": []},
                                                         now, dashprefs.in_view, site))
                        except Exception as exc:     # one bad tile must not break the dashboard
                            built.append({"kind": "error", "title": spec.get("title") or spec["kind"], "sub": str(exc)[:120],
                                          "size": "normal"})
        groups = {}
        for c in cards:
            groups.setdefault(c["scanner"].site, []).append(c)
        return render(request, "dashboard.html", built=built, user=u, cards=cards, groups=groups, recent_bad=recent_bad,
                      recent=recent, now=now, pending=pending, signer_role=role, site=site, summary=summary,
                      sign_period=sign_period,
                      expiring=expiring[:12], n_expiring=len(expiring), todo=todo, signals=signals[:20],
                      forecasts=forecasts, today=today, overdue=overdue, not_validated=not_validated,
                      panels=panels, views=prefs["views"], active=prefs["active"], vw=vw, focus=focus,
                      show_all=bool(all), pins=pins, latest=latest, PANELS=dashprefs.PANELS)

    # -------------------------------------------------------------- scanner
    @app.get("/scanners/{scanner_id}", response_class=HTMLResponse)
    def scanner_page(request: Request, scanner_id: str, days: int = 90):
        u = require(request)
        s = cfg.scanners.get(scanner_id)
        if not s:
            raise HTTPException(404)
        since = now_local() - timedelta(days=days)
        with Session() as db:
            sessions = (db.query(QCSession).filter_by(scanner_id=scanner_id).filter(WHEN >= since)
                        .order_by(WHEN.desc()).all())
            baselines = {(b.protocol_id, b.metric_key): b for b in db.query(Baseline).filter_by(scanner_id=scanner_id)}
            events = (db.query(ServiceEvent).filter_by(scanner_id=scanner_id)
                      .order_by(ServiceEvent.opened_at.desc()).limit(20).all())
            for x in sessions:
                _ = x.measurements
            signals = spc.recent_signals(db, cfg, scanner_id, since)
            docs = (db.query(Document).filter_by(equipment_id=scanner_id, voided=False)
                    .order_by(Document.uploaded_at.desc()).limit(10).all())
        return render(request, "scanner.html", user=u, scanner=s, sessions=sessions, baselines=baselines,
                      events=events, days=days, signals=signals, docs=docs)

    @app.get("/api/trend")
    def trend(request: Request, scanner: str, protocol: str, metric: str, days: int = 90):
        require(request)
        p = cfg.protocols.get(protocol)
        if not p or metric not in p.metrics:
            raise HTTPException(404)
        mdef = p.metrics[metric]
        since = now_local() - timedelta(days=days)
        with Session() as db:
            rows = (db.query(QCSession.id, WHEN, Measurement.value, Measurement.status)
                    .join(Measurement, Measurement.session_id == QCSession.id)
                    .filter(QCSession.scanner_id == scanner, QCSession.protocol_id == protocol,
                            QCSession.voided.is_(False), Measurement.metric_key == metric, WHEN >= since)
                    .order_by(WHEN).all())
            b = db.query(Baseline).filter_by(scanner_id=scanner, protocol_id=protocol, metric_key=metric).one_or_none()
            control = spc.limits(db, scanner, protocol, metric, mdef=cfg.protocols[protocol].metrics.get(metric) if protocol in cfg.protocols else None)
            full = spc.history(db, scanner, protocol, metric)
        sig = dict(zip([r[0] for r in full], spc.signals([r[2] for r in full], control)))
        limits = {}
        ref = mdef.nominal
        if mdef.nominal is not None:
            if mdef.warn is not None:
                limits["warn"] = [mdef.nominal - mdef.warn, mdef.nominal + mdef.warn]
            if mdef.fail is not None:
                limits["fail"] = [mdef.nominal - mdef.fail, mdef.nominal + mdef.fail]
        elif mdef.baseline and b:
            ref = b.value
            rel = mdef.baseline.get("relative")
            for k in ("warn", "fail"):
                t = mdef.baseline.get(k)
                if t is not None:
                    d = abs(b.value) * t if rel else t
                    limits[k] = [b.value - d, b.value + d]
        for k, lo, hi in (("warn", mdef.warn_low, mdef.warn_high), ("fail", mdef.fail_low, mdef.fail_high)):
            if lo is not None or hi is not None:
                cur = limits.get(k, [None, None])
                limits[k] = [lo if lo is not None else cur[0], hi if hi is not None else cur[1]]
        return {
            "label": mdef.label, "units": mdef.units, "reference": ref, "limits": limits,
            "control": ({k: control[k] for k in ("mean", "sd", "ucl", "lcl", "n")} | {
                "from": control["from"].strftime("%Y-%m-%d"), "to": control["to"].strftime("%Y-%m-%d")}
                if control else None),
            "points": [{"session": r[0], "t": r[1].strftime("%Y-%m-%d %H:%M"), "v": r[2], "status": r[3],
                        "signal": [spc.RULES[x] for x in sig.get(r[0], [])]}
                       for r in rows if r[2] is not None],
        }

    # -------------------------------------------------------------- session
    def _load_session(db, session_id: int) -> QCSession:
        sess = db.get(QCSession, session_id)
        if not sess:
            raise HTTPException(404)
        _ = sess.measurements
        return sess

    def _editable(sess: QCSession):
        if sess.locked:
            raise HTTPException(409, "This record is locked after sign-off. A physicist must unlock it "
                                     "(with a reason) before it can be changed.")
        if sess.voided:
            raise HTTPException(409, "This record has been voided.")

    @app.get("/sessions/{session_id}", response_class=HTMLResponse)
    def session_page(request: Request, session_id: int):
        u = require(request)
        with Session() as db:
            sess = _load_session(db, session_id)
            prev = (db.query(QCSession).filter_by(scanner_id=sess.scanner_id, protocol_id=sess.protocol_id, voided=False)
                    .filter(QCSession.id != sess.id).filter(WHEN < sess.when).order_by(WHEN.desc()).first())
            prev_vals = {m.metric_key: m.value for m in prev.measurements} if prev else {}
            nxt = (db.query(QCSession).filter_by(scanner_id=sess.scanner_id, protocol_id=sess.protocol_id, voided=False)
                   .filter(QCSession.id != sess.id).filter(WHEN > sess.when).order_by(WHEN).first())
            comments = db.query(SessionComment).filter_by(session_id=session_id).order_by(SessionComment.at).all()
            has_card = db.get(ProtocolCard, sess.protocol_id) is not None
            trail = (db.query(AuditLog).filter_by(session_id=session_id).order_by(AuditLog.at).all())
            docs = db.query(Document).filter_by(session_id=session_id, voided=False).all()
            events = db.query(ServiceEvent).filter_by(session_id=session_id).all()
        protocol = cfg.protocols.get(sess.protocol_id)
        itypes = {i["key"]: i for i in (protocol.items if protocol else [])}
        vstatus = None
        if protocol and protocol.kind == "image" and sess.scanner_id in cfg.scanners:
            with Session() as db:
                vstatus = validation.status(db, cfg, sess.scanner_id, sess.protocol_id)
        return render(request, "session.html", user=u, s=sess, scanner=cfg.scanners.get(sess.scanner_id),
                      protocol=protocol, prev=prev, prev_vals=prev_vals, trail=trail, docs=docs, itypes=itypes,
                      events=events, vstatus=vstatus, min_sessions=validation.MIN_SESSIONS,
                      nxt=nxt, comments=comments, has_card=has_card,
                      first_fail=(sess.status in ("fail", "error") and not sess.voided
                                  and (prev is None or prev.status not in ("fail", "error"))),
                      steps=(guidance.first_fail_steps(cfg, protocol, cfg.scanners.get(sess.scanner_id))
                             if sess.status in ("fail", "error") and not sess.voided else []),
                      reasons={k: guidance.reasons(cfg, k) for k in ("repeat", "void", "fault")})

    @app.post("/sessions/{session_id}/manual")
    async def manual_entry(request: Request, session_id: int):
        u = require(request, "manual_entry")
        form = await request.form()
        with Session() as db:
            sess = _load_session(db, session_id)
            _editable(sess)
            protocol = cfg.protocols[sess.protocol_id]
            changed = []
            for m in sess.measurements:
                mdef = protocol.metrics.get(m.metric_key)
                if not mdef or not mdef.manual or m.metric_key not in form:
                    continue
                raw = str(form[m.metric_key]).strip()
                try:
                    new = float(raw) if raw else None
                except ValueError:
                    raise HTTPException(400, f"'{raw}' is not a number")
                if new != m.value:
                    changed.append(f"{mdef.label}: {m.value if m.value is not None else '—'} -> {raw or '—'}")
                    m.value, m.entered_by = new, u.username
            pipeline.rescore(db, sess)
            if changed:
                audit(db, u.username, "manual_entry", "; ".join(changed), scanner_id=sess.scanner_id,
                      session_id=session_id)
            db.commit()
        pipeline._maybe_alert(session_id)
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    @app.post("/sessions/{session_id}/review")
    def review(request: Request, session_id: int, comment: str = Form("")):
        u = require(request, "review_session")
        with Session() as db:
            sess = _load_session(db, session_id)
            if sess.voided:
                raise HTTPException(409, "Voided record")
            sess.reviewed_by, sess.reviewed_at, sess.review_comment = u.display, now_local(), comment or None
            sess.locked = True
            audit(db, u.username, "session_signed", f"signed off as {ROLE_LABELS[u.role]}",
                  scanner_id=sess.scanner_id, session_id=session_id, reason=comment or None)
            db.commit()
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    @app.post("/sessions/{session_id}/unlock")
    def unlock(request: Request, session_id: int, reason: str = Form(...)):
        u = require(request, "physics")
        if not reason.strip():
            raise HTTPException(400, "A reason is required")
        with Session() as db:
            sess = _load_session(db, session_id)
            sess.locked = False
            audit(db, u.username, "session_unlocked", None, scanner_id=sess.scanner_id,
                  session_id=session_id, reason=reason.strip())
            records.invalidate_reviews_for(db, sess, u.username, reason.strip())
            db.commit()
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    @app.post("/sessions/{session_id}/reanalyse")
    def reanalyse(request: Request, session_id: int):
        u = require(request, "physics")
        with Session() as db:
            _editable(_load_session(db, session_id))
        pipeline.reanalyse(session_id, u.username)
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    @app.post("/sessions/{session_id}/baseline")
    def set_baseline(request: Request, session_id: int, note: str = Form("")):
        """Use this session's values as the baseline for every baseline-type metric."""
        u = require(request, "physics")
        with Session() as db:
            sess = _load_session(db, session_id)
            if sess.voided:
                raise HTTPException(409, "Voided record")
            protocol = cfg.protocols[sess.protocol_id]
            set_keys = []
            for m in sess.measurements:
                mdef = protocol.metrics.get(m.metric_key)
                if not mdef or not mdef.any_baseline or m.value is None:
                    continue
                b = db.query(Baseline).filter_by(scanner_id=sess.scanner_id, protocol_id=sess.protocol_id,
                                                 metric_key=m.metric_key).one_or_none()
                old = b.value if b else None
                if b is None:
                    b = Baseline(scanner_id=sess.scanner_id, protocol_id=sess.protocol_id, metric_key=m.metric_key)
                    db.add(b)
                b.value, b.set_at, b.set_by = m.value, now_local(), u.username
                b.note = note or f"from session {session_id}"
                set_keys.append(f"{m.metric_key}: {old} -> {m.value:.4g}")
                if not sess.locked:
                    m.reference = None
            db.flush()
            if not sess.locked:
                pipeline.rescore(db, sess)
            audit(db, u.username, "set_baseline", "; ".join(set_keys), scanner_id=sess.scanner_id,
                  session_id=session_id, reason=note or None)
            db.commit()
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    @app.post("/sessions/{session_id}/void")
    def void_session(request: Request, session_id: int, reason: str = Form(...)):
        """Records are never deleted. Voiding keeps the record but removes it from trends and compliance."""
        u = require(request, "physics")
        if not reason.strip():
            raise HTTPException(400, "A reason is required")
        with Session() as db:
            sess = _load_session(db, session_id)
            sess.voided, sess.void_reason, sess.voided_by, sess.voided_at = True, reason.strip(), u.username, now_local()
            audit(db, u.username, "session_voided", None, scanner_id=sess.scanner_id, session_id=session_id,
                  reason=reason.strip())
            records.invalidate_reviews_for(db, sess, u.username, f"voided: {reason.strip()}")
            db.commit()
        return RedirectResponse(f"/sessions/{session_id}", status_code=303)

    @app.get("/overlays/{name}")
    def overlay_file(request: Request, name: str):
        require(request)
        p = (cfg.overlay_dir / name).resolve()
        if p.parent != cfg.overlay_dir.resolve() or not p.exists():
            raise HTTPException(404)
        return FileResponse(p)

    # -------------------------------------------------------------- periodic review
    def _period(ptype: str, d: str | None, scanner_id: str | None = None):
        if ptype not in records.PERIODS:
            raise HTTPException(400, "period must be week, month, quarter, year or survey")
        anchor = records.survey_anchor(cfg.scanners.get(scanner_id)) if scanner_id else None
        try:
            if not d:
                return records.last_completed(ptype, now_local().date(), anchor)
            day = date.fromisoformat(d)
        except ValueError:
            raise HTTPException(400, "bad date")
        return records.period_bounds(ptype, day, anchor)

    def _my_period(u) -> str:
        return records.signoff_period(cfg, SIGNER_ROLE.get(u.role) or ("physicist" if u.role == "admin" else None))

    @app.get("/reviews", response_class=HTMLResponse)
    def reviews_index(request: Request, period: str = "", n: int = 6):
        u = require(request)
        period = period or _my_period(u)
        if period in ("year", "survey") and n == 6:
            n = 3
        periods = records.previous_periods(period, min(n, 24)) if period in records.PERIODS else []
        grid = []
        with Session() as db:
            for s in cfg.scanners.values():
                row = []
                mine = (records.previous_periods(period, min(n, 24), anchor=records.survey_anchor(s))
                        if period == "survey" else periods)
                for st, en in mine:
                    revs = records.active_reviews(db, s.id, period, st)
                    signed = {r.signer_role for r in revs if not r.invalidated_at}
                    stale = any(r.invalidated_at for r in revs) and not signed
                    row.append({"start": st, "signed": signed, "stale": stale})
                grid.append({"scanner": s, "cells": row,
                             "roles": [r for r in ("tech", "physician", "physicist") if records.signer_needed(cfg, s, r)]})
        bulk_start = records.last_completed(period, now_local().date())[0] if period in records.PERIODS else None
        return render(request, "reviews.html", user=u, grid=grid, periods=periods, period=period, bulk_start=bulk_start)

    @app.get("/reviews/{scanner_id}", response_class=HTMLResponse)
    def review_period(request: Request, scanner_id: str, period: str = "", d: str | None = None):
        u = require(request)
        period = period or _my_period(u)
        if scanner_id not in cfg.scanners:
            raise HTTPException(404)
        start, end = _period(period, d, scanner_id)
        with Session() as db:
            comp = records.compliance(db, cfg, scanner_id, start, end)
            for s in comp["sessions"]:
                _ = s.measurements
            revs = records.active_reviews(db, scanner_id, period, start)
            current_hash = records.content_hash(comp)
        return render(request, "review_period.html", user=u, scanner=cfg.scanners[scanner_id], comp=comp,
                      period=period, start=start, end=end, reviews=revs, current_hash=current_hash,
                      signer_role=SIGNER_ROLE.get(u.role) or ("physicist" if u.role == "admin" else None),
                      needed=[r for r in ("tech", "physician", "physicist") if records.signer_needed(cfg, cfg.scanners[scanner_id], r)],
                      prev_d=(start - timedelta(days=1)).date().isoformat(), next_d=end.date().isoformat())

    @app.post("/reviews/{scanner_id}/sign")
    def review_sign(request: Request, scanner_id: str, period: str = Form(...), d: str = Form(...),
                    signer_role: str = Form(...), comment: str = Form(""), attest: str = Form("")):
        u = require(request, "sign_period")
        allowed = {SIGNER_ROLE[u.role]} if u.role in SIGNER_ROLE else ({"tech", "physician", "physicist"}
                                                                         if u.role == "admin" else set())
        if signer_role not in allowed:
            raise HTTPException(403, "You cannot sign for that role")
        if attest != "1":
            raise HTTPException(400, "Please confirm that you have reviewed the records")
        start, end = _period(period, d, scanner_id)
        if start > now_local():
            raise HTTPException(400, "Cannot sign a period that has not started")
        with Session() as db:
            records.sign_period(db, cfg, u, scanner_id, period, start, end, signer_role, comment.strip())
            db.commit()
        return RedirectResponse(f"/reviews/{scanner_id}?period={period}&d={start.date().isoformat()}", status_code=303)

    @app.get("/reports/{scanner_id}", response_class=HTMLResponse)
    def report(request: Request, scanner_id: str, period: str = "", d: str | None = None):
        u = require(request)
        period = period or _my_period(u)
        if scanner_id not in cfg.scanners:
            raise HTTPException(404)
        start, end = _period(period, d, scanner_id)
        with Session() as db:
            comp = records.compliance(db, cfg, scanner_id, start, end)
            for s in comp["sessions"]:
                _ = s.measurements
            revs = records.active_reviews(db, scanner_id, period, start)
            ids = {x.id for x in comp["sessions"]}
            label = records.period_label(period, start)
            trail = [a for a in db.query(AuditLog).filter(AuditLog.scanner_id == scanner_id, AuditLog.at >= start)
                     .order_by(AuditLog.at).all()
                     if (a.session_id in ids) or (a.action == "sign_period" and f"{period} {label} (" in (a.detail or ""))]
            baselines = db.query(Baseline).filter_by(scanner_id=scanner_id).all()
            audit(db, u.username, "report_viewed", f"{period} {records.period_label(period, start)}",
                  scanner_id=scanner_id)
            db.commit()
        return templates.TemplateResponse(request, "report.html", {
            "request": request, "user": u, "scanner": cfg.scanners[scanner_id], "comp": comp, "period": period,
            "start": start, "end": end, "reviews": revs, "trail": trail, "baselines": baselines,
            "generated": now_local(), "current_hash": records.content_hash(comp)})

    # -------------------------------------------------------------- audit trail
    @app.get("/audit", response_class=HTMLResponse)
    def audit_page(request: Request, scanner: str = "", user: str = "", days: int = 30, fmt_: str = ""):
        u = require(request, "physics")
        since = now_local() - timedelta(days=days)
        with Session() as db:
            q = db.query(AuditLog).filter(AuditLog.at >= since)
            if scanner:
                q = q.filter(AuditLog.scanner_id == scanner)
            if user:
                q = q.filter(AuditLog.user == user)
            rows = q.order_by(AuditLog.at.desc()).limit(5000).all()
        if fmt_ == "csv" or request.query_params.get("format") == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["time", "user", "action", "scanner", "session", "detail", "reason"])
            for r in rows:
                w.writerow([r.at.isoformat(sep=" "), r.user, r.action, r.scanner_id or "", r.session_id or "",
                            r.detail or "", r.reason or ""])
            return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                                     headers={"Content-Disposition": "attachment; filename=audit_trail.csv"})
        return render(request, "audit.html", user=u, rows=rows, scanner=scanner, who=user, days=days)

    # -------------------------------------------------------------- inbox
    @app.get("/inbox", response_class=HTMLResponse)
    def inbox(request: Request):
        u = require(request)
        with Session() as db:
            items = db.query(UnmatchedSeries).filter_by(resolved=False).order_by(UnmatchedSeries.received_at.desc()).all()
        return render(request, "inbox.html", user=u, items=items)

    @app.post("/inbox/{item_id}/assign")
    def inbox_assign(request: Request, item_id: int, target: str = Form(...)):
        u = require(request, "physics")
        scanner_id, protocol_id = target.split("|", 1)
        if scanner_id not in cfg.scanners or protocol_id not in cfg.protocols:
            raise HTTPException(400, "Unknown scanner/protocol")
        with Session() as db:
            item = db.get(UnmatchedSeries, item_id)
            if not item:
                raise HTTPException(404)
            folder = Path(item.files_dir)
            audit(db, u.username, "inbox_assign", f"{item.series_uid} -> {target}", scanner_id=scanner_id)
            db.commit()
        ids = pipeline.process_folder(folder, source="dicom", move=True, force=(scanner_id, protocol_id))
        shutil.rmtree(folder, ignore_errors=True)
        return RedirectResponse(f"/sessions/{ids[0]}" if ids else "/inbox", status_code=303)

    @app.post("/inbox/{item_id}/dismiss")
    def inbox_dismiss(request: Request, item_id: int):
        u = require(request, "physics")
        with Session() as db:
            item = db.get(UnmatchedSeries, item_id)
            if item:
                item.resolved = True
                audit(db, u.username, "inbox_dismiss", item.series_uid)
                db.commit()
        return RedirectResponse("/inbox", status_code=303)

    # -------------------------------------------------------------- upload
    @app.get("/upload", response_class=HTMLResponse)
    def upload_form(request: Request):
        u = require(request, "upload")
        return render(request, "upload.html", user=u, result=None)

    @app.post("/upload", response_class=HTMLResponse)
    async def upload(request: Request, files: list[UploadFile] = File(...)):
        u = require(request, "upload")
        tmp = Path(tempfile.mkdtemp(dir=cfg.incoming_dir, prefix="upload_"))
        try:
            for i, f in enumerate(files):
                (tmp / f"{i:05d}.dcm").write_bytes(await f.read())
            ids = pipeline.process_folder(tmp, source="upload", move=True)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        with Session() as db:
            for i in ids:
                s = db.get(QCSession, i)
                audit(db, u.username, "upload", f"{len(files)} file(s)", scanner_id=s.scanner_id, session_id=i)
            db.commit()
            sessions = [db.get(QCSession, i) for i in ids]
        return render(request, "upload.html", user=u, result={"n_files": len(files), "sessions": sessions})

    # -------------------------------------------------------------- service log
    @app.get("/service", response_class=HTMLResponse)
    def service_log(request: Request):
        u = require(request)
        with Session() as db:
            events = db.query(ServiceEvent).order_by(ServiceEvent.resolved_at.isnot(None),
                                                     ServiceEvent.opened_at.desc()).limit(200).all()
        return render(request, "service.html", user=u, events=events)

    @app.post("/service")
    def service_new(request: Request, scanner_id: str = Form(...), kind: str = Form("fault"),
                    description: str = Form(...), session_id: str = Form("")):
        u = require(request, "service_log")
        with Session() as db:
            ev = ServiceEvent(scanner_id=scanner_id, kind=kind, description=description,
                              opened_by=u.display, session_id=int(session_id) if session_id else None)
            db.add(ev)
            audit(db, u.username, "service_new", f"{kind}: {description[:200]}", scanner_id=scanner_id,
                  session_id=int(session_id) if session_id else None)
            db.commit()
        back = request.headers.get("referer") or "/service"
        return RedirectResponse(back, status_code=303)

    @app.post("/service/{event_id}/resolve")
    def service_resolve(request: Request, event_id: int, resolution: str = Form("")):
        u = require(request, "service_log")
        with Session() as db:
            ev = db.get(ServiceEvent, event_id)
            if ev:
                ev.resolved_at, ev.resolved_by, ev.resolution = now_local(), u.display, resolution or None
                audit(db, u.username, "service_resolve", f"event {event_id}: {resolution[:200]}",
                      scanner_id=ev.scanner_id, session_id=ev.session_id)
                db.commit()
        return RedirectResponse("/service", status_code=303)

    # -------------------------------------------------------------- export / api
    @app.get("/export.csv")
    def export_csv(request: Request, scanner: str | None = None, protocol: str | None = None, days: int = 365):
        u = require(request)
        since = now_local() - timedelta(days=days)
        with Session() as db:
            q = (db.query(QCSession, Measurement).join(Measurement, Measurement.session_id == QCSession.id)
                 .filter(WHEN >= since))
            if scanner:
                q = q.filter(QCSession.scanner_id == scanner)
            if protocol:
                q = q.filter(QCSession.protocol_id == protocol)
            rows = q.order_by(WHEN, Measurement.id).all()
            audit(db, u.username, "export_csv", f"scanner={scanner} protocol={protocol} days={days}")
            db.commit()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["session_id", "acquired", "scanner", "protocol", "session_status", "voided", "metric", "label",
                    "value", "units", "metric_status", "reference", "tolerance", "manual", "entered_by",
                    "reviewed_by", "reviewed_at", "locked"])
        for s, m in rows:
            mdef = cfg.protocols[s.protocol_id].metrics.get(m.metric_key) if s.protocol_id in cfg.protocols else None
            w.writerow([s.id, s.when.isoformat(sep=" "), s.scanner_id, s.protocol_id, s.status, int(s.voided),
                        m.metric_key, mdef.label if mdef else "", "" if m.value is None else m.value,
                        mdef.units if mdef else "", m.status, "" if m.reference is None else m.reference,
                        m.tolerance_text or "", int(m.manual), m.entered_by or "", s.reviewed_by or "",
                        s.reviewed_at.isoformat(sep=" ") if s.reviewed_at else "", int(s.locked)])
        buf.seek(0)
        return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=qc_export.csv"})

    @app.get("/api/sessions")
    def api_sessions(request: Request, scanner: str | None = None, status: str | None = None, limit: int = 100):
        require(request)
        with Session() as db:
            q = db.query(QCSession)
            if scanner:
                q = q.filter_by(scanner_id=scanner)
            if status:
                q = q.filter_by(status=status)
            out = []
            for s in q.order_by(QCSession.received_at.desc()).limit(min(limit, 1000)):
                out.append({
                    "id": s.id, "scanner": s.scanner_id, "protocol": s.protocol_id, "status": s.status,
                    "acquired_at": s.when.isoformat(), "error": s.error, "reviewed_by": s.reviewed_by,
                    "locked": s.locked, "voided": s.voided,
                    "measurements": {m.metric_key: {"value": m.value, "status": m.status} for m in s.measurements},
                })
        return JSONResponse(out)

    from types import SimpleNamespace
    from . import program
    from . import extras
    ns = SimpleNamespace(cfg=cfg, Session=Session, pipeline=pipeline, render=render, require=require,
                         templates=templates, can=can)
    program.register(app, ns)
    extras.register(app, ns)
    validation.register(app, ns)
    from . import support_pages
    support_pages.register(app, ns)
    dashprefs.register(app, ns)
    from . import workflow
    workflow.register(app, ns)
    from . import phantoms
    phantoms.register(app, ns)

    @app.get("/api/health")
    def health():
        return {"status": "ok", "scanners": len(cfg.scanners), "time": now_local().isoformat(),
                "fips_kernel": fips_kernel(), "crypto": "PBKDF2-HMAC-SHA256, HMAC-SHA256, SHA-256"}

    return app
