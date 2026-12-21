"""Internal-only operation: patient-data guard, self-test, diagnostic bundle, signed offline updates."""
from datetime import datetime

import pydicom
import pytest

from qcapp import privacy, synthetic as syn
from qcapp.db import QCSession, UnmatchedSeries, AuditLog

NOW = datetime(2026, 12, 1, 8, 0)


def _ct(tmp_path, name, pid="123456"):
    ds = syn.ct_water(NOW)
    for d in ds:
        d.PatientName, d.PatientID = name, pid
        d.PatientBirthDate = "19610214"
    folder = tmp_path / "in"
    syn.write(ds, folder)
    return folder


@pytest.mark.parametrize("name,phantom", [("ACR^PHANTOM", True), ("QC0001", True), ("CT DAILY WATER", True),
                                          ("DOE^JANE", False), ("TESTA^MARIO", False), ("", True)])
def test_phantom_name_detection(name, phantom):
    assert privacy.looks_like_phantom(name, privacy.settings(type("C", (), {"privacy": {}})())["words"]) is phantom


def test_patient_identifiers_stripped_before_storage(env, tmp_path):
    cfg, Session, pipe = env
    ids = pipe.process_folder(_ct(tmp_path, "DOE^JANE"), source="upload", move=False)
    with Session() as db:
        s = db.get(QCSession, ids[0])
        assert "PatientName" not in s.header and "PatientID" not in s.header
        assert "Patient identifiers were removed" in (s.error or "")
        stored = [pydicom.dcmread(f) for f in __import__("pathlib").Path(s.files_dir).rglob("*.dcm")]
        assert stored and all(str(d.PatientName) == "" and str(d.PatientBirthDate) == "" for d in stored)
        a = db.query(AuditLog).filter_by(action="patient_data_guard").one()
        assert "DOE" not in a.detail and "PatientName" in a.detail


def test_phantom_names_are_left_alone(env, tmp_path):
    cfg, Session, pipe = env
    ids = pipe.process_folder(_ct(tmp_path, "QC^PHANTOM"), source="upload", move=False)
    with Session() as db:
        s = db.get(QCSession, ids[0])
        assert s.header.get("PatientName") == "QC^PHANTOM"
        assert not db.query(AuditLog).filter_by(action="patient_data_guard").count()


def test_quarantine_and_reject(env, tmp_path):
    cfg, Session, pipe = env
    cfg.privacy["on_patient_data"] = "quarantine"
    assert pipe.process_folder(_ct(tmp_path, "DOE^JANE"), source="upload", move=False) == []
    with Session() as db:
        um = db.query(UnmatchedSeries).one()
        assert "Held for review" in um.reason and "PatientName" not in (um.tags or {})
    cfg.privacy["on_patient_data"] = "reject"
    folder = _ct(tmp_path / "b", "SMITH^JOHN")
    assert pipe.process_folder(folder, source="dicom", move=True) == []
    assert not list(folder.rglob("*.dcm"))     # deleted, not stored
    with Session() as db:
        assert db.query(UnmatchedSeries).count() == 1


# ------------------------------------------------------------------ self-test and bundle
import io
import json
import zipfile

from qcapp import support, updates
from tests.helpers import client


def test_self_test_reports_core_checks(env):
    cfg, Session, pipe = env
    names = {t["name"]: t for t in support.self_test(cfg, Session)}
    assert names["Database"]["status"] == "pass"
    assert {"Disk space", "DICOM receiver", "Mail relay", "Clock"} <= set(names)
    assert all(t["status"] in ("pass", "warn", "fail", "info") for t in names.values())


def test_bundle_has_no_patient_data_or_secrets(env, tmp_path):
    cfg, Session, pipe = env
    pipe.process_folder(_ct(tmp_path, "DOE^JANE", pid="MRN998877"), source="upload", move=False)
    support.setup_logging(cfg)
    import logging
    import logging.handlers
    logging.getLogger("qcapp.test").warning("lookup PatientName='DOE^JANE' from 10.1.2.3 mail ops@hospital.org")
    cfg.alerts.setdefault("email", {})["password"] = "Sup3rSecret!"
    import yaml
    raw = yaml.safe_load(open(cfg.path)); raw.setdefault("alerts", {}).setdefault("email", {})["password"] = "Sup3rSecret!"
    open(cfg.path, "w").write(yaml.safe_dump(raw))
    name, data = support.build_bundle(cfg, Session, days=7)
    z = zipfile.ZipFile(io.BytesIO(data))
    blob = b"".join(z.read(n) for n in z.namelist())
    for secret in (b"DOE", b"JANE", b"MRN998877", b"19610214", b"Sup3rSecret", b"10.1.2.3", b"ops@hospital.org"):
        assert secret not in blob, secret
    assert not [n for n in z.namelist() if n.endswith(".dcm")]
    assert json.loads(z.read("manifest.json"))["contains_patient_data"] is False
    assert any(n.startswith("logs/") for n in z.namelist())
    root = logging.getLogger()
    for h in [h for h in root.handlers if isinstance(h, logging.handlers.TimedRotatingFileHandler)]:
        root.removeHandler(h); h.close()


def test_network_plan_ends_with_block_all(env):
    cfg, Session, pipe = env
    plan = support.network_plan(cfg)
    assert plan[-1]["proto"] == "BLOCK" and any(r["what"] == "Images from PACS" for r in plan)


def test_support_pages_permissions(env):
    with client(env, "tech1", "tech") as c:
        assert c.get("/support").status_code == 403
    with client(env, "phys", "physicist") as c:
        r = c.post("/support/selftest")
        assert r.status_code == 200 and "Database" in r.text
        assert c.post("/support/bundle", data={"days": 7, "mask": "1"}).status_code == 403
    with client(env, "admin", "admin") as c:
        assert "what will be sent" in c.get("/support/bundle-preview?days=7&mask=1").text
        r = c.post("/support/bundle", data={"days": 7, "mask": "1"})
        assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
        assert "README.txt" in zipfile.ZipFile(io.BytesIO(r.content)).namelist()


# ------------------------------------------------------------------ signed updates
def _site(tmp_path, cfg):
    keydir = tmp_path / "keys"
    priv, pub = updates.keygen(keydir)
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    (trusted / "publisher.pem").write_bytes(pub.read_bytes())
    cfg.updates["trusted_keys_dir"] = str(trusted)
    src = tmp_path / "src"
    (src / "qcapp").mkdir(parents=True)
    (src / "qcapp" / "__init__.py").write_text('__version__ = "9.0.0"\n')
    (src / "requirements.txt").write_text("pydicom\n")
    return priv, src


def test_update_sign_verify_and_tamper(env, tmp_path):
    cfg, Session, pipe = env
    priv, src = _site(tmp_path, cfg)
    pkg = updates.build(src, priv.read_bytes(), tmp_path / "u.qcu", version="9.0.0", notes="Test release")
    v = updates.verify(cfg, pkg)
    assert v.manifest["version"] == "9.0.0" and v.signer == "publisher.pem"
    # altered file
    bad = tmp_path / "bad.qcu"
    with zipfile.ZipFile(pkg) as zi, zipfile.ZipFile(bad, "w") as zo:
        for n in zi.namelist():
            zo.writestr(n, zi.read(n) + (b"#evil" if n == "payload/qcapp/__init__.py" else b""))
    with pytest.raises(updates.UpdateError, match="changed"):
        updates.verify(cfg, bad)
    # signed by somebody else
    other, _ = updates.keygen(tmp_path / "other")
    rogue = updates.build(src, other.read_bytes(), tmp_path / "rogue.qcu", version="9.0.0")
    with pytest.raises(updates.UpdateError, match="trusted key"):
        updates.verify(cfg, rogue)
    # older version
    old = updates.build(src, priv.read_bytes(), tmp_path / "old.qcu", version="1.0.0")
    with pytest.raises(updates.UpdateError, match="not newer"):
        updates.verify(cfg, old)


def test_update_apply_and_rollback_keep_site_config(env, tmp_path):
    cfg, Session, pipe = env
    priv, src = _site(tmp_path, cfg)
    root = tmp_path / "install"
    (root / "qcapp").mkdir(parents=True)
    (root / "qcapp" / "__init__.py").write_text('__version__ = "1.8.0"\n')
    (root / "qcapp" / "old_module.py").write_text("x = 1\n")
    (root / "config").mkdir()
    (root / "config" / "qc_config.yaml").write_text("site: mine\n")
    pkg = updates.build(src, priv.read_bytes(), tmp_path / "u.qcu", version="9.0.0")
    e = updates.apply(cfg, pkg, root=root, run_pip=False)
    assert "9.0.0" in (root / "qcapp" / "__init__.py").read_text()
    assert not (root / "qcapp" / "old_module.py").exists()
    assert (root / "config" / "qc_config.yaml").read_text() == "site: mine\n"
    assert updates.history(cfg)[0]["to"] == "9.0.0" and e["backup"]
    updates.rollback(cfg, root=root)
    assert "1.8.0" in (root / "qcapp" / "__init__.py").read_text()
    assert (root / "qcapp" / "old_module.py").exists()


def test_update_refuses_protected_paths(env, tmp_path):
    cfg, Session, pipe = env
    priv, src = _site(tmp_path, cfg)
    (src / "config").mkdir()
    (src / "config" / "builtin_tests.yaml").write_text("ok: 1\n")
    pkg = updates.build(src, priv.read_bytes(), tmp_path / "u.qcu", version="9.0.0")
    # hand-craft a signed package that tries to overwrite the site config
    import base64, hashlib
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    m = json.loads(zipfile.ZipFile(pkg).read("manifest.json"))
    m["files"]["config/qc_config.yaml"] = hashlib.sha256(b"evil").hexdigest()
    body = json.dumps(m).encode()
    key = serialization.load_pem_private_key(priv.read_bytes(), None)
    evil = tmp_path / "evil.qcu"
    with zipfile.ZipFile(pkg) as zi, zipfile.ZipFile(evil, "w") as zo:
        for n in zi.namelist():
            if n not in ("manifest.json", "manifest.sig"):
                zo.writestr(n, zi.read(n))
        zo.writestr("payload/config/qc_config.yaml", b"evil")
        zo.writestr("manifest.json", body)
        zo.writestr("manifest.sig", base64.b64encode(key.sign(body, ec.ECDSA(hashes.SHA256()))))
    with pytest.raises(updates.UpdateError, match="protected"):
        updates.verify(cfg, evil)


# ------------------------------------------------------------------ continuing experience, previous-result scoring
from datetime import timedelta

from qcapp import expiry
from qcapp.config import MetricDef
from qcapp.db import Credential, ExperienceEntry, Staff, now_local
from qcapp.scoring import score


def _person(db, title, mods, username=None):
    st = Staff(name=f"Test {title}", title=title, modalities=mods, username=username)
    db.add(st); db.flush()
    expiry.seed_experience(db)
    return st


def test_physicist_survey_experience_counts_units_and_facilities(env):
    cfg, Session, pipe = env
    now = now_local()
    with Session() as db:
        st = _person(db, "Physicist", ["MG"])
        for i, (fac, unit) in enumerate([("A", "1"), ("A", "2"), ("A", "2"), ("A", "3"), ("A", "4"), ("A", "5")]):
            db.add(ExperienceEntry(staff_id=st.id, kind="survey", date=now - timedelta(days=30 * (i + 1)),
                                   modality="MG", facility=fac, unit=unit))
        db.flush()
        x = [r for r in expiry.experience_status(db, st) if r["req"].kind == "survey"][0]
        assert (x["count"], x["facilities"], x["ok"]) == (5, 1, False)      # repeat survey of unit 2 counts once
        db.add(ExperienceEntry(staff_id=st.id, kind="survey", date=now - timedelta(days=10), modality="MG",
                               facility="B", unit="9"))
        db.flush()
        x = [r for r in expiry.experience_status(db, st) if r["req"].kind == "survey"][0]
        assert x["ok"] and x["lapse"] is not None                          # oldest survey ages out -> lapse date


def test_exam_counts_and_moc_waiver(env):
    cfg, Session, pipe = env
    now = now_local()
    with Session() as db:
        tech = _person(db, "Technologist", ["MG"])
        db.add(ExperienceEntry(staff_id=tech.id, kind="exams", date=now - timedelta(days=40), modality="MG", count=150))
        db.add(ExperienceEntry(staff_id=tech.id, kind="exams", date=now - timedelta(days=900), modality="MG", count=500))
        db.flush()
        x = expiry.experience_status(db, tech)[0]
        assert x["count"] == 150 and not x["ok"] and x["short"] == 50       # 900-day-old entry is outside 24 months
        rad = _person(db, "Radiologist", ["CT"])
        db.add(Credential(staff_id=rad.id, kind="ABR certification", expires=now + timedelta(days=300)))
        db.flush()
        x = expiry.experience_status(db, rad)[0]
        assert x["ok"] and x["waived"]
        items = expiry.upcoming(db, cfg)
        assert any(i["kind"] == "Experience" and i["who"] == tech.name for i in items)


def test_experience_pages_and_import(env):
    with client(env, "admin", "admin") as c:
        c.post("/staff", data={"name": "Dana Rivera", "title": "Radiologist", "modalities": "MG", "username": "drivera"})
        r = c.post("/staff-experience/import", data={"rows": "drivera, 2026-11, MG, 412\nnobody, 2026-11, MG, 3"})
        assert r.status_code == 200 and "Imported 1" in r.text and "nobody" in r.text
        page = c.get("/staff/1")
        assert "412 of 960 exams" in page.text
        c.post("/staff/1/experience", data={"kind": "exams", "date": "2026-12-01", "modality": "MG", "count": "600"})
        assert "1,012 of 960 exams" in c.get("/staff/1").text


def test_center_frequency_scored_against_previous_week():
    m = MetricDef(key="cf", label="Central frequency", units="Hz", previous={"warn": 1.5, "fail": 3, "units": "ppm"})
    f0 = 63_876_500.0
    assert score(m, f0, None, None)[0] == "info"                    # first result: nothing to compare
    assert score(m, f0 + 60, None, f0)[0] == "pass"                 # 0.9 ppm
    assert score(m, f0 + 120, None, f0)[0] == "warn"                # 1.9 ppm
    assert score(m, f0 + 250, None, f0)[0] == "fail"                # 3.9 ppm
    assert "change from previous result" in m.describe()


def test_pipeline_uses_previous_session_for_center_frequency(env, tmp_path):
    cfg, Session, pipe = env
    from qcapp import synthetic as syn
    ids = []
    for i, df in enumerate((0, 40, 400)):
        when = datetime(2026, 11, 2 + 7 * i, 8, 0)
        ds = syn.mr_acr(when, freq_mhz=63.8765 + df / 1e6)
        folder = tmp_path / f"mr{i}"
        syn.write(ds, folder)
        ids += pipe.process_folder(folder, source="upload", move=False)
    with Session() as db:
        st = [next(m.status for m in db.get(QCSession, i).measurements if m.metric_key == "center_frequency_hz") for i in ids]
        assert st[0] == "info" and st[1] == "pass" and st[2] == "fail"   # 360 Hz at 63.9 MHz = 5.6 ppm, fail at 1.5 ppm
        assert "since" in (db.get(QCSession, ids[2]).error or "")


def test_ce_requirement_form_reaches_its_route(env):
    """Regression: /staff/{sid} used to swallow the CE requirement form (422)."""
    with client(env, "admin", "admin") as c:
        assert c.post("/staff-requirements", data={"name": "X", "hours": "5", "window_months": "12"}).status_code == 200


# ------------------------------------------------------------------ personal dashboards
from qcapp.db import User
from qcapp.web import dashprefs


def test_dashboard_view_focus_panels_and_everything(env):
    cfg = env[0]
    with client(env, "phys", "physicist") as c:
        r = c.post("/dashboard/views/new", data={"name": "CT", "preset": "ct"}, follow_redirects=False)
        assert r.status_code == 303
        page = c.get("/")
        assert "Showing <b>CT</b> only" in page.text
        assert cfg.scanners["ct1"].name in page.text and cfg.scanners["mg1"].name not in page.text
        assert "Latest numbers" in page.text and "Pinned charts" in page.text
        assert cfg.scanners["mg1"].name in c.get("/?all=1").text
        # pick panels and order: machines first, compact table, no tiles
        form = {"view": "1", "name": "CT only", "modalities": ["CT"], "days": "30", "machines": "compact"}
        for n, (k, _) in enumerate(dashprefs.load(_user(env, "phys"))["views"][1]["panels"]):
            form[f"order_{k}"] = "0" if k == "machines" else str(n + 1)
            if k in ("machines", "recent"):
                form[f"show_{k}"] = "1"
        c.post("/dashboard/customize", data=form)
        v = dashprefs.load(_user(env, "phys"))["views"][1]
        assert v["name"] == "CT only" and dashprefs.visible(v) == ["machines", "recent"] and v["days"] == 30
        page = c.get("/?view=1")
        assert "results awaiting review" not in page.text and "<th>Tests</th>" in page.text
        # the first view is untouched and switching back is remembered
        c.get("/?view=0")
        assert dashprefs.load(_user(env, "phys"))["active"] == 0


def _user(env, name):
    with env[1]() as db:
        return db.query(User).filter_by(username=name).one()


def test_pins_from_machine_page_and_compare(env):
    with client(env, "tech", "tech") as c:
        assert "Pin to dashboard" in c.get("/scanners/ct1").text
        r = c.post("/dashboard/pin", data={"scanner": "ct1", "protocol": "ct_daily_water", "metric": "water_hu",
                                           "back": "/scanners/ct1"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/scanners/ct1?msg=Pinned")
        c.post("/dashboard/pin", data={"pick": "ct1|ct_daily_water|noise_sd"})
        c.post("/dashboard/pin", data={"kind": "compare", "metric": "mri_acr:center_frequency_hz"})
        pins = dashprefs.load(_user(env, "tech"))["views"][0]["pinned"]
        assert [p.get("metric") for p in pins] == ["water_hu", "noise_sd", "mri_acr:center_frequency_hz"]
        page = c.get("/")
        assert 'data-metric="water_hu"' in page.text and 'data-compare="mri_acr:center_frequency_hz"' in page.text
        assert "/static/dash.js" in page.text
        c.post("/dashboard/pins/0/2", data={"action": "up"})
        c.post("/dashboard/pins/0/0", data={"action": "remove"})
        pins = dashprefs.load(_user(env, "tech"))["views"][0]["pinned"]
        assert [p.get("metric") for p in pins] == ["mri_acr:center_frequency_hz", "noise_sd"]
        assert c.post("/dashboard/pin", data={"scanner": "ct1", "protocol": "ct_daily_water", "metric": "nope"}).status_code == 404
        assert c.post("/dashboard/pin", data={"pick": "x|y|z", "back": "//evil"}).status_code == 404
        # off-site redirects are refused
        r = c.post("/dashboard/pin", data={"pick": "ct1|ct_daily_water|noise_sd", "back": "//evil.example"},
                   follow_redirects=False)
        assert r.headers["location"].startswith("/dashboard/customize")


def test_bad_saved_prefs_fall_back_to_role_default(env):
    with client(env, "doc", "physician") as c:
        with env[1]() as db:
            db.query(User).filter_by(username="doc").one().prefs = {"views": [{"panels": [["bogus", True]], "days": 7}],
                                                                    "active": 9}
            db.commit()
        assert c.get("/").status_code == 200
        assert c.get("/dashboard/customize").status_code == 200
        v = dashprefs.load(_user(env, "doc"))["views"][0]
        assert v["days"] == 90 and not dashprefs.visible(v)


def test_signoff_period_defaults_by_role(env):
    from qcapp import records
    cfg = env[0]
    assert records.signoff_period(cfg, "physicist") == "survey"   # survey-date year (calendar year if no date)
    assert records.signoff_period(cfg, "physician") == "quarter"
    assert records.signoff_period(cfg, "tech") == "month"
    s, e = records.last_completed("year", datetime(2026, 12, 19).date())
    assert (s.year, e.year) == (2025, 2026)
    with client(env, "phys", "physicist") as c:
        page = c.get("/").text
        from datetime import date
        assert "sign-off of the last survey year" in page and f"({date.today().year - 1})" in page and "period=survey" in page
        r = c.get("/reviews/ct1")
        assert r.status_code == 200 and "Sign this survey year" in r.text
        assert "font-weight:700\">survey year" in c.get("/reviews").text
    with client(env, "tt", "tech") as c:
        assert "font-weight:700\">month" in c.get("/reviews").text


def test_physician_signoff_only_for_mammo(env):
    from qcapp import records
    cfg = env[0]
    assert records.signer_needed(cfg, cfg.scanners["mg1"], "physician")
    assert not records.signer_needed(cfg, cfg.scanners["ct1"], "physician")
    assert records.signer_needed(cfg, cfg.scanners["ct1"], "physicist")
    with client(env, "doc", "physician") as c:
        page = c.get("/").text
        assert 'href="/reviews/mg1' in page and 'href="/reviews/ct1' not in page
        assert "not required for this machine" in c.get("/reviews/ct1").text
        assert "not required for this machine" not in c.get("/reviews/mg1").text


def test_build_your_own_tiles(env, tmp_path):
    from qcapp.web import tiles
    cfg, Session, pipe = env
    d = tmp_path / "in"
    d.mkdir()
    _ct(d, "WATER PHANTOM")
    pipe.process_folder(d)
    with client(env, "phys", "physicist") as c:
        page = c.get("/dashboard/customize")
        assert "Build a tile" in page.text and "Histogram" in page.text
        for kind, extra in [("results", {"status": "all"}), ("pass_rate", {}), ("overdue", {}), ("unreviewed", {}),
                            ("open_faults", {}), ("latest", {"metric": "ct_water:water_hu"}), ("status_bar", {}),
                            ("status_mix", {}), ("pass_rate_trend", {}), ("measurement_trend", {"metric": "ct_water:water_hu"}),
                            ("histogram", {"metric": "ct_water:water_hu"}), ("compliance", {}), ("fix_time", {})]:
            r = c.post("/dashboard/tiles/new", data={"view": "0", "kind": kind, "days": "30", "t_scanners": ["ct1"], **extra},
                       follow_redirects=False)
            assert r.status_code == 303, (kind, r.text)
        assert c.post("/dashboard/tiles/new", data={"kind": "histogram"}).status_code == 400   # needs a measurement
        page = c.get("/").text
        assert "My tiles" in page and page.count("data-tile=") == 7 and "/static/tiles.js" in page
        assert "could not be drawn" not in page
        assert '"x": "Date acquired"' in page or "Date acquired" in page
        c.post("/dashboard/tiles/0/0", data={"action": "size"})
        c.post("/dashboard/tiles/0/0", data={"action": "remove"})
        v = dashprefs.load(_user(env, "phys"))["views"][0]
        assert len(v["tiles"]) == 12 and v["tiles"][0]["kind"] == "pass_rate"
    # chart data carries axis titles and a link for every bar/point
    with Session() as db:
        t = tiles.clean({"kind": "measurement_trend", "metric": "ct_water:water_hu", "scanners": ["ct1"]}, cfg)
        res = tiles.compute(db, cfg, t, dashprefs.new_view("physicist"), now_local(), dashprefs.in_view)
        ds = res["chart"]["datasets"][0]
        assert res["chart"]["x"] == "Date acquired" and "HU" in res["chart"]["y"]
        assert len(ds["points"]) == len(ds["links"]) >= 1 and ds["links"][0].startswith("/sessions/")
