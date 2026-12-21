"""Audit recommendations: context limits (3 T / low field / processed), one-sided baselines, validation workflow,
ACR water insert set from the browser, limits from acceptance data, mammography monitor test."""
from datetime import datetime, timedelta

import yaml

from qcapp import synthetic as syn
from qcapp.config import MetricDef
from qcapp.db import Baseline, Measurement, ParamOverride, QCSession, ToleranceOverride, ValidationRecord, now_local
from qcapp.scoring import contexts, effective, score
from tests.conftest import ROOT
from tests.helpers import client

NOW = datetime(2026, 12, 1, 8, 0)


def test_field_strength_and_processed_contexts():
    assert contexts({"MagneticFieldStrength": 3.0}) == ["3t"]
    assert contexts({"MagneticFieldStrength": "1.5"}) == []
    assert contexts({"MagneticFieldStrength": 1.0}) == ["low_field"]
    assert contexts({"PresentationIntentType": "FOR PRESENTATION"}) == ["processed"]
    piu = MetricDef(key="piu", label="PIU", warn_low=87.5, fail_low=85, when={"3t": {"warn_low": 82, "fail_low": 80}})
    assert score(piu, 81)[0] == "fail"
    m3, c = effective(piu, ["3t"])
    assert c == "3t" and score(m3, 81)[0] == "warn" and score(m3, 79)[0] == "fail"
    assert piu.fail_low == 85   # the original is untouched


def test_one_sided_baseline_and_absolute_cap_without_baseline():
    iu = MetricDef(key="iu", label="IU", baseline={"warn": 1.0, "fail": 2.0, "side": "high"}, fail_high=6.0)
    assert score(iu, 1.0, baseline=3.0)[0] == "pass"     # better than baseline is fine
    assert score(iu, 4.5, baseline=3.0)[0] == "warn"
    assert score(iu, 5.5, baseline=3.0)[0] == "fail"
    assert score(iu, 7.0)[0] == "fail"                    # cap applies before a baseline exists
    assert score(iu, 3.0)[0] == "info"


def test_config_uses_contexts_and_mammo_monitor_test():
    raw = yaml.safe_load((ROOT / "config" / "qc_config.example.yaml").read_text())
    m = raw["protocols"]["mr_weekly_acr"]["metrics"]
    assert m["low_contrast_spokes"]["when"]["3t"]["fail_low"] == 37
    assert m["piu_percent"]["when"]["3t"]["fail_low"] == 80
    assert raw["protocols"]["mg_weekly_acr"]["metrics"]["snr"]["when"]["processed"]["baseline"]["side"] == "low"
    assert raw["protocols"]["nm_flood_daily"]["metrics"]["iu_ufov"]["baseline"]["side"] == "high"
    bt = yaml.safe_load((ROOT / "config" / "builtin_tests.yaml").read_text())
    lmax = [i for i in bt["display_weekly_mammo"]["items"] if i["key"] == "lmax"][0]
    assert lmax["warn_low"] == 420


def test_processed_mammo_scored_against_baseline(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.mammo_acr(NOW) + syn.mammo_flat(NOW), tmp_path / "mg")
    [sid] = pipe.process_folder(tmp_path / "mg")
    with Session() as db:
        s = db.get(QCSession, sid)
        snr = [m for m in s.measurements if m.metric_key == "snr"][0]
        assert "processed image" in snr.tolerance_text
        assert snr.status == "info"           # no baseline yet: tracked, not judged against the raw-image limit
        assert "Scored with processed image" in (s.error or "")


def _image_session(Session, scanner="ct1", protocol="ct_daily_water", metric="water_hu", value=0.8):
    with Session() as db:
        s = QCSession(scanner_id=scanner, protocol_id=protocol, group_key=f"v{value}{now_local()}",
                      acquired_at=now_local() - timedelta(hours=1), status="pass")
        s.measurements.append(Measurement(metric_key=metric, value=value, status="pass"))
        db.add(s)
        db.commit()
        return s.id


def test_validation_workflow(env):
    cfg, Session, pipe = env
    c = client(env, "phys", role="physicist")
    sid = _image_session(Session)
    page = c.get(f"/sessions/{sid}").text
    assert "not been validated on this scanner" in page and "Save comparison" in page
    assert c.post("/validation/ct1/ct_daily_water/sign", data={"statement": "Too early to sign"}).status_code == 400
    r = c.post(f"/sessions/{sid}/validate", data={"v_water_hu": "0.6", "overlay_ok": "1", "note": "ImageJ"},
               follow_redirects=False)
    assert r.status_code == 303
    detail = c.get("/validation/ct1/ct_daily_water").text
    assert "0.6" in detail and "overlay placement checked" in detail
    assert c.post("/validation/ct1/ct_daily_water/sign",
                  data={"statement": "Compared with ImageJ ROIs; agrees within limits."},
                  follow_redirects=False).status_code == 303
    with Session() as db:
        kinds = sorted(r.kind for r in db.query(ValidationRecord).all())
    assert kinds == ["overlay", "signoff", "value"]
    assert "not been validated on this scanner" not in c.get(f"/sessions/{sid}").text
    assert "validated" in c.get("/validation").text
    tech = client(env, "tt", role="tech")
    assert tech.post(f"/sessions/{sid}/validate", data={"v_water_hu": "1"}).status_code == 403


def test_water_insert_set_from_browser(env, tmp_path):
    cfg, Session, pipe = env
    syn.write(syn.ct_acr(NOW), tmp_path / "acr")
    [sid] = pipe.process_folder(tmp_path / "acr")
    with Session() as db:
        assert "surrogate" in (db.get(QCSession, sid).error or "")
    c = client(env, "phys", role="physicist")
    assert c.post(f"/sessions/{sid}/water-insert", data={"down_mm": "0", "right_mm": "0"},
                  follow_redirects=False).status_code == 303
    assert cfg.protocols["ct_acr_phantom"].params["acr_water_insert_mm"] == [0.0, 0.0]
    with Session() as db:
        assert db.query(ParamOverride).count() == 1
        assert "surrogate" not in (db.get(QCSession, sid).error or "")


def test_limits_from_acceptance_data(env):
    cfg, Session, pipe = env
    c = client(env, "phys", role="physicist")
    with Session() as db:
        for i in range(12):
            s = QCSession(scanner_id="ct2", protocol_id="ct_catphan", group_key=f"c{i}",
                          acquired_at=NOW - timedelta(days=30 - i), status="pass")
            s.measurements.append(Measurement(metric_key="delrin_hu", value=345 + (i % 3), status="pass"))
            s.measurements.append(Measurement(metric_key="noise_sd", value=4.0 + 0.05 * (i % 4), status="info"))
            db.add(s)
        db.commit()
    page = c.get("/limits-suggest/ct2/ct_catphan").text
    assert "Delrin" in page and "mean ± 3 SD" in page
    r = c.post("/limits-suggest/ct2/ct_catphan", data={"apply": ["delrin_hu", "noise_sd"], "reason": "acceptance 2026",
                                                       "n": "20"}, follow_redirects=False)
    assert r.status_code == 303
    m = cfg.protocols["ct_catphan"].metrics["delrin_hu"]
    assert abs(m.nominal - 346) < 0.5 and m.fail < 40
    with Session() as db:
        assert db.query(ToleranceOverride).filter_by(metric_key="delrin_hu").count() == 1
        b = db.query(Baseline).filter_by(scanner_id="ct2", metric_key="noise_sd").one()
        assert abs(b.value - 4.07) < 0.05


def test_mammo_reading_station_gets_420_test(env):
    cfg, Session, pipe = env
    c = client(env)
    r = c.post("/equipment/new", data={"name": "Breast center reading station", "modality": "DISPLAY",
                                       "site": "Main Hospital"}, follow_redirects=False)
    eid = r.headers["location"].rsplit("/", 1)[1]
    assert set(cfg.scanners[eid].protocols) == {"display_daily", "display_weekly_mammo"}
