"""ACR CT / Catphan, NM flood uniformity and DR flat-field analyses."""
from datetime import datetime

import pytest

from qcapp import synthetic as syn
from qcapp.analysis import AnalysisError, ct_phantom, dx_flat, nm_flood
from qcapp.db import QCSession

NOW = datetime(2026, 12, 1, 8, 0)


def test_acr_ct_phantom():
    r = ct_phantom.analyze({"main": syn.ct_acr(NOW)}, {"phantom": "acr"})
    m = r.metrics
    assert abs(m["water_hu"]) < 1.5 and abs(m["air_hu"] + 1000) < 3
    assert abs(m["poly_hu"] + 95) < 3 and abs(m["acrylic_hu"] - 120) < 3 and abs(m["bone_hu"] - 955) < 3
    assert abs(m["noise_sd"] - 5) < 0.5 and m["uniformity_max"] < 2
    assert 0.8 < m["cnr"] < 1.8                      # 6 HU rod / 5 HU noise
    assert abs(m["phantom_diameter_mm"] - 200) < 1.5 and m["ctdivol"] == 14
    assert len(r.panels()) == 3


def test_acr_ct_detects_bone_drift_and_cupping():
    m = ct_phantom.analyze({"main": syn.ct_acr(NOW, bone_hu=820, edge_offset=10)}, {"phantom": "acr"}).metrics
    assert abs(m["bone_hu"] - 820) < 3
    assert m["uniformity_max"] > 5


@pytest.mark.parametrize("model", ["catphan504", "catphan600"])
def test_catphan(model):
    m = ct_phantom.analyze({"main": syn.catphan(NOW, model=model)}, {"phantom": model}).metrics
    for k, v in {"air": -1000, "pmp": -200, "ldpe": -100, "polystyrene": -35, "acrylic": 120, "delrin": 340,
                 "teflon": 990}.items():
        assert abs(m[f"{k}_hu"] - v) < 3, k
    assert abs(m["phantom_diameter_mm"] - 150) < 1.5
    assert m["cnr"] > 1.5


def test_wrong_ct_phantom_is_an_error():
    with pytest.raises(AnalysisError):
        ct_phantom.analyze({"main": syn.ct_water(NOW)}, {"phantom": "acr"})


def test_nm_flood_uniformity():
    good = nm_flood.analyze({"main": syn.nm_flood(NOW, counts_per_pixel=2000)}, {}).metrics
    assert good["iu_cfov"] < 2.0 and good["du_cfov"] < 2.0
    bad = nm_flood.analyze({"main": syn.nm_flood(NOW, counts_per_pixel=2000, hot_spot=0.15)}, {})
    assert bad.metrics["iu_ufov"] > 6 and "Head 1" in bad.notes[0]
    assert len(bad.panels()) == 2


def test_dx_flat():
    clean = dx_flat.analyze({"main": syn.dx_flat(NOW)}, {}).metrics
    dusty = dx_flat.analyze({"main": syn.dx_flat(NOW, dust=True)}, {}).metrics
    assert clean["artifact_count"] == 0 and dusty["artifact_count"] >= 1
    assert clean["exposure_index"] == 400


def test_pipeline_routes_new_modalities(env, tmp_path):
    cfg, Session, pipe = env
    folder = tmp_path / "in"
    syn.write(syn.ct_acr(NOW, station="CT2") + syn.catphan(NOW, station="CT2", series_desc="Catphan 600")
              + syn.nm_flood(NOW, station="NM1") + syn.dx_flat(NOW, station="DR1"), folder)
    ids = pipe.process_folder(folder, source="upload", move=False)
    with Session() as db:
        got = {(s.scanner_id, s.protocol_id): s.status for s in (db.get(QCSession, i) for i in ids)}
    assert set(got) == {("ct2", "ct_acr_phantom"), ("ct2", "ct_catphan"), ("nm1", "nm_flood_daily"),
                        ("dr1", "dx_flat_weekly")}
    assert "error" not in got.values(), got
