"""Equipment inventory, checklists, test builder, limits, staff/CE, documents, packets, SSO, SPC."""
import io
import zipfile
from datetime import datetime, timedelta

import pytest

from qcapp import catalog, expiry, records, spc
from qcapp.db import (CEEntry, Credential, Equipment, Measurement, QCSession, ServiceEvent, Staff, TestTemplate,
                      ToleranceOverride, now_local)
from tests.helpers import PW, client, login, make_user


def test_builtin_tests_seeded_and_assigned(env):
    cfg, Session, pipe = env
    with Session() as db:
        assert db.get(TestTemplate, "display_daily") is not None
        assert db.get(TestTemplate, "mg_repeat_reject").frequency == "quarterly"
        assert db.query(Equipment).count() == len(cfg.base_scanners)
    assert "mg_compression" in cfg.scanners["mg1"].protocols
    assert cfg.protocols["mg_compression"].kind == "form"
    assert cfg.scanners["mr2"].site == "Ortho Clinic"


def test_formula_is_safe():
    assert catalog.eval_formula("100 * a / b", {"a": 2, "b": 50}) == 4
    assert catalog.eval_formula("a / b", {"a": 1, "b": 0}) is None
    with pytest.raises(ValueError):
        catalog.eval_formula("__import__('os')", {})
    errs = catalog.validate_items([{"key": "x", "label": "X", "type": "calc", "formula": "y * 2"}])
    assert any("unknown keys" in e for e in errs)


def test_pages_render(env):
    c = client(env)
    for url in ["/", "/?site=Main+Hospital", "/equipment", "/equipment/mg1", "/equipment/new", "/tests",
                "/tests/display_weekly", "/tests/new", "/tests/new?copy_from=mg_compression",
                "/tests/limits/mr_weekly_acr", "/staff", "/documents", "/corrective-actions",
                "/equipment/mg1/packet", "/forms/mg1/mg_compression", "/scanners/mg1"]:
        r = c.get(url)
        assert r.status_code == 200, (url, r.text[:500])
    assert "Main Hospital" in c.get("/").text


def test_add_monitor_and_enter_daily_check(env):
    cfg, Session, pipe = env
    c = client(env)
    r = c.post("/equipment/new", data={"name": "Reading room 1 left", "modality": "DISPLAY", "site": "Main Hospital",
                                       "manufacturer": "Barco", "contract_expires": "2027-01-01"},
               follow_redirects=False)
    assert r.status_code == 303
    eid = r.headers["location"].rsplit("/", 1)[1]
    assert set(cfg.scanners[eid].protocols) == {"display_daily", "display_weekly"}
    form = {"clean": "pass", "ambient": "pass", "p5_95": "fail", "line_pairs": "pass", "no_artifacts": "pass",
            "comment": "5% patch not visible"}
    r = c.post(f"/forms/{eid}/display_daily", data=form, follow_redirects=False)
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    with Session() as db:
        s = db.get(QCSession, sid)
        assert s.status == "fail" and s.source == "form"
        assert s.header["_form"]["comment"] == "5% patch not visible"
    page = c.get(f"/sessions/{sid}").text
    assert "5% patch not visible" in page and "Fail" in page
    # edit, then compliance counts it
    r = c.post(f"/sessions/{sid}/form", data={**form, "p5_95": "pass", "reason": "re-checked after cleaning"},
               follow_redirects=False)
    with Session() as db:
        assert db.get(QCSession, sid).status == "pass"
        start, end = records.period_bounds("month", now_local().date())
        comp = records.compliance(db, cfg, eid, start, end)
        daily = [p for p in comp["protocols"] if p["id"] == "display_daily"][0]
        assert daily["n_sessions"] == 1


def test_calc_items_and_limits(env):
    cfg, Session, pipe = env
    c = client(env)
    r = c.post("/forms/mg1/mg_repeat_reject", data={"total": "1000", "repeats": "30", "rejects": "40",
                                                    "top_reason": "Positioning"}, follow_redirects=False)
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    with Session() as db:
        s = db.get(QCSession, sid)
        vals = {m.metric_key: (m.value, m.status) for m in s.measurements}
        assert vals["repeat_rate"] == (3.0, "warn")
        assert vals["reject_rate"] == (4.0, "pass")
        assert s.status == "warn"


def test_tech_cannot_build_tests(env):
    c = client(env, "tech1", "tech")
    r = c.post("/tests/save", data={"name": "x", "modality": "CT", "frequency": "daily",
                                    "i_0_label": "a", "i_0_type": "passfail"})
    assert r.status_code == 403


def test_test_builder_create_edit_and_assign(env):
    cfg, Session, pipe = env
    c = client(env)
    data = {"name": "CT monthly visual", "modality": "CT", "frequency": "monthly", "active": "1",
            "i_0_label": "Laser alignment ok", "i_0_type": "passfail",
            "i_1_label": "CT number of water", "i_1_key": "water", "i_1_type": "number", "i_1_units": "HU",
            "i_1_nominal": "0", "i_1_warn": "4", "i_1_fail": "5",
            "i_2_label": "", "i_2_type": "number"}
    r = c.post("/tests/save", data=data, follow_redirects=False)
    assert r.status_code == 303
    tid = r.headers["location"].rsplit("/", 1)[1]
    assert cfg.protocols[tid].metrics["water"].fail == 5
    # bad formula is refused with a message
    bad = {**data, "id": tid, "i_2_label": "Calc", "i_2_type": "calc", "i_2_formula": "nope + 1"}
    r = c.post("/tests/save", data=bad)
    assert r.status_code == 200 and "unknown keys" in r.text
    # tighten limit -> new version, audited
    r = c.post("/tests/save", data={**data, "id": tid, "i_1_fail": "4.5", "reason": "physicist"}, follow_redirects=False)
    with Session() as db:
        assert db.get(TestTemplate, tid).version == 2
    assert cfg.protocols[tid].metrics["water"].fail == 4.5
    assert "changed &#39;CT number of water&#39;" in c.get(f"/tests/{tid}").text
    # assign to ct1
    r = c.post("/equipment/ct1", data={"tests_form": "1", "tests": ["ct_daily_checklist", tid], "active": "1"},
               follow_redirects=False)
    assert tid in cfg.scanners["ct1"].protocols
    assert c.get(f"/forms/ct1/{tid}").status_code == 200


def test_limit_override_and_reset(env):
    cfg, Session, pipe = env
    c = client(env)
    page = c.get("/tests/limits/ct_daily_water")
    assert page.status_code == 200
    base = cfg.base_protocols["ct_daily_water"].metrics["water_hu"]
    form = {}
    for key, m in cfg.base_protocols["ct_daily_water"].metrics.items():
        for f in ("nominal", "warn", "fail", "warn_low", "warn_high", "fail_low", "fail_high"):
            v = getattr(m, f)
            form[f"{key}__{f}"] = "" if v is None else str(v)
        if m.baseline:
            rel = m.baseline.get("relative")
            for f in ("warn", "fail"):
                bv = m.baseline.get(f)
                form[f"{key}__b_{f}"] = "" if bv is None else str(bv * 100 if rel else bv)
            if rel:
                form[f"{key}__b_rel"] = "1"
    # unchanged form -> no overrides
    r = c.post("/tests/limits/ct_daily_water", data={**form, "reason": "no-op"}, follow_redirects=False)
    with Session() as db:
        assert db.query(ToleranceOverride).count() == 0
    form["water_hu__fail"] = "3"
    r = c.post("/tests/limits/ct_daily_water", data={**form, "reason": "tighter"}, follow_redirects=False)
    assert r.status_code == 303
    assert cfg.protocols["ct_daily_water"].metrics["water_hu"].fail == 3
    assert cfg.base_protocols["ct_daily_water"].metrics["water_hu"].fail == base.fail
    r = c.post("/tests/limits/ct_daily_water", data={**form, "water_hu__reset": "1", "reason": "back"},
               follow_redirects=False)
    assert cfg.protocols["ct_daily_water"].metrics["water_hu"].fail == base.fail


def test_staff_credentials_and_ce(env):
    cfg, Session, pipe = env
    c = client(env)
    r = c.post("/staff", data={"name": "Pat Tech", "title": "Technologist", "modalities": ["MG", "CT"],
                               "site": "Main Hospital"}, follow_redirects=False)
    sid = int(r.headers["location"].rsplit("/", 1)[1])
    soon = (now_local() + timedelta(days=20)).date().isoformat()
    c.post(f"/staff/{sid}/credential", data={"kind": "ARRT registration", "number": "123", "expires": soon})
    c.post(f"/staff/{sid}/ce", data={"date": now_local().date().isoformat(), "hours": "10",
                                     "category": "Mammography", "title": "DBT update"})
    with Session() as db:
        st = db.get(Staff, sid)
        status = {x["req"].name: x for x in expiry.ce_status(db, st)}
        assert status["MQSA technologist CE"]["hours"] == 10 and not status["MQSA technologist CE"]["ok"]
        items = expiry.upcoming(db, cfg)
        kinds = {(i["kind"], i["state"]) for i in items}
        assert ("Credential", "soon") in kinds and ("CE", "short") in kinds
    assert "ARRT registration" in c.get("/").text  # dashboard panel
    # renew replaces the old one
    c.post(f"/staff/{sid}/credential", data={"kind": "ARRT registration", "expires": "2030-01-01"})
    with Session() as db:
        assert db.query(Credential).filter_by(staff_id=sid, active=True).count() == 1
    # technologists cannot see the staff list
    make_user(Session, "tech1", "tech")
    login(c, "tech1")
    assert c.get("/staff").status_code == 403
    subject, body = expiry.digest_text(cfg, items)
    assert "Pat Tech" in body


def test_documents_upload_download_void_and_packet(env):
    cfg, Session, pipe = env
    c = client(env)
    pdf = b"%PDF-1.4 fake survey"
    r = c.post("/documents", data={"title": "2026 annual survey", "doc_type": "annual_survey", "equipment_id": "mg1",
                                   "doc_date": "2026-06-01"},
               files={"file": ("survey.pdf", pdf, "application/pdf")}, follow_redirects=False)
    assert r.status_code == 303
    r = c.post("/documents", data={"title": "x", "equipment_id": "mg1"},
               files={"file": ("evil.html", b"<script>", "text/html")})
    assert r.status_code == 400
    lib = c.get("/documents?equipment=mg1").text
    assert "2026 annual survey" in lib
    from qcapp.db import Document
    with Session() as db:
        d = db.query(Document).one()
    r = c.get(f"/documents/{d.id}/download")
    assert r.content == pdf and "attachment" in r.headers["content-disposition"]
    assert r.headers["content-type"] == "application/octet-stream"
    pk = c.get("/equipment/mg1/packet").text
    assert "2026 annual survey" in pk and "QC performed, by month" in pk
    z = zipfile.ZipFile(io.BytesIO(c.get("/equipment/mg1/packet.zip").content))
    names = z.namelist()
    assert "00_accreditation_packet.html" in names and any(n.endswith("survey.pdf") for n in names)
    r = c.post(f"/documents/{d.id}/void", data={"reason": "wrong unit"}, follow_redirects=False)
    assert "2026 annual survey" not in c.get("/documents?equipment=mg1").text


def test_corrective_action_turnaround(env):
    cfg, Session, pipe = env
    c = client(env)
    t0 = now_local() - timedelta(days=3)
    with Session() as db:
        f = QCSession(scanner_id="ct1", protocol_id="ct_daily_water", group_key="t|1", acquired_at=t0, status="fail")
        ok = QCSession(scanner_id="ct1", protocol_id="ct_daily_water", group_key="t|2",
                       acquired_at=t0 + timedelta(hours=30), status="pass")
        db.add_all([f, ok])
        db.flush()
        db.add(ServiceEvent(scanner_id="ct1", description="Called GE", session_id=f.id,
                            resolved_at=t0 + timedelta(hours=6), resolution="Recalibrated"))
        db.commit()
        rep = records.corrective_actions(db, cfg, ["ct1"], t0 - timedelta(days=1), now_local())
    assert rep["n"] == 1 and abs(rep["rows"][0]["hours"] - 6) < 0.01
    assert "Recalibrated" in rep["rows"][0]["how"]
    page = c.get("/corrective-actions")
    assert "Called GE" in page.text
    assert "text/csv" in c.get("/corrective-actions?format=csv").headers["content-type"]


def test_control_limits_and_signals():
    lim = {"mean": 0.0, "sd": 1.0}
    vals = [0.1, -0.2, 0.3, 3.5, 0.2, 2.5, 2.4, 0, 0.2, 0.6, 1.0, 1.4, 1.8, 2.2, 1.1, 1.2]
    sig = spc.signals(vals, lim)
    assert 1 in sig[3]
    assert 2 in sig[6]
    assert 4 in sig[13]   # rising 6 in a row, by 2 SD
    assert 3 in sig[15]   # 8 above mean, averaging > 1 SD
    tiny = spc.signals([0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.65, 0.7], lim)
    assert not any(tiny)  # small steady rise inside normal scatter: no alarm


def test_control_limits_in_trend_api(env):
    cfg, Session, pipe = env
    c = client(env)
    t0 = now_local() - timedelta(days=40)
    with Session() as db:
        for i in range(30):
            s = QCSession(scanner_id="ct1", protocol_id="ct_daily_water", group_key=f"x|{i}",
                          acquired_at=t0 + timedelta(days=i), status="pass")
            v = ((0.5 if i % 2 else -0.5) + 0.01 * (i % 5)) if i < 29 else 4.0
            s.measurements.append(Measurement(metric_key="water_hu", value=v, status="pass"))
            db.add(s)
        db.commit()
    d = c.get("/api/trend", params={"scanner": "ct1", "protocol": "ct_daily_water", "metric": "water_hu"}).json()
    assert d["control"]["n"] == 20
    assert d["points"][-1]["signal"]
    assert "Statistical signals" in c.get("/scanners/ct1").text


def test_ldap_login_creates_user_with_mapped_role(env):
    cfg, Session, pipe = env
    from fastapi.testclient import TestClient
    from qcapp.web.app import create_app
    from qcapp.auth_ldap import role_for_groups
    from qcapp.db import User
    assert role_for_groups(["CN=Radiology-Techs,OU=G,DC=h", "CN=QC-Admins,OU=G,DC=h"],
                           {"Radiology-Techs": "tech", "QC-Admins": "admin"}, None) == "admin"
    assert role_for_groups(["CN=Other,DC=h"], {"X": "tech"}, None) is None
    make_user(Session)  # local break-glass admin
    cfg.web["ldap"] = {"enabled": True}
    app = create_app(cfg, Session, pipe)
    app.state.ldap_authenticate = lambda conf, u, p: (
        {"username": "jdoe", "full_name": "Jane Doe", "email": None, "role": "physicist", "site": "Imaging Center"}
        if (u, p) == ("jdoe", "domain-pw") else None)
    c = TestClient(app)
    assert c.post("/login", data={"username": "jdoe", "password": "bad"}, follow_redirects=False).status_code == 200
    r = c.post("/login", data={"username": "jdoe", "password": "domain-pw"}, follow_redirects=False)
    assert r.status_code == 303
    with Session() as db:
        u = db.query(User).filter_by(username="jdoe").one()
        assert u.auth == "ldap" and u.role == "physicist" and u.site == "Imaging Center"
    # dashboard defaults to the user's site
    assert "Imaging Center" in c.get("/").text
    # local admin still works
    c.get("/logout")
    assert c.post("/login", data={"username": "admin", "password": PW}, follow_redirects=False).status_code == 303
    cfg.web.pop("ldap")


def test_header_sso_only_from_trusted_proxy(env):
    cfg, Session, pipe = env
    from fastapi.testclient import TestClient
    from qcapp.web.app import create_app
    make_user(Session, "jsmith", "tech")
    cfg.web["header_auth"] = {"enabled": True, "header": "X-Remote-User", "trusted_proxies": ["testclient"]}
    c = TestClient(create_app(cfg, Session, pipe))
    r = c.get("/", headers={"X-Remote-User": "HOSPITAL\\jsmith"}, follow_redirects=False)
    assert r.status_code == 200
    cfg.web["header_auth"]["trusted_proxies"] = ["10.0.0.5"]
    c2 = TestClient(create_app(cfg, Session, pipe))
    r = c2.get("/", headers={"X-Remote-User": "jsmith"}, follow_redirects=False)
    assert r.status_code == 303
    cfg.web.pop("header_auth")


def test_quarterly_slots():
    s, e = records.period_bounds("year", datetime(2025, 5, 1).date())
    slots = records._slots("quarterly", s, e, set(range(7)), datetime(2025, 8, 15))
    assert [x[0] for x in slots] == ["Q1 2025", "Q2 2025"]
    slots = records._slots("annual", s, e, set(range(7)), datetime(2026, 2, 1))
    assert [x[0] for x in slots] == ["2025"]
    # counted once, in the month the quarter ends
    s, e = records.period_bounds("month", datetime(2025, 3, 10).date())
    assert [x[0] for x in records._slots("quarterly", s, e, set(range(7)), datetime(2025, 8, 15))] == ["Q1 2025"]
    s, e = records.period_bounds("month", datetime(2025, 2, 10).date())
    assert records._slots("quarterly", s, e, set(range(7)), datetime(2025, 8, 15)) == []
