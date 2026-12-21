"""Phantom-builder tools beyond ROIs, checked against synthetic images with known answers."""
import io
import json
import math
from datetime import datetime

import numpy as np
import pytest

from qcapp import synthetic as S
from qcapp.analysis import phantom_tools, roi_phantom
from qcapp.db import PhantomDesign, QCSession
from qcapp.web.phantoms import clean_measures, clean_tools
from tests.helpers import client

F = S.FEATURE
PINS = {"key": "geo", "type": "geometry", "points": [{"key": k, "x": v[0], "y": v[1], "search": 4} for k, v in F["pins"].items()],
        "distances": ["a-b", "a-c"], "angles": ["b-a-c"], "diameters": [0, 90]}
TOOLS = [
    {"key": "thk", "type": "profile", "x1": -40, "y1": -55, "x2": 40, "y2": -55, "x3": -40, "y3": -45, "x4": 40, "y4": -45,
     "width": 2, "factor": 0.1},
    {"key": "mtf", "type": "mtf", "mode": "edge", "x": 35, "y": 0, "w": 12, "h": 20},
    {"key": "res", "type": "bars", "threshold": 0.2,
     "groups": [{"x": x, "y": y, "w": 8, "h": 8, "value": f, "orient": "x"} for x, y, f in F["bars"]]},
    {"key": "lcd", "type": "lcd", "method": "rose", "threshold": 5, "objects": [{"x": x, "y": y, "r": 3} for x, y, _ in F["lcd"]]},
    PINS,
]


def run(tools=TOOLS, **kw):
    res = roi_phantom.analyze({"main": S.feature_phantom(datetime(2026, 12, 1), **kw)},
                              {"design": {"rois": [], "tools": tools, "measures": [], "max_rotation": 10}})
    return res.extra["tools"], res


def expected_mtf(level, sigma=0.25, px=0.25):
    f = np.linspace(0, 3, 30001)
    m = np.exp(-2 * math.pi ** 2 * sigma ** 2 * f ** 2) * np.abs(np.sinc(f * px))
    return f[np.argmax(m < level)]


@pytest.mark.parametrize("kw", [{}, {"rotation": 4, "shift_mm": (6, -4)}, {"rotation": -3, "seed": 2}])
def test_tools_known_answers(kw):
    out, res = run(slice_mm=5.0, slice2_mm=6.0, **kw)
    t = out["thk"]
    assert abs(t["fwhm_a"] - 5.0) < 0.15 and abs(t["fwhm_b"] - 6.0) < 0.15
    assert abs(t["fwhm"] - 2 * 5 * 6 / 11) < 0.15                    # crossed-ramp combination
    m = out["mtf"]
    assert abs(m["mtf50"] / expected_mtf(0.5) - 1) < 0.08
    assert abs(m["mtf10"] / expected_mtf(0.1) - 1) < 0.08
    assert out["lcd"]["seen"] == 4 and out["lcd"]["o5"] < 5 < out["lcd"]["o4"]
    g = out["geo"]
    assert abs(g["a_b"] - 60) < 0.3 and abs(g["a_c"] - 40) < 0.3 and abs(g["ang_b_a_c"] - 90) < 0.5
    assert abs(g["d0"] - 180) < 0.6 and abs(g["d90"] - 180) < 0.6
    assert abs(res.extra["angle"] - kw.get("rotation", 0)) < 0.3      # pins correct the rotation


def test_bars_find_the_limit():
    sharp, _ = run(tools=TOOLS[2:3] + [PINS])
    blurred, _ = run(tools=TOOLS[2:3] + [PINS], blur_mm=0.4)
    assert sharp["res"]["resolved"] == 1.0 and sharp["res"]["g4"] < 0.1   # 1.5 lp/mm is near the blur limit
    assert blurred["res"]["resolved"] == 0.75 and blurred["res"]["groups_resolved"] == 2
    assert blurred["res"]["g1"] == 1.0 and blurred["res"]["g3"] < 0.2 < blurred["res"]["g2"]


def test_slice_thickness_tracks_the_ramp():
    out, _ = run(tools=[{"key": "thk", "type": "profile", "x1": -40, "y1": -55, "x2": 40, "y2": -55, "factor": 0.1}, PINS],
                 slice_mm=3.0)
    assert abs(out["thk"]["fwhm"] - 3.0) < 0.12


def test_wire_mtf_and_tool_errors_are_notes():
    tools = [{"key": "w", "type": "mtf", "mode": "wire", "x": F["pins"]["a"][0], "y": F["pins"]["a"][1], "w": 8, "h": 8},
             {"key": "bad", "type": "profile", "x1": -200, "y1": 0, "x2": 200, "y2": 0}]
    out, res = run(tools=tools)
    assert 0.2 < out["w"]["mtf50"] < 1.0                       # 2 mm rod: lower than the edge MTF
    assert out["bad"] == {} and any("off the image" in n for n in res.notes)


def test_tool_validation():
    tools, errs = clean_tools([{"key": "geo", "type": "geometry", "points": [{"key": "a", "x": 1, "y": 2}],
                                "distances": "a-z", "diameters": "0, x"},
                               {"key": "p", "type": "profile", "x1": 0}, {"key": "Bad", "type": "mtf"}], set())
    assert any("'a-z' must name 2 points" in e for e in errs) and any("diameters" in e for e in errs)
    assert any("draw the profile line" in e for e in errs) and any("place the MTF box" in e for e in errs)
    ok, errs = clean_tools(TOOLS, set())
    assert not errs and ok[0]["x3"] == -40
    ms, errs = clean_measures([{"key": "thk_fwhm", "type": "tool", "tool": "thk", "output": "fwhm"},
                               {"key": "x", "type": "tool", "tool": "mtf", "output": "nope"}], set(), ok)
    assert len(errs) == 1 and "mtf50" in errs[0]
    assert phantom_tools.outputs_for(ok[4]) == ["a_b", "a_c", "ang_b_a_c", "d0", "d90"]


def test_tools_in_browser_and_pipeline(env, tmp_path):
    cfg, Session, pipe = env
    buf = io.BytesIO()
    S.feature_phantom(datetime(2026, 12, 1), station="MR1")[0].save_as(buf, enforce_file_format=True)
    with client(env, "physicist", "physicist") as c:
        r = c.post("/phantoms/new", data={"name": "Vendor MR test", "modality": "MR", "frequency": "weekly", "anchor": "phantom"},
                   files={"files": ("ref.dcm", buf.getvalue(), "application/dicom")}, follow_redirects=False)
        pid = r.headers["location"].rsplit("/", 1)[1]
        page = c.get(f"/phantoms/{pid}").text
        assert "Other tools" in page and "pb-add-tool" in page
        measures = [{"key": "slice_thk", "label": "Slice thickness", "type": "tool", "tool": "thk", "output": "fwhm", "units": "mm",
                     "limits": {"nominal": 5, "warn": 0.7, "fail": 1}},
                    {"key": "mtf50", "label": "MTF50", "type": "tool", "tool": "mtf", "output": "mtf50", "limits": {"fail_low": 0.6}},
                    {"key": "lcd_seen", "label": "Low-contrast objects", "type": "tool", "tool": "lcd", "output": "seen",
                     "limits": {"fail_low": 4}}]
        form = {"name": "Vendor MR test", "modality": "MR", "frequency": "weekly", "id_SeriesDescription": "vendor acr-style",
                "slice": "middle", "anchor": "phantom", "max_rotation": "10", "active": "1", "rois_json": "[]",
                "tools_json": json.dumps(TOOLS), "measures_json": json.dumps(measures), "assign_form": "1", "machines": ["mr1"]}
        assert c.post(f"/phantoms/{pid}", data=form, follow_redirects=False).status_code == 303
        with Session() as db:
            assert len(db.get(PhantomDesign, pid).tools) == 5
        t = c.get(f"/phantoms/{pid}/test").text
        assert "All tool results" in t and "mtf50 =" in t and "Slice thickness" in t
    folder = tmp_path / "s"
    S.write(S.feature_phantom(datetime(2026, 12, 2, 7), station="MR1", slice_mm=6.2, rotation=3, seed=5), folder)
    [sid] = pipe.process_folder(folder)
    with Session() as db:
        s = db.get(QCSession, sid)
        v = {m.metric_key: m for m in s.measurements}
        assert s.protocol_id == pid
        assert abs(v["slice_thk"].value - 6.2) < 0.15 and v["slice_thk"].status == "fail"
        assert v["mtf50"].status == "pass" and v["lcd_seen"].status == "pass"
