"""Phantom builder: a phantom defined in the browser is found and measured on new scans with no code change."""
import io
import json
from datetime import datetime

import pytest

from qcapp import catalog, synthetic
from qcapp.analysis import REGISTRY, roi_phantom
from qcapp.db import AuditLog, Equipment, PhantomDesign, QCSession
from tests.helpers import client

ROIS = [
    {"key": "bone", "label": "Bone", "shape": "circle", "x": 0, "y": -60, "r": 6, "refine": True},
    {"key": "acrylic", "label": "Acrylic", "shape": "circle", "x": 60, "y": 0, "r": 6, "refine": True},
    {"key": "poly", "label": "Polyethylene", "shape": "circle", "x": 0, "y": 60, "r": 6, "refine": True},
    {"key": "air", "label": "Air", "shape": "circle", "x": -60, "y": 0, "r": 6, "refine": True},
    {"key": "bg", "label": "Background", "shape": "circle", "x": 0, "y": 0, "r": 15},
    {"key": "pin", "label": "Pin", "shape": "circle", "x": 40, "y": 0, "r": 1.5, "refine": True, "search": 3},
    {"key": "top", "label": "Top", "shape": "rect", "x": 0, "y": -85, "w": 10, "h": 10},
    {"key": "bottom", "label": "Bottom", "shape": "rect", "x": 0, "y": 85, "w": 10, "h": 10},
]
MEASURES = [
    {"key": "bone_hu", "label": "Bone insert", "type": "mean", "a": "bone", "units": "HU",
     "limits": {"nominal": 950, "warn": 20, "fail": 40}},
    {"key": "noise", "label": "Noise", "type": "sd", "a": "bg", "limits": {"warn_high": 7, "fail_high": 9}},
    {"key": "acr_cnr", "label": "Acrylic CNR", "type": "cnr", "a": "acrylic", "b": "bg"},
    {"key": "unif", "label": "Uniformity", "type": "max_deviation", "rois": ["top", "bottom"], "b": "bg",
     "limits": {"fail_high": 5}},
    {"key": "span", "label": "Bone-poly distance", "type": "distance", "a": "bone", "b": "poly",
     "limits": {"nominal": 120, "warn": 1, "fail": 2}},
    {"key": "pin_dist", "label": "Pin from centre insert", "type": "distance", "a": "pin", "b": "bg"},
    {"key": "diam", "label": "Diameter", "type": "diameter", "units": "mm"},
]


def _design(**kw):
    d = {"rois": ROIS, "measures": MEASURES, "max_rotation": 10}
    d.update(kw)
    ref = roi_phantom.analyze({"main": synthetic.vendor_phantom(datetime(2026, 12, 1))},
                              {"design": {**d, "max_rotation": 0}})
    d["ref_means"] = ref.extra["means"]
    return d


@pytest.mark.parametrize("kw", [{}, {"shift_mm": (14, -9)}, {"rotation": 7}, {"px": 0.68},
                                {"rotation": -5, "shift_mm": (-10, 6), "px": 0.39}])
def test_finds_and_measures_vendor_phantom(kw):
    design = _design()
    res = roi_phantom.analyze({"main": synthetic.vendor_phantom(datetime(2026, 12, 2), seed=4, **kw)}, {"design": design})
    m = res.metrics
    assert abs(m["bone_hu"] - 950) < 3
    assert 4 < m["noise"] < 6
    assert abs(m["span"] - 120) < 0.6
    assert abs(m["pin_dist"] - 40) < 0.8           # pin found although its ROI is tiny
    assert abs(m["diam"] - 200) < 2
    assert m["unif"] < 2
    assert abs(res.extra["angle"] - kw.get("rotation", 0)) < 0.6


def test_detects_a_real_change():
    design = _design()
    res = roi_phantom.analyze({"main": synthetic.vendor_phantom(datetime(2026, 12, 2), insert_scale=0.9)},
                              {"design": design})
    assert abs(res.metrics["bone_hu"] - 855) < 4      # 10 % lower insert value is measured


def test_image_anchor_and_missing_roi_message():
    d = {"rois": [{"key": "c", "shape": "rect", "x": 0, "y": 0, "w": 30, "h": 30}],
         "measures": [{"key": "mean_c", "type": "mean", "a": "c"}, {"key": "bad", "type": "cnr", "a": "c", "b": "zz"}],
         "anchor": "image"}
    res = roi_phantom.analyze({"main": synthetic.dx_flat(datetime(2026, 12, 2))}, {"design": d})
    assert res.metrics["mean_c"] > 0 and res.metrics["bad"] is None
    assert any("ROI missing" in n for n in res.notes)


def _upload(c, name="Vendor QC phantom", modality="CT"):
    buf = io.BytesIO()
    ds = synthetic.vendor_phantom(datetime(2026, 12, 1), n_slices=1)[0]
    ds.save_as(buf, enforce_file_format=True)
    return c.post("/phantoms/new", data={"name": name, "modality": modality, "frequency": "daily", "anchor": "phantom"},
                  files={"files": ("ref.dcm", buf.getvalue(), "application/dicom")}, follow_redirects=False)


def test_build_in_browser_assign_and_route(env, tmp_path):
    cfg, Session, pipe = env
    with client(env, "physicist", "physicist") as c:
        r = _upload(c)
        assert r.status_code == 303, r.text
        pid = r.headers["location"].rsplit("/", 1)[1]
        assert pid.startswith("ph_vendor_qc_phantom")
        page = c.get(f"/phantoms/{pid}").text
        assert "Place ROIs on the reference" in page and "/static/phantom_builder.js" in page
        assert c.get(f"/phantoms/{pid}/ref.png").status_code == 200
        with Session() as db:
            d = db.get(PhantomDesign, pid)
            assert d.identify == {"SeriesDescription": "^Vendor\\ QC\\ Phantom$"}
            assert abs(d.ref_info["diameter_mm"] - 200) < 2
            assert "PatientName" not in d.ref_info
        # bad input keeps what was typed and says why
        bad = c.post(f"/phantoms/{pid}", data={"name": "Vendor QC phantom", "id_SeriesDescription": "vendor",
                     "rois_json": json.dumps(ROIS), "measures_json": json.dumps([{"key": "x", "type": "cnr", "a": "bone"}])})
        assert "Not saved" in bad.text and "pick ROI B" in bad.text and "acrylic" in bad.text
        form = {"name": "Vendor QC phantom", "modality": "CT", "frequency": "daily", "id_SeriesDescription": "vendor qc",
                "slice": "middle", "anchor": "phantom", "max_rotation": "10", "active": "1",
                "rois_json": json.dumps(ROIS), "measures_json": json.dumps(MEASURES),
                "assign_form": "1", "machines": ["ct1"]}
        r = c.post(f"/phantoms/{pid}", data=form, follow_redirects=False)
        assert r.status_code == 303
        with Session() as db:
            d = db.get(PhantomDesign, pid)
            assert d.version == 2 and len(d.ref_means) == len(ROIS)
            assert pid in db.get(Equipment, "ct1").tests
            assert db.query(AuditLog).filter_by(action="phantom_changed").count() == 1
        assert pid in cfg.scanners["ct1"].protocols and cfg.protocols[pid].analysis == "roi_phantom"
        t = c.get(f"/phantoms/{pid}/test").text
        assert "Bone insert" in t and "pass" in t and c.get(f"/phantoms/{pid}/test.png").status_code == 200
        # equipment page lists it and saving the equipment's checklists keeps it
        assert f'href="/phantoms/{pid}"' in c.get("/equipment/ct1").text
        c.post("/equipment/ct1", data={"tests_form": "1", "active": "1"})
        with Session() as db:
            assert pid in db.get(Equipment, "ct1").tests
        assert "Vendor QC phantom" in c.get("/phantoms").text

    # a new scan from PACS, rotated and shifted, is recognised and measured automatically
    folder = tmp_path / "scan"
    synthetic.write(synthetic.vendor_phantom(datetime(2026, 12, 3, 7), rotation=4, shift_mm=(8, -5),
                                             insert_scale=1.06, seed=9), folder)
    [sid] = pipe.process_folder(folder)
    with Session() as db:
        s = db.get(QCSession, sid)
        vals = {m.metric_key: m for m in s.measurements}
        assert s.protocol_id == pid and s.analysis_version == "roi_phantom/1.1 v2"
        assert vals["bone_hu"].status == "fail"            # 1007 HU vs 950 ± 40
        assert vals["span"].status == "pass" and vals["noise"].status == "pass"
        assert s.status == "fail" and "rotated +4.0" in (s.error or "")
        assert s.overlay_file

    with client(env, "physicist", "physicist") as c:
        assert "Bone insert" in c.get(f"/phantoms/{pid}/test?session={sid}").text
        assert c.post(f"/phantoms/{pid}/delete").status_code == 400     # has results: retire instead


def test_builder_needs_physics_and_validates(env):
    with client(env, "tech", "tech") as c:
        assert c.get("/phantoms").status_code == 403
    rois, errs = __import__("qcapp.web.phantoms", fromlist=["x"]).clean_rois(
        [{"key": "Bad Key"}, {"key": "a", "r": "abc"}, {"key": "b", "r": 1000}])
    assert len(errs) == 3
    assert "roi_phantom" in REGISTRY


def test_design_protocol_limits():
    d = PhantomDesign(id="ph_x", name="X", modality="DX", frequency="weekly", identify={"SeriesDescription": "flat"},
                      rois=[], measures=[{"key": "m", "label": "M", "type": "mean", "a": "a",
                                          "limits": {"warn_low": 100, "fail_low": 50}}], version=3)
    p = catalog.design_protocol(d)
    assert p.images == {"main": {"Modality": "^(DX|CR)$"}} and p.metrics["m"].fail_low == 50
    assert p.params["design"]["version"] == 3
