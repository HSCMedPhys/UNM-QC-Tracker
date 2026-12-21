"""Compare, shielding, probes/HLD, EQUIP, notices/escalation, control view, formulas, plugins, PET/bars, FIPS."""
from datetime import datetime, timedelta

import pytest
import sqlalchemy

from qcapp import barcode, catalog, mailer, notices, synthetic as syn
from qcapp.analysis import REGISTRY, load_plugins, nm_bars, pet_uniform
from qcapp.db import (Equipment, Garment, GarmentInspection, HLDLog, ImageQualityReport, Measurement, NoticeLog,
                      QCSession, make_engine, now_local)
from tests.helpers import client, make_user, login

NOW = datetime(2026, 12, 1, 8, 0)


def _sessions(Session, scanner, protocol, metric, values, start, status="pass"):
    with Session() as db:
        for i, v in enumerate(values):
            s = QCSession(scanner_id=scanner, protocol_id=protocol, group_key=f"{scanner}|{protocol}|{i}|{start}",
                          acquired_at=start + timedelta(days=i), status=status)
            s.measurements.append(Measurement(metric_key=metric, value=v, status=status))
            db.add(s)
        db.commit()


def test_barcode_code128():
    c = barcode.codes("PPE-0001")
    assert c[0] == 104 and c[-1] == 106
    assert (104 + sum(i * v for i, v in enumerate(c[1:-2], 1))) % 103 == c[-2]
    svg = barcode.svg("PPE-0001")
    assert svg.startswith("<svg") and "PPE-0001" in svg
    with pytest.raises(ValueError):
        barcode.codes("é")


def test_compare_machines(env):
    cfg, Session, pipe = env
    c = client(env)
    t0 = now_local() - timedelta(days=20)
    _sessions(Session, "mr1", "mr_weekly_acr", "piu_percent", [93, 92.5, 92], t0)
    _sessions(Session, "mr2", "mr_weekly_acr_small", "piu_percent", [95, 96], t0)
    page = c.get("/compare")
    assert page.status_code == 200
    key = next(k for k in ["mri_acr:piu_percent"] if k in page.text)
    d = c.get("/api/compare", params={"metric": key}).json()
    assert {s["scanner"] for s in d["series"]} == {"mr1", "mr2"}
    d2 = c.get("/api/compare", params={"metric": key, "normalise": 1}).json()
    assert abs(sum(p["v"] for p in d2["series"][0]["points"])) < 1e-6


def test_shielding_scan_inspect_report(env):
    cfg, Session, pipe = env
    c = client(env)
    r = c.post("/shielding", data={"kind": "apron", "lead_mm": "0.5", "site": "Main Hospital", "location": "IR 1"},
               follow_redirects=False)
    tag = r.headers["location"].rsplit("/", 1)[1]
    assert tag == "PPE-0001"
    r = c.get("/shielding/scan", params={"tag": "ppe-0001"}, follow_redirects=False)
    assert r.headers["location"].startswith("/shielding/PPE-0001")
    assert "never" in c.get("/shielding").text
    c.post(f"/shielding/{tag}/inspect", data={"result": "fail", "defect_mm2": "40", "defect_location": "thyroid",
                                              "action": "removed", "next": "scan"})
    with Session() as db:
        g = db.query(Garment).one()
        assert g.status == "removed" and db.query(GarmentInspection).one().result == "fail"
    rep = c.get("/shielding/report")
    assert "PPE-0001" in rep.text and "thyroid" in rep.text
    assert "<svg" in c.get("/shielding/labels?tags=PPE-0001").text
    assert "not found" in c.get("/shielding/scan?tag=XYZ").text


def test_probes_and_disinfection(env):
    cfg, Session, pipe = env
    c = client(env)
    c.post("/equipment/new", data={"name": "US room 3", "modality": "US", "site": "Main Hospital"})
    with Session() as db:
        unit = db.query(Equipment).filter_by(modality="US").one().id
    c.post("/probes", data={"parent_id": unit, "name": "EV 9-4", "serial": "S1", "intracavitary": "1",
                            "barcode": "TV-01"})
    with Session() as db:
        p = db.query(Equipment).filter_by(modality="USPROBE").one()
        assert p.intracavitary and p.parent_id == unit
    assert "us_probe_check" in cfg.scanners[p.id].protocols
    r = c.get("/probes/scan?tag=tv-01", follow_redirects=False)
    assert r.headers["location"].startswith(f"/probes/{p.id}")
    r = c.post(f"/probes/{p.id}/hld", data={"method": "Cidex OPA soak", "indicator": "fail", "next": "scan"})
    assert "INDICATOR" in r.text
    with Session() as db:
        assert db.query(HLDLog).one().indicator_pass is False
    assert "FAIL" in c.get(f"/probes/{p.id}/hld.csv").text
    assert c.get(f"/forms/{p.id}/us_probe_check").status_code == 200


def test_equip_page_and_summary(env):
    cfg, Session, pipe = env
    c = client(env)
    assert "lead interpreting physician" in c.get("/equip").text
    c.post("/equip/iq", data={"equipment_id": "mg1", "deficiency": "Positioning", "description": "PNL short"})
    with Session() as db:
        rid = db.query(ImageQualityReport).one().id
    c.post(f"/equip/iq/{rid}/close", data={"corrective_action": "Reviewed with technologist"})
    s = c.get("/equip/summary").text
    assert "Reviewed with technologist" in s and "EQUIP 2" in s


def test_monitor_reminders_and_manager_summary(env):
    cfg, Session, pipe = env
    cfg.alerts.setdefault("email", {})["managers"] = ["mgr@hospital.local"]
    c = client(env)
    c.post("/equipment/new", data={"name": "Home WS Dr A", "modality": "DISPLAY", "site": "Main Hospital"})
    with Session() as db:
        e = db.query(Equipment).filter_by(modality="DISPLAY").one()
        e.contact_email = "dra@hospital.local"
        db.commit()
    mailer.SENT.clear()
    done = notices.run_due(cfg, Session, now_local().replace(hour=16))
    assert done["monitor_reminders"] == 1
    subjects = [m["Subject"] for m in mailer.SENT]
    assert any("leave your workstation on" in s for s in subjects)
    assert any("Display QC" in s for s in subjects)          # manager summary (daily check overdue)
    mailer.SENT.clear()
    notices.run_due(cfg, Session, now_local().replace(hour=16))   # sent once only
    assert not any("leave your workstation" in m["Subject"] for m in mailer.SENT)
    assert c.get("/notices").status_code == 200


def test_monthly_report(env):
    cfg, Session, pipe = env
    cfg.alerts.setdefault("email", {})["monthly_to"] = ["director@hospital.local"]
    mailer.SENT.clear()
    first = now_local().replace(day=1, hour=7)
    done = notices.run_due(cfg, Session, first)
    assert done["monthly_report"] is True
    msg = [m for m in mailer.SENT if "Monthly summary" in m["Subject"]][0]
    assert any(p.get_filename().endswith(".csv") for p in msg.iter_attachments())
    assert "text/csv" in client(env).get("/monthly-summary.csv").headers["content-type"]


def test_escalation(env):
    cfg, Session, pipe = env
    cfg.alerts["escalate_after_hours"] = 12
    with Session() as db:
        db.get(Equipment, "ct1").escalation_email = "biomed@hospital.local"
        s = QCSession(scanner_id="ct1", protocol_id="ct_daily_water", group_key="esc|1",
                      acquired_at=now_local() - timedelta(hours=20), status="fail")
        db.add(s)
        db.commit()
        sid = s.id
    mailer.SENT.clear()
    assert notices.run_due(cfg, Session)["escalations"] == 1
    assert any("biomed@hospital.local" in m["To"] for m in mailer.SENT)   # other notices may also be due at this hour
    assert notices.run_due(cfg, Session)["escalations"] == 0
    c = client(env)
    r = c.post(f"/sessions/{sid}/escalate", follow_redirects=False)
    assert r.status_code == 303 and len([m for m in mailer.SENT if "escalation" in m["Subject"]]) == 2


def test_control_view_and_tech_dashboard(env):
    cfg, Session, pipe = env
    _sessions(Session, "ct1", "ct_daily_water", "water_hu", [0.1 * (i % 3) for i in range(12)],
              now_local() - timedelta(days=15))
    c = client(env)
    page = c.get("/scanners/ct1/control")
    assert page.status_code == 200 and "Water CT number" in page.text
    make_user(Session, "tech1", "tech")
    login(c, "tech1")
    assert "To do today" in c.get("/").text


def test_formula_metric_and_plugin(env, tmp_path):
    cfg, Session, pipe = env
    from qcapp.config import MetricDef
    p = cfg.protocols["ct_daily_water"]
    p.metrics["water_x2"] = MetricDef(key="water_x2", label="2x water", formula="2 * water_hu", warn_high=100)
    folder = tmp_path / "in"
    syn.write(syn.ct_water(NOW, water_hu=3.0), folder)
    sid = pipe.process_folder(folder, source="upload", move=False)[0]
    with Session() as db:
        vals = {m.metric_key: m.value for m in db.get(QCSession, sid).measurements}
    assert abs(vals["water_x2"] - 2 * vals["water_hu"]) < 1e-9
    (tmp_path / "plug").mkdir()
    (tmp_path / "plug" / "my_phantom.py").write_text(
        "VERSION='x/1'\nNAME='my_phantom'\ndef analyze(images, params):\n    raise RuntimeError\n")
    assert load_plugins(tmp_path / "plug") == ["my_phantom"] and "my_phantom" in REGISTRY


def test_pet_and_bar_phantom():
    m = pet_uniform.analyze({"main": syn.pet_uniform(NOW)}, {}).metrics
    assert abs(m["suv_mean"] - 1.0) < 0.01 and m["axial_uniformity_percent"] < 2
    assert abs(pet_uniform.analyze({"main": syn.pet_uniform(NOW, suv_error=0.12)}, {}).metrics["suv_mean"] - 1.12) < 0.01
    b = nm_bars.analyze({"main": syn.nm_bars(NOW, fwhm_mm=3.8)}, {}).metrics
    assert abs(b["fwhm_mm"] - 3.8) < 0.4 and b["smallest_bar_resolved_mm"] == pytest.approx(2.5, abs=0.15)


def test_pipeline_routes_pet_and_bars(env, tmp_path):
    cfg, Session, pipe = env
    folder = tmp_path / "in"
    syn.write(syn.pet_uniform(NOW) + syn.nm_bars(NOW) + syn.nm_flood(NOW, station="NM1"), folder)
    ids = pipe.process_folder(folder, source="upload", move=False)
    with Session() as db:
        got = {(s.scanner_id, s.protocol_id): s.status for s in (db.get(QCSession, i) for i in ids)}
    assert got == {("pet1", "pet_daily_uniform"): "pass", ("nm1", "nm_bars_weekly"): "pass",
                   ("nm1", "nm_flood_daily"): got[("nm1", "nm_flood_daily")]}


def test_migration_adds_new_columns(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.sqlite3'}"
    eng = sqlalchemy.create_engine(url)
    with eng.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE equipment (id VARCHAR(64) PRIMARY KEY, name VARCHAR(128), modality VARCHAR(16))")
    eng.dispose()
    eng = make_engine(url)
    cols = {c["name"] for c in sqlalchemy.inspect(eng).get_columns("equipment")}
    assert {"contact_email", "escalation_email", "intracavitary", "barcode"} <= cols


def test_session_cookie_is_sha256_signed(env):
    c = client(env)
    from qcapp.web.app import fips_kernel
    import itsdangerous, hashlib
    cookie = c.cookies.get("session")
    cfg = env[0]
    secret = (cfg.data_dir / "secret.key").read_text().strip()
    itsdangerous.TimestampSigner(secret, digest_method=hashlib.sha256, key_derivation="hmac").unsign(cookie)
    with pytest.raises(itsdangerous.BadSignature):
        itsdangerous.TimestampSigner(secret).unsign(cookie)
    assert "fips_kernel" in c.get("/api/health").json()


def test_custom_status_labels(env):
    cfg, Session, pipe = env
    cfg.web["status_labels"] = {"warn": "action"}
    cfg.web["status_colors"] = {"pass": "#0a7"}
    with Session() as db:
        db.add(QCSession(scanner_id="ct1", protocol_id="ct_daily_water", group_key="lbl|1",
                         acquired_at=now_local(), status="warn"))
        db.commit()
    page = client(env).get("/").text
    assert ">action</span>" in page and "--pass:#0a7" in page
