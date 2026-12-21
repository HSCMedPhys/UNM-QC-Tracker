from datetime import datetime

import pytest

from qcapp import synthetic as syn
from qcapp.analysis import AnalysisError, ct_water, mammo_acr, mri_acr

NOW = datetime(2026, 12, 1, 7, 30)


@pytest.mark.parametrize("hu", [-6.0, 0.0, 5.0])
def test_ct_water_number(hu):
    r = ct_water.analyze({"main": syn.ct_water(NOW, water_hu=hu, noise=4.0)}, {})
    assert r.metrics["water_hu"] == pytest.approx(hu, abs=0.6)
    assert r.metrics["noise_sd"] == pytest.approx(4.0, rel=0.1)
    assert r.metrics["phantom_diameter_mm"] == pytest.approx(200, abs=1)


def test_ct_uniformity_detects_cupping():
    flat = ct_water.analyze({"main": syn.ct_water(NOW, edge_offset=0, noise=2)}, {})
    cupped = ct_water.analyze({"main": syn.ct_water(NOW, edge_offset=10, noise=2)}, {})
    assert flat.metrics["uniformity_max"] < 1.5
    # edge ROIs sit at ~80 % of the water radius -> ~6 HU expected
    assert 4.5 < cupped.metrics["uniformity_max"] < 8
    assert cupped.metrics["artifact_index"] > flat.metrics["artifact_index"]


def test_ct_rejects_blank_image():
    ds = syn.ct_water(NOW, diameter_mm=40, n_slices=1)
    with pytest.raises(AnalysisError):
        ct_water.analyze({"main": ds}, {})


def test_mri_geometry_and_uniformity():
    r = mri_acr.analyze({"axial": syn.mr_acr(NOW, nonuniformity=0.04)}, {})
    for k in ("diameter_h_mm", "diameter_v_mm", "diameter_d1_mm", "diameter_d2_mm"):
        assert r.metrics[k] == pytest.approx(190, abs=0.6)
    # +-4 % gradient sampled over the 195 cm^2 ROI -> PIU ~ 96.9
    assert r.metrics["piu_percent"] == pytest.approx(96.9, abs=0.6)
    assert r.metrics["ghosting_ratio"] < 0.005
    assert r.metrics["center_frequency_hz"] == pytest.approx(63876500)


def test_mri_geometry_detects_wrong_size():
    r = mri_acr.analyze({"axial": syn.mr_acr(NOW, diameter_mm=186)}, {})
    assert r.metrics["diameter_h_mm"] == pytest.approx(186, abs=0.6)


def test_mri_ghosting_detected():
    r = mri_acr.analyze({"axial": syn.mr_acr(NOW, ghost=0.05)}, {})
    assert r.metrics["ghosting_ratio"] > 0.025


def test_mri_piu_drops_with_nonuniformity():
    good = mri_acr.analyze({"axial": syn.mr_acr(NOW, nonuniformity=0.02)}, {})
    bad = mri_acr.analyze({"axial": syn.mr_acr(NOW, nonuniformity=0.15)}, {})
    assert good.metrics["piu_percent"] > 97
    assert bad.metrics["piu_percent"] < 90


def test_mammo_snr_cnr():
    r = mammo_acr.analyze({"phantom": syn.mammo_acr(NOW, background=2000, disk_contrast=0.05, noise=25)}, {"disk_diameter_mm": 10})
    assert r.metrics["snr"] == pytest.approx(80, rel=0.08)
    assert r.metrics["cnr"] == pytest.approx(4.0, rel=0.1)
    assert r.metrics["agd_mgy"] == pytest.approx(1.5)
    assert r.metrics["kvp"] == 29
    disk = r.rois[0]
    assert abs(disk.row - 600) < 5 and abs(disk.col - 500) < 5


def test_mammo_cnr_tracks_contrast():
    low = mammo_acr.analyze({"phantom": syn.mammo_acr(NOW, disk_contrast=0.03)}, {"disk_diameter_mm": 10})
    high = mammo_acr.analyze({"phantom": syn.mammo_acr(NOW, disk_contrast=0.06)}, {"disk_diameter_mm": 10})
    assert high.metrics["cnr"] == pytest.approx(2 * low.metrics["cnr"], rel=0.15)


def test_mri_spatial_resolution_sharp_vs_blurred():
    sharp = mri_acr.analyze({"axial": syn.mr_acr(NOW, psf_mm=0.0, centre_offset_mm=(0.5, 0.5, 0))}, {})
    assert sharp.metrics["resolution_ul_mm"] <= 1.0
    assert sharp.metrics["resolution_lr_mm"] <= 1.0
    blurred = mri_acr.analyze({"axial": syn.mr_acr(NOW, psf_mm=0.9)}, {})
    assert blurred.metrics["resolution_ul_mm"] > 1.1
    assert blurred.metrics["resolution_lr_mm"] > 1.1


def test_mri_transmit_gain_from_ge_header():
    r = mri_acr.analyze({"axial": syn.mr_acr(NOW, transmit_gain=137)}, {})
    assert r.metrics["transmit_gain"] == 137
    r = mri_acr.analyze({"axial": syn.mr_acr(NOW)}, {})
    assert r.metrics["transmit_gain"] is None
    assert any("Transmit gain" in n for n in r.notes)


def test_mri_localizer_length_and_table_position():
    loc = syn.mr_localizer(NOW, si_offset_mm=4.0, ap_offset_mm=-3.0)
    r = mri_acr.analyze({"axial": syn.mr_acr(NOW, centre_offset_mm=(2.5, 0, 0)), "localizer": loc}, {})
    assert r.metrics["localizer_length_mm"] == pytest.approx(148, abs=0.6)
    assert r.metrics["table_si_offset_mm"] == pytest.approx(4.0, abs=0.6)
    assert r.metrics["table_ap_offset_mm"] == pytest.approx(-3.0, abs=0.6)
    assert r.metrics["table_rl_offset_mm"] == pytest.approx(2.5, abs=0.6)
    assert len(r.panels()) == 4


def test_mri_without_localizer_still_analyses():
    r = mri_acr.analyze({"axial": syn.mr_acr(NOW)}, {})
    assert "table_si_offset_mm" not in r.metrics
    assert any("localizer" in n for n in r.notes)


def test_mammo_flat_clean_image():
    r = mammo_acr.analyze({"flat": syn.mammo_flat(NOW)}, {})
    m = r.metrics
    assert m["flat_artifact_count"] == 0 and m["flat_line_artifact_count"] == 0 and m["flat_bad_pixels"] == 0
    assert m["flat_snr"] == pytest.approx(100, rel=0.08)
    assert m["flat_snr_deviation_percent"] < 10
    assert m["snr"] is None if "snr" in m else True


def test_mammo_flat_finds_artifacts():
    r = mammo_acr.analyze({"flat": syn.mammo_flat(NOW, dust=True, line=True, bad_pixels=3)}, {})
    m = r.metrics
    assert m["flat_artifact_count"] == 1
    assert m["flat_artifact_max_percent"] == pytest.approx(3.0, abs=0.6)
    assert m["flat_line_artifact_count"] == 1
    assert m["flat_line_artifact_percent"] == pytest.approx(0.6, abs=0.15)
    assert m["flat_bad_pixels"] == 3


def test_mammo_phantom_and_flat_together():
    r = mammo_acr.analyze({"phantom": syn.mammo_acr(NOW), "flat": syn.mammo_flat(NOW)}, {"disk_diameter_mm": 10})
    assert r.metrics["cnr"] > 3 and r.metrics["flat_snr"] > 50
    assert len(r.panels()) == 2 and not any("received" in n or "flat-field:" in n for n in r.notes)


@pytest.mark.parametrize("phantom,fov,diam,length,smallest", [
    ("large", 250, 190, 148, 1.0), ("medium", 220, 165, 134, 1.0), ("small", 120, 100, 100, 0.8)])
def test_mri_all_acr_phantom_sizes(phantom, fov, diam, length, smallest):
    ax = syn.mr_acr(NOW, phantom=phantom, fov_mm=fov, psf_mm=0.0, nonuniformity=0.04,
                    centre_offset_mm=(0.5, 0.5, 0))
    loc = syn.mr_localizer(NOW, length_mm=length, diameter_mm=diam)
    r = mri_acr.analyze({"axial": ax, "localizer": loc}, {"phantom": phantom})
    m = r.metrics
    for k in ("diameter_h_mm", "diameter_v_mm", "diameter_d1_mm", "diameter_d2_mm"):
        assert m[k] == pytest.approx(diam, abs=0.6)
    assert m["localizer_length_mm"] == pytest.approx(length, abs=0.6)
    assert 95 < m["piu_percent"] < 98.5
    assert m["resolution_ul_mm"] <= smallest and m["resolution_lr_mm"] <= smallest
    assert not any("slices" in n for n in r.notes)
    blurred = mri_acr.analyze({"axial": syn.mr_acr(NOW, phantom=phantom, fov_mm=fov, psf_mm=0.9)},
                              {"phantom": phantom})
    assert blurred.metrics["resolution_ul_mm"] > smallest


def test_mri_wrong_phantom_size_is_flagged():
    with pytest.raises(AnalysisError, match="medium phantom"):
        mri_acr.analyze({"axial": syn.mr_acr(NOW, phantom="medium", fov_mm=220)}, {"phantom": "large"})
