"""Fixes from the physics audit: NEMA edge rule, PET decay reference, ACR limits, missing results, SPC, forecasts,
operating days, physicist exceptions and missed-QC notices, role dashboards."""
from datetime import datetime, timedelta

import pytest
import yaml

from qcapp import insight, mailer, notices, records, spc, synthetic as syn
from qcapp.analysis import AnalysisError, nm_flood, pet_uniform
from qcapp.config import MetricDef
from qcapp.db import Equipment, Measurement, QCSession, now_local
from qcapp.pipeline import Pipeline
from tests.conftest import ROOT
from tests.helpers import client

NOW = datetime(2026, 12, 1, 8, 0)


def test_nema_cold_interior_defect_is_not_dropped():
    """A cold spot below 75 % of the CFOV mean inside the field (failed PMT) must raise IU, not vanish."""
    good = nm_flood.analyze({"main": syn.nm_flood(NOW, counts_per_pixel=3000, heads=1)}, {}).metrics
    cold = nm_flood.analyze({"main": syn.nm_flood(NOW, counts_per_pixel=3000, heads=1, hot_spot=-0.6)}, {}).metrics
    assert good["iu_ufov"] < 3
    assert cold["iu_ufov"] > 20


def test_nema_noise_floor_and_low_count_note():
    r = nm_flood.analyze({"main": syn.nm_flood(NOW, counts_per_pixel=300, heads=1)}, {})
    assert r.metrics["iu_noise_floor"] > 1.0
    assert any("NEMA" in n and "baseline" in n for n in r.notes)


def _pet(**kw):
    return syn.pet_uniform(NOW, **kw)


def test_pet_decay_follows_decay_correction_header():
    start = pet_uniform.analyze({"main": _pet()}, {}).metrics["suv_mean"]
    assert start == pytest.approx(1.0, abs=0.03)
    ds = _pet()
    for d in ds:
        d.DecayCorrection = "ADMIN"   # values already refer to the dose time: no further decay
    admin = pet_uniform.analyze({"main": ds}, {}).metrics["suv_mean"]
    assert admin == pytest.approx(0.5 ** (60 / 109.77), abs=0.03)


def test_pet_uses_start_datetime_and_refuses_counts():
    ds = _pet()
    for d in ds:
        rp = d.RadiopharmaceuticalInformationSequence[0]
        t = (NOW - timedelta(days=1, minutes=60)).strftime("%Y%m%d%H%M%S")
        rp.RadiopharmaceuticalStartDateTime = t
    assert pet_uniform.analyze({"main": ds}, {}).metrics["suv_mean"] > 100   # a day of 18F decay is honoured
    ds = _pet()
    for d in ds:
        d.Units = "CNTS"
    with pytest.raises(AnalysisError):
        pet_uniform.analyze({"main": ds}, {})


def test_default_limits_match_acr():
    raw = yaml.safe_load((ROOT / "config" / "qc_config.example.yaml").read_text())
    p = raw["protocols"]
    assert p["mr_weekly_acr"]["metrics"]["low_contrast_spokes"]["fail_low"] == 30
    assert p["mr_weekly_acr_medium"]["metrics"]["low_contrast_spokes"]["fail_low"] == 30
    assert p["mr_weekly_acr_small"]["metrics"]["low_contrast_spokes"]["fail_low"] == 9
    assert p["mr_weekly_acr_medium"]["metrics"]["piu_percent"]["fail_low"] == 90
    assert p["mr_weekly_acr"]["metrics"]["diameter_h_mm"]["fail"] == 3
    assert p["mr_weekly_acr_small"]["metrics"]["diameter_h_mm"]["fail"] == 2
    assert p["mg_weekly_acr"]["metrics"]["agd_mgy"]["fail_high"] == 3.0
    ct = p["ct_acr_phantom"]["metrics"]
    assert (ct["water_hu"]["fail_low"], ct["water_hu"]["fail_high"]) == (-7, 7)
    assert ct["uniformity_max"]["fail_high"] == 7 and ct["cnr"]["fail_low"] == 1.0


def test_unmeasured_automated_metric_is_a_warning(env):
    cfg, Session, pipe = env
    p = cfg.protocols["ct_daily_water"]
    s = QCSession(scanner_id="ct1", protocol_id=p.id, group_key="x", status="pass")
    s.measurements = [Measurement(metric_key="water_hu", value=None, status="missing"),
                      Measurement(metric_key="noise_sd", value=4.0, status="pass"),
                      Measurement(metric_key="kvp", value=None, status="info")]
    Pipeline._flag_unmeasured(p, s)
    assert s.status == "warn" and "Water CT number" in s.error


def test_spc_sd_floor_and_ordinal_metrics(env):
    cfg, Session, pipe = env
    m = MetricDef(key="d", label="d", nominal=200, warn=3, fail=5)
    assert spc.sd_floor(m, 200) == pytest.approx(0.25)
    with Session() as db:
        for i in range(12):
            s = QCSession(scanner_id="ct1", protocol_id="ct_daily_water", group_key=f"g{i}",
                          acquired_at=NOW - timedelta(days=12 - i), status="pass")
            s.measurements.append(Measurement(metric_key="phantom_diameter_mm", value=200.0, status="pass"))
            db.add(s)
        db.commit()
        lim = spc.limits(db, "ct1", "ct_daily_water", "phantom_diameter_mm",
                         mdef=cfg.protocols["ct_daily_water"].metrics["phantom_diameter_mm"])
        assert lim and lim["sd"] == pytest.approx(0.25)
        assert spc.recent_signals(db, cfg, "ct1", NOW - timedelta(days=30)) == []


def test_forecast_flags_a_drift_before_it_fails():
    m = MetricDef(key="w", label="Water", nominal=0, warn=4, fail=7)
    pts = [(NOW - timedelta(days=9 - i), 0.3 * i + (0.05 if i % 2 else -0.05)) for i in range(10)]
    f = insight.forecast_metric(pts, m)
    assert f and f["level"] == "warn" and 2 < f["days"] < 6
    flat = [(NOW - timedelta(days=9 - i), (0.6 if i % 2 else -0.6)) for i in range(10)]
    assert insight.forecast_metric(flat, m) is None


def test_daily_due_status_respects_operating_days():
    class P:
        frequency, interval_days = "daily", 1
    fri = datetime(2026, 12, 18, 8)     # Friday
    sun, mon = fri + timedelta(days=2), fri + timedelta(days=3)
    wk = ["mon", "tue", "wed", "thu", "fri"]
    assert records.due_status(P, fri, sun, wk) == "done"
    assert records.due_status(P, fri, mon, wk) == "due"
    assert records.due_status(P, fri - timedelta(days=1), mon, wk) == "overdue"
    assert records.due_status(P, fri, mon) == "overdue"      # 7-day machine


def test_physics_digest_only_when_needed_and_missed_daily(env):
    cfg, Session, pipe = env
    cfg.alerts["email"] = {**(cfg.alerts.get("email") or {}), "physics": ["physics@x.local"],
                           "managers": ["mgr@x.local"]}
    now = now_local().replace(hour=11)
    if now.weekday() >= 5:
        now -= timedelta(days=now.weekday() - 4)
    mailer.SENT.clear()
    with Session() as db:
        e = db.get(Equipment, "ct1")
        e.contact_email = "ct-lead@x.local"
        db.add(QCSession(scanner_id="ct1", protocol_id="ct_daily_water", group_key="f", acquired_at=now - timedelta(hours=2),
                         status="fail"))
        db.commit()
        assert notices.physics_digest(db, cfg, now)
        assert not notices.physics_digest(db, cfg, now)          # once a day
        n = notices.missed_daily(db, cfg, now)
        db.commit()
    subjects = [m["Subject"] for m in mailer.SENT]
    assert any("1 to review" in x for x in subjects)
    assert n >= 1
    assert any(m["To"] == "ct-lead@x.local" and "not received" in m["Subject"] for m in mailer.SENT)


def test_role_dashboards(env):
    c = client(env, "phys", role="physicist")
    page = c.get("/").text
    assert "Physics overview" in page and "trending toward a limit" in page and "Awaiting your review" in page
    c2 = client(env, "tt", role="tech")
    page = c2.get("/").text
    assert "Today&#39;s QC" in page and "Today's results" in page
    assert "Awaiting your review" not in page and 'href="/tests"' not in page
