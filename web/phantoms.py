"""Phantom builder: define a new (e.g. vendor) phantom in the browser, with no code change.

A physicist uploads a reference image of the phantom, places ROIs on it (inserts, background,
uniformity regions), chooses measurements and limits, tests the design on the reference and on stored
scans, and assigns it to machines. The design becomes an image-analysis test (analysis 'roi_phantom')
that runs automatically on every matching series from PACS. Everything stays on the server.
"""
from __future__ import annotations

import io
import json
import math
import re
import shutil
import uuid
from pathlib import Path

import numpy as np
import pydicom
from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from PIL import Image

from .. import catalog, overlay, privacy
from ..analysis import AnalysisError, phantom_tools, roi_phantom
from ..analysis.common import find_phantom, pixel_array, pixel_spacing, window_for_display
from ..config import FREQUENCIES, MODALITIES
from ..db import Equipment, PhantomDesign, QCSession, ToleranceOverride, audit, now_local
from ..pipeline import read_session_dir
from ..scoring import score

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
IMAGE_MODALITIES = {k: v for k, v in MODALITIES.items() if k in ("CT", "MR", "MG", "DX", "RF", "NM", "PT", "US", "OTHER")}
ROI_NUM = ("x", "y", "r", "w", "h", "search")
LIMITS = catalog.LIMIT_FIELDS


def _num(v, default=None):
    if v in (None, ""):
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"'{v}' is not a number")
    if not math.isfinite(f):
        raise ValueError(f"'{v}' is not a number")
    return f


def clean_rois(raw) -> tuple[list[dict], list[str]]:
    errors, out, keys = [], [], set()
    for i, r in enumerate(raw or [], start=1):
        key = str(r.get("key") or "").strip().lower()
        if not KEY_RE.match(key):
            errors.append(f"ROI {i}: key '{key}' must be lower-case letters, digits or _")
            continue
        if key in keys:
            errors.append(f"ROI {i}: duplicate key '{key}'")
        keys.add(key)
        roi = {"key": key, "label": str(r.get("label") or key)[:60], "shape": "rect" if r.get("shape") == "rect" else "circle",
               "refine": bool(r.get("refine"))}
        try:
            for f in ROI_NUM:
                v = _num(r.get(f))
                if v is not None:
                    roi[f] = round(v, 3)
        except ValueError as exc:
            errors.append(f"ROI {key}: {exc}")
            continue
        roi.setdefault("x", 0.0)
        roi.setdefault("y", 0.0)
        if roi["shape"] == "circle" and not 0.2 <= roi.get("r", 5) <= 300:
            errors.append(f"ROI {key}: radius must be 0.2 to 300 mm")
        if roi["shape"] == "rect" and not (0.5 <= roi.get("w", 10) <= 600 and 0.5 <= roi.get("h", 10) <= 600):
            errors.append(f"ROI {key}: width and height must be 0.5 to 600 mm")
        if not 0 <= roi.get("search", 3) <= 30:
            errors.append(f"ROI {key}: search margin must be 0 to 30 mm")
        out.append(roi)
    return out, errors


TOOL_NUM = {"profile": ("x1", "y1", "x2", "y2", "x3", "y3", "x4", "y4", "width", "factor"),
            "mtf": ("x", "y", "w", "h", "at"), "bars": ("threshold",), "lcd": ("threshold",), "geometry": ()}
TOOL_CHOICE = {"polarity": ("", "bright", "dark"), "mode": ("edge", "wire"), "finer": ("higher", "lower"),
               "method": ("rose", "cnr"), "count": ("consecutive", "all")}
PART_NUM = {"groups": ("x", "y", "w", "h", "value"), "objects": ("x", "y", "r", "search"), "points": ("x", "y", "r", "search")}


def clean_tools(raw, roi_keys: set[str]) -> tuple[list[dict], list[str]]:
    errors, out, keys = [], [], set(roi_keys)
    for i, t in enumerate(raw or [], start=1):
        key = str(t.get("key") or "").strip().lower()
        ty = t.get("type")
        if not KEY_RE.match(key):
            errors.append(f"Tool {i}: key '{key}' must be lower-case letters, digits or _")
            continue
        if key in keys:
            errors.append(f"Tool {i}: key '{key}' is already used by an ROI or another tool")
        keys.add(key)
        if ty not in phantom_tools.TOOL_TYPES:
            errors.append(f"Tool {key}: choose a type")
            continue
        tool = {"key": key, "label": str(t.get("label") or key)[:60], "type": ty}
        try:
            for f in TOOL_NUM[ty]:
                v = _num(t.get(f))
                if v is not None:
                    tool[f] = round(v, 4)
            for f, allowed in TOOL_CHOICE.items():
                if f in t and str(t[f] or "") in allowed and t[f]:
                    tool[f] = str(t[f])
            for part, fields in PART_NUM.items():
                if part in t:
                    items = []
                    for j, it in enumerate(t.get(part) or [], start=1):
                        o = {f: round(_num(it.get(f)), 4) for f in fields if _num(it.get(f)) is not None}
                        if part == "groups":
                            o["orient"] = "y" if it.get("orient") == "y" else "x"
                        if part == "objects":
                            o["refine"] = bool(it.get("refine"))
                        if part == "points":
                            pk = str(it.get("key") or f"p{j}").strip().lower()
                            if not KEY_RE.match(pk):
                                errors.append(f"Tool {key}: point key '{pk}' must be lower-case letters, digits or _")
                            o["key"] = pk
                        items.append(o)
                    tool[part] = items
        except ValueError as exc:
            errors.append(f"Tool {key}: {exc}")
            continue
        if ty == "profile" and any(f not in tool for f in ("x1", "y1", "x2", "y2")):
            errors.append(f"Tool {key}: draw the profile line")
        if ty == "mtf" and any(f not in tool for f in ("x", "y")):
            errors.append(f"Tool {key}: place the MTF box")
        if ty == "bars":
            for f in ("ref_a", "ref_b"):
                if t.get(f):
                    if t[f] not in roi_keys:
                        errors.append(f"Tool {key}: reference ROI '{t[f]}' does not exist")
                    tool[f] = str(t[f])
            if not tool.get("groups"):
                errors.append(f"Tool {key}: add at least one group")
        if ty == "lcd" and not tool.get("objects"):
            errors.append(f"Tool {key}: add at least one object")
        if ty == "geometry":
            pts = {p["key"] for p in tool.get("points") or []}
            for f, n in (("distances", 2), ("angles", 3)):
                vals = t.get(f) if isinstance(t.get(f), list) else [v for v in str(t.get(f) or "").split(",")]
                vals = ["-".join(x.strip().lower() for x in str(v).split("-")) for v in vals if str(v).strip()]
                for v in vals:
                    if len(v.split("-")) != n or not set(v.split("-")) <= pts:
                        errors.append(f"Tool {key}: '{v}' must name {n} points joined by '-'")
                tool[f] = vals
            try:
                d = t.get("diameters") if isinstance(t.get("diameters"), list) else str(t.get("diameters") or "").split(",")
                tool["diameters"] = [float(x) for x in d if str(x).strip()]
            except ValueError:
                errors.append(f"Tool {key}: diameters must be angles in degrees, e.g. 0, 90")
        out.append(tool)
    return out, errors


def clean_measures(raw, roi_keys: set[str], tools: list[dict] | None = None) -> tuple[list[dict], list[str]]:
    errors, out, keys = [], [], set()
    for i, m in enumerate(raw or [], start=1):
        key = str(m.get("key") or "").strip().lower()
        t = m.get("type")
        if not KEY_RE.match(key):
            errors.append(f"Measurement {i}: key '{key}' must be lower-case letters, digits or _")
            continue
        if key in keys:
            errors.append(f"Measurement {i}: duplicate key '{key}'")
        keys.add(key)
        if t not in roi_phantom.MEASURE_TYPES:
            errors.append(f"Measurement {key}: choose a type")
            continue
        n = roi_phantom.MEASURE_TYPES[t][1]
        ms = {"key": key, "label": str(m.get("label") or key)[:80], "type": t, "units": str(m.get("units") or "")[:16]}
        a, b = str(m.get("a") or ""), str(m.get("b") or "")
        group = [g.strip() for g in (m.get("rois") if isinstance(m.get("rois"), list) else str(m.get("rois") or "").split(",")) if g.strip()]
        if n in (1, 2):
            if a not in roi_keys:
                errors.append(f"Measurement {key}: pick ROI A")
            ms["a"] = a
        if n == 2 or n == -2:
            if b not in roi_keys:
                errors.append(f"Measurement {key}: pick ROI B")
            ms["b"] = b
        if n < 0:
            bad = [g for g in group if g not in roi_keys]
            if len(group) < 2 or bad:
                errors.append(f"Measurement {key}: list two or more ROIs" + (f" (unknown: {', '.join(bad)})" if bad else ""))
            ms["rois"] = group
        if t == "tool":
            outs = {tl["key"]: phantom_tools.outputs_for(tl) for tl in tools or []}
            if m.get("tool") not in outs:
                errors.append(f"Measurement {key}: pick a tool")
            elif m.get("output") not in outs[m["tool"]]:
                errors.append(f"Measurement {key}: pick one of the tool's results ({', '.join(outs[m['tool']])})")
            ms["tool"], ms["output"] = str(m.get("tool") or ""), str(m.get("output") or "")
        lim = {}
        try:
            for f in LIMITS:
                v = _num((m.get("limits") or {}).get(f))
                if v is not None:
                    lim[f] = v
        except ValueError as exc:
            errors.append(f"Measurement {key}: {exc}")
        if ("warn" in lim or "fail" in lim) and "nominal" not in lim:
            errors.append(f"Measurement {key}: ± warn / fail need a nominal value")
        ms["limits"] = lim
        out.append(ms)
    return out, errors


def _read_upload(data: bytes):
    try:
        ds = pydicom.dcmread(io.BytesIO(data))
    except Exception:
        raise HTTPException(400, "That file is not a DICOM image")
    if "PixelData" not in ds:
        raise HTTPException(400, "That DICOM file has no image")
    return ds


def ref_summary(d: PhantomDesign, dsets: list, out_dir: Path) -> dict:
    """Slice used, pixel size and where the phantom centre is, so the builder can draw in mm."""
    ds = roi_phantom.pick_slice(dsets, d.slice or "middle", d.instance)
    img = pixel_array(ds)
    sp = pixel_spacing(ds)
    if (d.anchor or "phantom") == "image":
        cr, cc, diam = (img.shape[0] - 1) / 2, (img.shape[1] - 1) / 2, None
    else:
        ph = find_phantom(img, bright=d.bright)
        cr, cc, diam = ph.row, ph.col, 2 * ph.radius_px * (sp[0] + sp[1]) / 2
    Image.fromarray(window_for_display(img)).save(out_dir / "ref.png")
    return {"rows": int(img.shape[0]), "cols": int(img.shape[1]), "spacing": [sp[0], sp[1]],
            "centre": [float(cr), float(cc)], "diameter_mm": round(diam, 1) if diam else None,
            "slices": len(dsets), "instance": int(getattr(ds, "InstanceNumber", 0) or 0),
            "series": str(getattr(ds, "SeriesDescription", "") or ""), "station": str(getattr(ds, "StationName", "") or ""),
            "model": f"{getattr(ds, 'Manufacturer', '') or ''} {getattr(ds, 'ManufacturerModelName', '') or ''}".strip()}


def store_reference(cfg, d: PhantomDesign, dsets: list) -> None:
    """Save the reference images (patient fields removed) and measure the reference."""
    out = cfg.data_dir / "phantoms" / d.id
    out.mkdir(parents=True, exist_ok=True)
    for i, ds in enumerate(sorted(dsets, key=lambda x: int(getattr(x, "InstanceNumber", 0) or 0))):
        privacy.strip(ds)
        ds.save_as(out / f"ref_{i:03d}.dcm", enforce_file_format=True)
    d.ref_file = d.id
    d.ref_info = ref_summary(d, dsets, out)
    if d.rois:
        res = roi_phantom.analyze({"main": dsets}, {"design": {**catalog.design_params(d)["design"],
                                                               "ref_means": [], "max_rotation": 0}})
        d.ref_means = res.extra.get("means")


def register(app, h) -> None:
    cfg, Session, render, require = h.cfg, h.Session, h.render, h.require
    root = cfg.data_dir / "phantoms"
    root.mkdir(parents=True, exist_ok=True)
    max_mb = int(cfg.web.get("max_upload_mb", 50))

    def flash(request: Request, text: str) -> None:
        request.session["flash"] = text[:600]

    def folder(d: PhantomDesign) -> Path:
        return root / d.id

    def ref_images(d: PhantomDesign) -> list:
        f = folder(d)
        return [pydicom.dcmread(p) for p in sorted(f.glob("ref_*.dcm"))] if f.is_dir() else []

    def params_for(d: PhantomDesign, use_ref_means=True) -> dict:
        p = catalog.design_params(d)
        if not use_ref_means:
            p["design"]["ref_means"] = []
            p["design"]["max_rotation"] = 0
        return p

    def run(d: PhantomDesign, images: dict, out_png: Path, use_ref_means=True):
        """Analyse with the design; returns (rows, notes, error, result)."""
        try:
            res = roi_phantom.analyze(images, params_for(d, use_ref_means))
        except AnalysisError as exc:
            return [], [], str(exc), None
        proto = catalog.design_protocol(d)
        rows = []
        for ms in d.measures or []:
            v = res.metrics.get(ms["key"])
            mdef = proto.metrics.get(ms["key"])
            st, _ = score(mdef, v, None, None) if mdef else ("info", None)
            rows.append({"key": ms["key"], "label": ms.get("label") or ms["key"], "value": v, "units": ms.get("units") or "",
                         "status": st, "limits": mdef.describe() if mdef else ""})
        overlay.render(res.image, res.rois, out_png)
        return rows, res.notes, None, res

    def get_design(db, pid: str) -> PhantomDesign:
        d = db.get(PhantomDesign, pid)
        if not d:
            raise HTTPException(404)
        return d

    # ------------------------------------------------------------------ list / new
    @app.get("/phantoms", response_class=HTMLResponse)
    def phantom_list(request: Request):
        u = require(request, "physics")
        with Session() as db:
            designs = db.query(PhantomDesign).order_by(PhantomDesign.modality, PhantomDesign.name).all()
            assigned = {d.id: [e.name for e in db.query(Equipment).all() if d.id in (e.tests or [])] for d in designs}
        return render(request, "phantoms.html", user=u, designs=designs, assigned=assigned,
                      modalities=IMAGE_MODALITIES, frequencies=FREQUENCIES)

    @app.post("/phantoms/new")
    async def phantom_create(request: Request):
        u = require(request, "physics")
        form = await request.form()
        name = str(form.get("name") or "").strip()
        modality = str(form.get("modality") or "")
        frequency = str(form.get("frequency") or "monthly")
        if not name or modality not in IMAGE_MODALITIES or frequency not in FREQUENCIES:
            raise HTTPException(400, "Name, modality and frequency are required")
        files = [f for f in form.getlist("files") if getattr(f, "filename", "")]
        if not files:
            raise HTTPException(400, "Upload at least one DICOM image of the phantom")
        if len(files) > 400:
            raise HTTPException(400, "Upload at most 400 images")
        dsets, total = [], 0
        for f in files:
            data = await f.read()
            total += len(data)
            if total > max_mb * 1024 * 1024:
                raise HTTPException(413, f"Upload is larger than {max_mb} MB")
            ds = _read_upload(data)
            privacy.strip(ds)          # keep no patient identifiers in the reference
            dsets.append(ds)
        pid = "ph_" + catalog.slug(name)[:40]
        with Session() as db:
            if db.get(PhantomDesign, pid) or pid in cfg.protocols:
                pid = f"{pid}_{uuid.uuid4().hex[:4]}"
            first = roi_phantom.pick_slice(dsets, "middle")
            desc = str(getattr(first, "SeriesDescription", "") or "")
            d = PhantomDesign(id=pid, name=name, modality=modality, frequency=frequency,
                              description=str(form.get("description") or "").strip() or None,
                              identify={"SeriesDescription": "^" + re.escape(desc) + "$"} if desc else {},
                              slice="middle", anchor="image" if modality in ("DX", "MG", "RF") and form.get("anchor") != "phantom" else "phantom",
                              max_rotation=10.0, rois=[], measures=[], updated_by=u.username, updated_at=now_local())
            if form.get("anchor") in ("image", "phantom"):
                d.anchor = str(form["anchor"])
            f = folder(d)
            f.mkdir(parents=True, exist_ok=True)
            for i, ds in enumerate(sorted(dsets, key=lambda x: int(getattr(x, "InstanceNumber", 0) or 0))):
                ds.save_as(f / f"ref_{i:03d}.dcm", enforce_file_format=True)
            d.ref_file = d.id
            try:
                d.ref_info = ref_summary(d, ref_images(d), folder(d))
            except AnalysisError as exc:
                shutil.rmtree(f, ignore_errors=True)
                raise HTTPException(400, f"Could not find the phantom in that image: {exc}. "
                                         "For a flat-field or detector test choose 'Image centre'.")
            db.add(d)
            audit(db, u.username, "phantom_created", f"{name} ({modality}) from {len(dsets)} reference image(s)")
            db.commit()
        flash(request, "Reference loaded. Click the image to place ROIs, then add measurements and save.")
        return RedirectResponse(f"/phantoms/{pid}", status_code=303)

    # ------------------------------------------------------------------ editor
    def editor(request: Request, u, pid: str, errors=None, rois=None, measures=None, tools=None):
        with Session() as db:
            d = get_design(db, pid)
            equipment = db.query(Equipment).filter(Equipment.active.is_(True)).order_by(Equipment.site, Equipment.name).all()
            recent = (db.query(QCSession).filter(QCSession.files_dir.isnot(None))
                      .order_by(QCSession.id.desc()).limit(400).all())
            mods = {e.id: e.modality for e in equipment}
            recent = sorted([s for s in recent if mods.get(s.scanner_id) == d.modality],
                            key=lambda s: s.protocol_id != d.id)[:25]   # this phantom's own scans first
            db.expunge_all()
        data = {"rois": rois if rois is not None else (d.rois or []),
                "measures": measures if measures is not None else (d.measures or []),
                "tools": tools if tools is not None else (d.tools or []),
                "tool_types": phantom_tools.TOOL_TYPES,
                "ref": d.ref_info or {}, "types": {k: v[1] for k, v in roi_phantom.MEASURE_TYPES.items()}}
        return render(request, "phantom_edit.html", user=u, d=d, equipment=equipment, recent=recent,
                      measure_types=roi_phantom.MEASURE_TYPES, slices=roi_phantom.SLICES, modalities=IMAGE_MODALITIES,
                      frequencies=FREQUENCIES, errors=errors, tool_types=phantom_tools.TOOL_TYPES, design_json=json.dumps(data))

    @app.get("/phantoms/{pid}", response_class=HTMLResponse)
    def phantom_edit(request: Request, pid: str):
        u = require(request, "physics")
        return editor(request, u, pid)

    @app.get("/phantoms/{pid}/ref.png")
    def phantom_ref_png(request: Request, pid: str):
        require(request, "physics")
        if not re.fullmatch(r"ph_[a-z0-9_]+", pid):
            raise HTTPException(404)
        p = root / pid / "ref.png"
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="image/png")

    @app.get("/phantoms/{pid}/test.png")
    def phantom_test_png(request: Request, pid: str):
        require(request, "physics")
        if not re.fullmatch(r"ph_[a-z0-9_]+", pid):
            raise HTTPException(404)
        p = root / pid / "test.png"
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/phantoms/{pid}")
    async def phantom_save(request: Request, pid: str):
        u = require(request, "physics")
        form = await request.form()
        errors = []
        try:
            rois_raw = json.loads(str(form.get("rois_json") or "[]"))
            measures_raw = json.loads(str(form.get("measures_json") or "[]"))
        except json.JSONDecodeError:
            raise HTTPException(400, "Bad ROI / measurement data")
        try:
            tools_raw = json.loads(str(form.get("tools_json") or "[]"))
        except json.JSONDecodeError:
            raise HTTPException(400, "Bad tool data")
        rois, e1 = clean_rois(rois_raw)
        tools, e3 = clean_tools(tools_raw, {r["key"] for r in rois})
        measures, e2 = clean_measures(measures_raw, {r["key"] for r in rois}, tools)
        errors += e1 + e3 + e2
        name = str(form.get("name") or "").strip()
        if not name:
            errors.append("Name is required")
        identify = {}
        for tag in ("SeriesDescription", "ProtocolName", "StationName", "ImageType"):
            v = str(form.get(f"id_{tag}") or "").strip()
            if v:
                try:
                    re.compile(v)
                except re.error:
                    errors.append(f"{tag} pattern is not a valid pattern")
                identify[tag] = v
        if not identify:
            errors.append("Give at least one header rule (e.g. series description) so the right series is recognised")
        with Session() as db:
            d = get_design(db, pid)
            if errors:       # show the page again with what was typed, so nothing is lost
                db.rollback()
                return editor(request, u, pid, errors[:20], rois_raw if isinstance(rois_raw, list) else None,
                              measures_raw if isinstance(measures_raw, list) else None,
                              tools_raw if isinstance(tools_raw, list) else None)
            before = json.dumps([d.tools, d.name, d.rois, d.measures, d.identify, d.slice, d.instance, d.anchor, d.bright,
                                 d.max_rotation, d.frequency, d.active], sort_keys=True, default=str)
            d.name, d.rois, d.measures, d.identify, d.tools = name, rois, measures, identify, tools
            d.description = str(form.get("description") or "").strip() or None
            if form.get("modality") in IMAGE_MODALITIES:
                d.modality = str(form["modality"])
            if form.get("frequency") in FREQUENCIES:
                d.frequency = str(form["frequency"])
            d.slice = form.get("slice") if form.get("slice") in roi_phantom.SLICES else "middle"
            try:
                d.instance = int(form.get("instance")) if form.get("instance") else None
                d.max_rotation = max(0.0, min(45.0, float(form.get("max_rotation") or 0)))
            except ValueError:
                d.instance, d.max_rotation = None, 10.0
            d.anchor = "image" if form.get("anchor") == "image" else "phantom"
            d.bright = {"1": True, "0": False}.get(str(form.get("bright") or ""))
            d.active = form.get("active", "1") == "1"
            after = json.dumps([d.tools, d.name, d.rois, d.measures, d.identify, d.slice, d.instance, d.anchor, d.bright,
                                d.max_rotation, d.frequency, d.active], sort_keys=True, default=str)
            note = ""
            if before != after:
                d.version = (d.version or 1) + 1
                d.updated_by, d.updated_at = u.username, now_local()
                dsets = ref_images(d)
                if dsets:
                    try:
                        d.ref_info = ref_summary(d, dsets, folder(d))
                        res = roi_phantom.analyze({"main": dsets}, params_for(d, use_ref_means=False))
                        d.ref_means = res.extra.get("means")
                    except AnalysisError as exc:
                        note = f" Could not measure the reference: {exc}"
                # the builder's limits are the limits: drop older overrides from the limits page
                db.query(ToleranceOverride).filter_by(protocol_id=d.id).delete()
                audit(db, u.username, "phantom_changed",
                      f"{d.name} v{d.version}: {len(rois)} ROI(s), {len(tools)} tool(s), {len(measures)} measurement(s); "
                      f"rules {identify}" + ("" if d.active else "; retired"))
            assign = form.get("assign_form") == "1"
            if assign:
                chosen = set(form.getlist("machines"))
                for e in db.query(Equipment).all():
                    has = d.id in (e.tests or [])
                    if (e.id in chosen) != has:
                        e.tests = ([t for t in (e.tests or []) if t != d.id] if has else (e.tests or []) + [d.id]) or None
                        audit(db, u.username, "equipment_changed",
                              f"{e.name}: phantom test '{d.name}' {'removed' if has else 'assigned'}", scanner_id=e.id)
            db.commit()
        catalog.reload(cfg, Session)
        flash(request, ("Saved." if before != after else "No changes to the design.") + note)
        return RedirectResponse(f"/phantoms/{pid}", status_code=303)

    @app.get("/phantoms/{pid}/test", response_class=HTMLResponse)
    def phantom_test(request: Request, pid: str, session: int | None = None):
        u = require(request, "physics")
        with Session() as db:
            d = get_design(db, pid)
            src = "reference image"
            if session:
                s = db.get(QCSession, session)
                if not s or not s.files_dir:
                    raise HTTPException(404)
                imgs = read_session_dir(Path(s.files_dir))
                images = {"main": [x for v in imgs.values() for x in v]}
                src = f"stored scan #{s.id} ({s.scanner_id}, {s.acquired_at or s.received_at:%Y-%m-%d})"
            else:
                images = {"main": ref_images(d)}
            db.expunge(d)
        rows, notes, error, res = run(d, images, folder(d) / "test.png")
        return render(request, "phantom_test.html", user=u, d=d, rows=rows, notes=notes, error=error, src=src,
                      angle=(res.extra.get("angle") if res else None), stamp=uuid.uuid4().hex[:8],
                      tool_out=(res.extra.get("tools") if res else {}),
                      tool_labels={t["key"]: t.get("label") or t["key"] for t in d.tools or []})

    @app.post("/phantoms/{pid}/delete")
    async def phantom_delete(request: Request, pid: str):
        """Only a design that never produced a result can be deleted; otherwise retire it (records stay)."""
        u = require(request, "physics")
        with Session() as db:
            d = get_design(db, pid)
            if db.query(QCSession).filter_by(protocol_id=pid).count():
                raise HTTPException(400, "This phantom has results. Set it to Retired instead, so its records are kept.")
            for e in db.query(Equipment).all():
                if pid in (e.tests or []):
                    e.tests = [t for t in e.tests if t != pid] or None
            audit(db, u.username, "phantom_deleted", d.name)
            db.delete(d)
            db.commit()
        shutil.rmtree(root / pid, ignore_errors=True)
        catalog.reload(cfg, Session)
        flash(request, "Phantom deleted.")
        return RedirectResponse("/phantoms", status_code=303)
