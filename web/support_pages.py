"""Admin > Support: self-test, diagnostic bundle, updates, patient-data guard and network plan."""
from __future__ import annotations

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, Response

from .. import __version__, privacy, support, updates
from ..db import AuditLog, audit


def register(app, h) -> None:
    cfg, Session, render, require = h.cfg, h.Session, h.render, h.require

    def _page(request, u, **extra):
        keys = []
        for name, pem in updates.trusted_keys(cfg):
            try:
                keys.append({"name": name, "fp": updates.fingerprint(pem)})
            except Exception as exc:
                keys.append({"name": name, "fp": f"unreadable: {exc}"})
        with Session() as db:
            guard = (db.query(AuditLog).filter_by(action="patient_data_guard")
                     .order_by(AuditLog.at.desc()).limit(10).all())
        return render(request, "support.html", user=u, version=__version__, keys=keys,
                      history=updates.history(cfg)[:10], guard=guard, privacy=privacy.settings(cfg),
                      plan=support.network_plan(cfg), **extra)

    @app.get("/support", response_class=HTMLResponse)
    def support_page(request: Request):
        u = require(request, "physics")
        return _page(request, u, tests=None)

    @app.post("/support/selftest", response_class=HTMLResponse)
    def run_selftest(request: Request):
        u = require(request, "physics")
        tests = support.self_test(cfg, Session)
        with Session() as db:
            bad = [t["name"] for t in tests if t["status"] in ("warn", "fail")]
            audit(db, u.username, "self_test", f"{len(tests)} checks; attention: {', '.join(bad) or 'none'}")
            db.commit()
        return _page(request, u, tests=tests)

    @app.get("/support/bundle-preview", response_class=HTMLResponse)
    def bundle_preview(request: Request, days: int = 7, mask: int = 1):
        u = require(request, "admin")
        days = max(1, min(days, 90))
        c = support.bundle_contents(cfg, Session, days)
        return render(request, "support_preview.html", user=u, c=c, days=days, mask=mask,
                      config_text=__import__("yaml").safe_dump(
                          support.redact_config(__import__("yaml").safe_load(open(cfg.path).read()) or {}, bool(mask)),
                          sort_keys=False)[:6000])

    @app.post("/support/bundle")
    def bundle(request: Request, days: int = Form(7), mask: str = Form("")):
        u = require(request, "admin")
        days = max(1, min(days, 90))
        name, data = support.build_bundle(cfg, Session, days=days, mask_hosts=bool(mask), by=u.role)
        with Session() as db:
            audit(db, u.username, "diagnostic_bundle", f"{name}: {days} day(s), hosts masked: {bool(mask)}, {len(data)} bytes")
            db.commit()
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
