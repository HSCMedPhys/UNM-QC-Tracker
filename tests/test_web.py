import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DatabaseError

from qcapp import synthetic as syn
from qcapp.db import AuditLog, PeriodReview, QCSession, User
from qcapp.web.app import create_app, due_status

from .helpers import PW, client, login, make_user


def test_first_run_setup_then_login_required(env):
    cfg, Session, pipe = env
    c = TestClient(create_app(cfg, Session, pipe))
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    assert "at least 10" in c.post("/setup", data={"username": "boss", "password": "short"}).text
    r = c.post("/setup", data={"username": "boss", "full_name": "B Oss", "password": "Long-enough-1"},
               follow_redirects=False)
    assert r.status_code == 303
    assert c.get("/").status_code == 200
    with Session() as db:
        assert db.query(User).one().role == "admin"
    c.get("/logout")
    assert c.get("/", follow_redirects=False).headers["location"].startswith("/login")
    assert c.get("/setup", follow_redirects=False).status_code == 303   # setup closed once a user exists


def test_pages_render(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.ct_water(datetime.now()), tmp_path / "ct")
    syn.write(syn.mammo_acr(datetime.now()), tmp_path / "mg")
    [ct] = pipe.process_folder(tmp_path / "ct")
    pipe.process_folder(tmp_path / "mg")
    c = client(env)
    for url in ["/", "/scanners/ct1", "/scanners/mg1", f"/sessions/{ct}", "/inbox", "/upload", "/service",
                "/reviews", "/reviews?period=week", "/reviews/ct1?period=month", "/reports/ct1?period=month",
                "/audit", "/users", "/account", "/api/health", "/api/sessions"]:
        r = c.get(url)
        assert r.status_code == 200, url
    t = c.get("/api/trend", params={"scanner": "ct1", "protocol": "ct_daily_water", "metric": "water_hu"}).json()
    assert len(t["points"]) == 1 and t["limits"]["fail"] == [-7, 7]
    csv = c.get("/export.csv").text
    assert "water_hu" in csv and "ct1" in csv
    assert c.get(f"/overlays/session_{ct}_0.png").status_code == 200
    assert c.get("/overlays/../qc.sqlite3").status_code == 404
    assert c.get("/api/docs").status_code == 404      # swagger needs a CDN: disabled


def test_security_headers_and_no_external_resources(env):
    c = client(env)
    r = c.get("/")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    web = Path(__file__).resolve().parents[1] / "qcapp" / "web"
    for f in list((web / "templates").glob("*.html")) + [web / "static" / "trends.js", web / "static" / "print.js"]:
        text = f.read_text()
        assert not re.search(r"(src|href)=[\"']https?://", text), f
        assert "<script>" not in text, f"inline script in {f.name} would break the CSP"


def test_manual_entry_rescoring_and_signoff_locks(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.mammo_acr(datetime.now()), tmp_path / "mg")
    [sid] = pipe.process_folder(tmp_path / "mg")
    c = client(env, "pat", "physicist", full_name="Pat Physicist", credentials="MS, DABR")
    c.post(f"/sessions/{sid}/manual", data={"fibers": "1", "specks": "4", "masses": "3"})
    with Session() as db:
        assert db.get(QCSession, sid).status == "fail"
    c.post(f"/sessions/{sid}/manual", data={"fibers": "4", "specks": "4", "masses": "3"})
    c.post(f"/sessions/{sid}/review", data={"comment": "Repeated, OK"})
    with Session() as db:
        s = db.get(QCSession, sid)
        assert s.status in ("pass", "warn") and s.locked
        assert s.reviewed_by == "Pat Physicist, MS, DABR"
        trail = [a.action for a in db.query(AuditLog).filter_by(session_id=sid)]
        assert trail.count("manual_entry") == 2 and "session_signed" in trail
    assert c.post(f"/sessions/{sid}/manual", data={"fibers": "0"}).status_code == 409
    c.post(f"/sessions/{sid}/unlock", data={"reason": "typo in fibers"})
    assert c.post(f"/sessions/{sid}/manual", data={"fibers": "3"}, follow_redirects=False).status_code == 303
    with Session() as db:
        assert db.query(AuditLog).filter_by(session_id=sid, action="session_unlocked").one().reason == "typo in fibers"


def test_role_permissions(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.ct_water(datetime.now()), tmp_path / "ct")
    [sid] = pipe.process_folder(tmp_path / "ct")
    c = client(env, "tina", "tech")
    assert c.post(f"/sessions/{sid}/review", data={"comment": "x"}).status_code == 403
    assert c.post(f"/sessions/{sid}/void", data={"reason": "x"}).status_code == 403
    assert c.get("/users").status_code == 403
    assert c.get("/audit").status_code == 403
    make_user(Session, "vic", "viewer")
    login(c, "vic")
    assert c.get("/upload").status_code == 403
    assert c.get("/").status_code == 200
    make_user(Session, "doc", "physician")
    login(c, "doc")
    assert c.post(f"/sessions/{sid}/review", data={"comment": "seen"}, follow_redirects=False).status_code == 303
    assert c.post(f"/sessions/{sid}/reanalyse").status_code == 403


def test_account_lockout(env):
    cfg, Session, pipe = env
    make_user(Session, "sam", "tech")
    c = TestClient(create_app(cfg, Session, pipe))
    for _ in range(5):
        c.post("/login", data={"username": "sam", "password": "nope"})
    r = c.post("/login", data={"username": "sam", "password": PW})
    assert "locked" in r.text
    with Session() as db:
        assert db.query(AuditLog).filter_by(action="account_locked").count() == 1


def test_admin_creates_user_with_temporary_password(env):
    c = client(env)
    r = c.post("/users", data={"username": "newtech", "full_name": "New Tech", "credentials": "RT(R)",
                               "role": "tech"})
    temp = re.search(r"<code[^>]*>([^<]+)</code>", r.text).group(1)
    c.get("/logout")
    c.post("/login", data={"username": "newtech", "password": temp})
    assert c.get("/", follow_redirects=False).headers["location"].startswith("/account")
    c.post("/account", data={"current": temp, "new": "Brand-new-pass-9", "again": "Brand-new-pass-9"})
    assert c.get("/").status_code == 200


def test_period_signoff_locks_and_invalidation(env, tmp_path):
    cfg, Session, pipe = env
    last_month = (datetime.now().replace(day=1) - timedelta(days=1)).replace(hour=7)
    ids = []
    for k in range(3):
        syn.write(syn.ct_water(last_month - timedelta(days=k), seed=k), tmp_path / f"c{k}")
        ids += pipe.process_folder(tmp_path / f"c{k}")
    c = client(env, "pat", "physicist", full_name="Pat Physicist", credentials="DABR")
    d = last_month.date().isoformat()
    page = c.get(f"/reviews/ct1?period=month&d={d}").text
    assert "Missed" in page and "Not signed yet" in page
    assert c.post("/reviews/ct1/sign", data={"period": "month", "d": d, "signer_role": "physicist"}).status_code == 400
    assert c.post("/reviews/ct1/sign", data={"period": "month", "d": d, "signer_role": "tech",
                                             "attest": "1"}).status_code == 403
    r = c.post("/reviews/ct1/sign", data={"period": "month", "d": d, "signer_role": "physicist",
                                          "comment": "Reviewed", "attest": "1"}, follow_redirects=False)
    assert r.status_code == 303
    with Session() as db:
        rev = db.query(PeriodReview).one()
        assert rev.signer_display == "Pat Physicist, DABR" and len(rev.content_hash) == 64
        assert rev.summary["protocols"][0]["performed"] == 3
        assert all(db.get(QCSession, i).locked for i in ids)
    report = c.get(f"/reports/ct1?period=month&d={d}").text
    assert "Pat Physicist, DABR" in report and "Valid" in report
    c.post(f"/sessions/{ids[0]}/void", data={"reason": "wrong phantom position"})
    with Session() as db:
        rev = db.query(PeriodReview).one()
        assert rev.invalidated_at is not None and "wrong phantom position" in rev.invalidated_reason
        assert db.get(QCSession, ids[0]).voided
    assert "Superseded" in c.get(f"/reports/ct1?period=month&d={d}").text


def test_records_cannot_be_deleted_or_audit_edited(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.ct_water(datetime.now()), tmp_path / "ct")
    [sid] = pipe.process_folder(tmp_path / "ct")
    with Session() as db:
        db.add(AuditLog(user="x", action="test"))
        db.commit()
    with Session() as db, pytest.raises(DatabaseError):
        db.delete(db.get(QCSession, sid))
        db.commit()
    with Session() as db, pytest.raises(DatabaseError):
        db.query(AuditLog).update({"detail": "tampered"})
        db.commit()


def test_locked_session_not_overwritten_by_resend(env, tmp_path):
    cfg, Session, pipe = env
    ds = syn.ct_water(datetime.now())
    syn.write(ds[:2], tmp_path / "a")
    [sid] = pipe.process_folder(tmp_path / "a")
    with Session() as db:
        db.get(QCSession, sid).locked = True
        db.commit()
    syn.write(ds[2:], tmp_path / "b")
    pipe.process_folder(tmp_path / "b")
    with Session() as db:
        assert db.get(QCSession, sid).n_images == 2
        assert db.query(AuditLog).filter_by(action="images_after_lock").count() == 1


def test_upload_endpoint(env, tmp_path):
    c = client(env, "tina", "tech")
    paths = syn.write(syn.ct_water(datetime.now()), tmp_path / "up")
    files = [("files", (p.name, p.read_bytes(), "application/dicom")) for p in paths]
    r = c.post("/upload", files=files)
    assert r.status_code == 200 and "CT 1" in r.text


def test_due_status():
    cfg_p = type("P", (), {"interval_days": 1, "frequency": "daily"})()
    now = datetime(2026, 12, 10, 15, 0)
    assert due_status(cfg_p, now.replace(hour=7), now) == "done"
    assert due_status(cfg_p, now - timedelta(days=1), now) == "due"
    assert due_status(cfg_p, now - timedelta(days=3), now) == "overdue"
    assert due_status(cfg_p, None, now) == "overdue"
    weekly = type("P", (), {"interval_days": 7, "frequency": "weekly"})()
    assert due_status(weekly, now - timedelta(days=3), now) == "done"
    assert due_status(weekly, now - timedelta(days=7), now) == "due"
    assert due_status(weekly, now - timedelta(days=10), now) == "overdue"
