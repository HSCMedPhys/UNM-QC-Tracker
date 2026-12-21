"""Generic phantom analysis driven by a design built in the browser (Setup > Phantom builder).

A design is a list of ROIs placed on a reference image, in mm from the phantom centre, plus a list of
measurements made from them. On each new scan the phantom is found (largest object, Otsu threshold),
the ROIs are placed relative to its centre (pixel spacing is taken from each image, so a different
matrix or field of view is fine), optionally the best rotation within +-max_rotation degrees is found by
matching the ROI pattern to the reference, and each ROI marked "refine" is re-centred on its insert
within a small search radius. A design can instead anchor on the image centre (anchor: image) for
flat-field / detector tests that fill the field. Then the measurements are computed.

Measurement types (a, b are ROI keys; rois is a list of ROI keys):
    mean(a)  sd(a)  snr(a)=mean/sd  difference(a,b)=mean_a-mean_b  contrast(a,b)=100*(mean_a-mean_b)/mean_b
    cnr(a,b)=|mean_a-mean_b|/sd_b  nonuniformity(rois)=100*(max-min)/(max+min)
    max_deviation(rois, b)=max |mean_i-mean_b|  distance(a,b)=mm between (refined) ROI centres
    diameter=phantom diameter in mm (equivalent circle)

Tools (phantom_tools.py) add line profiles (ramps/wedges/wires), MTF, bar/hole groups, low-contrast
detectability and geometry; a measurement of type "tool" picks one of their outputs.
"""
from __future__ import annotations

import math

import numpy as np
from scipy import ndimage

from .common import (AnalysisError, AnalysisResult, Phantom, ROI, circle_mask, find_phantom, pick_series, pixel_array,
                     pixel_spacing, rect_mask)

VERSION = "roi_phantom/1.1"
NAME = "roi_phantom"

MEASURE_TYPES = {
    "mean": ("Mean", 1), "sd": ("Standard deviation", 1), "snr": ("Signal-to-noise (mean / SD)", 1),
    "difference": ("Difference of means (A - B)", 2), "contrast": ("Contrast % (A - B) / B", 2),
    "cnr": ("Contrast-to-noise |A - B| / SD of B", 2), "nonuniformity": ("Non-uniformity % (max - min)/(max + min)", -1),
    "max_deviation": ("Largest deviation from B", -2), "distance": ("Distance between centres (mm)", 2),
    "diameter": ("Phantom diameter (mm)", 0),
    "tool": ("Result of a tool (profile, MTF, bars, low contrast, geometry)", 0),
}
SLICES = {"middle": "Middle slice", "first": "First slice", "last": "Last slice", "instance": "Instance number"}


def pick_slice(datasets: list, how: str = "middle", instance: int | None = None):
    ds = pick_series(datasets)
    if not ds:
        raise AnalysisError("No images")
    ds = sorted(ds, key=lambda d: (int(getattr(d, "InstanceNumber", 0) or 0)))
    if how == "first":
        return ds[0]
    if how == "last":
        return ds[-1]
    if how == "instance" and instance:
        hit = [d for d in ds if int(getattr(d, "InstanceNumber", 0) or 0) == int(instance)]
        if not hit:
            raise AnalysisError(f"Instance {instance} not in the series ({len(ds)} images)")
        return hit[0]
    return ds[len(ds) // 2]


def _place(roi: dict, centre, spacing, angle_deg: float):
    """ROI centre in pixels after rotation by angle (degrees, clockwise on screen)."""
    a = math.radians(angle_deg)
    x, y = float(roi.get("x", 0)), float(roi.get("y", 0))        # mm, x right, y down
    xr, yr = x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)
    return centre[0] + yr / spacing[0], centre[1] + xr / spacing[1]


def _mask(shape, roi: dict, r, c, spacing):
    if roi.get("shape") == "rect":
        return rect_mask(shape, r, c, float(roi.get("h", 10)) / spacing[0], float(roi.get("w", 10)) / spacing[1])
    rad = float(roi.get("r", 5)) / ((spacing[0] + spacing[1]) / 2)
    return circle_mask(shape, r, c, rad)


def _means(img, rois, centre, spacing, angle):
    out = []
    for roi in rois:
        r, c = _place(roi, centre, spacing, angle)
        m = _mask(img.shape, roi, r, c, spacing)
        out.append(float(img[m].mean()) if m.sum() >= 4 else np.nan)
    return np.array(out)


def best_rotation(img, rois, centre, spacing, ref_means, max_deg: float) -> float:
    """Angle whose ROI means best correlate with the reference pattern (needs 3+ ROIs that differ)."""
    ref = np.asarray(ref_means, dtype=float)
    if max_deg <= 0 or len(rois) < 3 or len(ref) != len(rois) or not np.all(np.isfinite(ref)) or np.std(ref) == 0:
        return 0.0

    def corr(angle):
        v = _means(img, rois, centre, spacing, angle)
        if not np.all(np.isfinite(v)) or np.std(v) == 0:
            return -2.0
        return float(np.corrcoef(v, ref)[0, 1])

    coarse = np.arange(-max_deg, max_deg + 0.01, 1.0)
    scores = [corr(a) for a in coarse]
    best = float(coarse[int(np.argmax(scores))])
    fine = np.arange(best - 1, best + 1.01, 0.25)
    return float(fine[int(np.argmax([corr(a) for a in fine]))])


def locate_peak(img, r, c, radius_px, obj_px, background):
    """Strongest object (largest smoothed deviation from background) within radius_px of (r, c)."""
    r0, r1 = max(0, int(r - radius_px)), min(img.shape[0], int(r + radius_px) + 1)
    c0, c1 = max(0, int(c - radius_px)), min(img.shape[1], int(c + radius_px) + 1)
    if r1 - r0 < 3 or c1 - c0 < 3:
        return r, c
    sub = ndimage.gaussian_filter(img[r0:r1, c0:c1].astype(float), max(obj_px / 2, 0.7))
    rr, cc = np.ogrid[r0:r1, c0:c1]
    dev = np.abs(sub - background) * (((rr - r) ** 2 + (cc - c) ** 2) <= radius_px ** 2)
    i, j = np.unravel_index(int(np.argmax(dev)), dev.shape)
    return float(r0 + i), float(c0 + j)


def fit_rotation(img, rois, centre, spacing, background, angle0: float, max_deg: float) -> float:
    """Sharpen the rotation from where the refined inserts actually are (2+ inserts 15 mm or more off centre)."""
    if max_deg <= 0:
        return angle0
    diffs = []
    for roi in rois:
        x, y = float(roi.get("x", 0)), float(roi.get("y", 0))
        if not roi.get("refine") or math.hypot(x, y) < 15:
            continue
        r0, c0 = _place(roi, centre, spacing, angle0)
        # search far enough to cover the largest rotation allowed at this radius
        reach = math.hypot(x, y) * math.sin(math.radians(max_deg)) + 1.0
        if reach > float(roi.get("search", 3)):
            r0, c0 = locate_peak(img, r0, c0, (reach + float(roi.get("r", 5))) / ((spacing[0] + spacing[1]) / 2),
                                 float(roi.get("r", 5)) / ((spacing[0] + spacing[1]) / 2), background)
        r, c = refine(img, r0, c0, roi, spacing, background)
        ax, ay = (c - centre[1]) * spacing[1], (r - centre[0]) * spacing[0]
        diffs.append(math.degrees(math.atan2(x * ay - y * ax, x * ax + y * ay)))
    if len(diffs) < 2:
        return angle0
    return float(max(-max_deg, min(max_deg, np.median(diffs))))


def refine(img, r, c, roi: dict, spacing, background: float):
    """Re-centre on the insert: threshold half-way between the insert and the background inside a window
    a bit larger than the insert, keep the blob nearest the expected spot, and take its centroid.
    Stays put if that would move more than the search margin (mm)."""
    px = (spacing[0] + spacing[1]) / 2
    search_mm = float(roi.get("search", 3.0))
    rad_mm = float(roi.get("r", 5)) if roi.get("shape") != "rect" else max(float(roi.get("w", 10)), float(roi.get("h", 10))) / 2
    win = circle_mask(img.shape, r, c, (max(2 * rad_mm, rad_mm + search_mm) + search_mm) / px)
    core = circle_mask(img.shape, r, c, max(rad_mm * 0.6, px) / px)
    if win.sum() < 9 or core.sum() < 1:
        return r, c
    ins = float(np.median(img[core]))
    if abs(ins - background) < 1e-6:
        return r, c
    blob = win & ((img - background) * np.sign(ins - background) > 0.5 * abs(ins - background))
    lab, n = ndimage.label(blob)
    if n == 0:
        return r, c
    coms = ndimage.center_of_mass(blob, lab, range(1, n + 1))
    k = int(np.argmin([math.hypot(a - r, b - c) for a, b in coms]))
    rr, cc = coms[k]
    if math.hypot(rr - r, cc - c) > search_mm / px:          # stay within the search margin
        return r, c
    return float(rr), float(cc)


def analyze(images: dict, params: dict) -> AnalysisResult:
    design = (params or {}).get("design") or {}
    rois = [r for r in design.get("rois") or [] if r.get("key")]
    measures = design.get("measures") or []
    tools = [t for t in design.get("tools") or [] if t.get("key")]
    if not rois and not tools and not any(m.get("type") == "diameter" for m in measures):
        raise AnalysisError("This phantom design has no ROIs yet. Open it in the phantom builder.")
    ds = pick_slice(images.get("main") or next(iter(images.values()), []), design.get("slice", "middle"),
                    design.get("instance"))
    img = pixel_array(ds)
    if img.ndim != 2:
        raise AnalysisError("Expected a 2-D image")
    spacing = pixel_spacing(ds)
    if design.get("anchor") == "image":      # flat-field / detector tests: no phantom edge to find
        h, w = img.shape
        ph = Phantom(mask=np.ones_like(img, dtype=bool), row=(h - 1) / 2, col=(w - 1) / 2,
                     radius_px=math.sqrt(h * w / math.pi), bright=True)
    else:
        ph = find_phantom(img, bright=design.get("bright"))
    centre = (ph.row, ph.col)
    angle = best_rotation(img, rois, centre, spacing, design.get("ref_means") or [],
                          float(design.get("max_rotation", 10) or 0))
    background = float(np.median(img[ph.mask]))
    anchors = rois + [{"key": f"_{t['key']}_{pt.get('key')}", "x": pt.get("x", 0), "y": pt.get("y", 0),
                       "r": pt.get("r", 1.5), "search": pt.get("search", 4), "refine": True}
                      for t in tools if t.get("type") == "geometry" for pt in t.get("points") or []]
    angle = fit_rotation(img, anchors, centre, spacing, background, angle, float(design.get("max_rotation", 10) or 0))
    placed, stats, overlay = {}, {}, []
    for roi in rois:
        r, c = _place(roi, centre, spacing, angle)
        if roi.get("refine"):
            r, c = refine(img, r, c, roi, spacing, background)
        m = _mask(img.shape, roi, r, c, spacing)
        if m.sum() < 4:
            raise AnalysisError(f"ROI '{roi.get('label') or roi['key']}' fell outside the image - check positioning")
        vals = img[m]
        placed[roi["key"]] = (r, c)
        stats[roi["key"]] = (float(vals.mean()), float(vals.std(ddof=1)) if vals.size > 1 else 0.0)
        lab = roi.get("label") or roi["key"]
        if roi.get("shape") == "rect":
            overlay.append(ROI("rect", lab, r, c, height=float(roi.get("h", 10)) / spacing[0],
                               width=float(roi.get("w", 10)) / spacing[1]))
        else:
            overlay.append(ROI("circle", lab, r, c, radius=float(roi.get("r", 5)) / ((spacing[0] + spacing[1]) / 2)))
    overlay.append(ROI("point", "centre", ph.row, ph.col))

    from .phantom_tools import run_tools
    tool_out, tctx = run_tools(img, tools, centre, spacing, angle, {k: v[0] for k, v in stats.items()}, centre)
    for p0, p1 in tctx["lines"]:
        overlay.append(ROI("line", "", p0[0], p0[1], row2=p1[0], col2=p1[1]))
    for r, c, h, w in tctx["boxes"]:
        overlay.append(ROI("rect", "", r, c, height=h, width=w))
    for r, c, rad, ok in tctx["circles"]:
        overlay.append(ROI("circle", "", r, c, radius=rad, status="pass" if ok else "fail"))
    for r, c, lab in tctx["points"]:
        overlay.append(ROI("point", lab, r, c))

    def mean(k):
        if k not in stats:
            raise KeyError(k)
        return stats[k][0]

    metrics: dict[str, float | None] = {}
    notes = []
    for ms in measures:
        key, t = ms.get("key"), ms.get("type")
        a, b, group = ms.get("a"), ms.get("b"), [g for g in (ms.get("rois") or []) if g]
        try:
            if t == "mean":
                v = mean(a)
            elif t == "sd":
                v = stats[a][1]
            elif t == "snr":
                v = mean(a) / stats[a][1] if stats[a][1] else None
            elif t == "difference":
                v = mean(a) - mean(b)
            elif t == "contrast":
                v = 100.0 * (mean(a) - mean(b)) / mean(b) if mean(b) else None
            elif t == "cnr":
                v = abs(mean(a) - mean(b)) / stats[b][1] if stats[b][1] else None
            elif t == "nonuniformity":
                mm = [mean(g) for g in group]
                v = 100.0 * (max(mm) - min(mm)) / (max(mm) + min(mm)) if (max(mm) + min(mm)) else None
            elif t == "max_deviation":
                v = max(abs(mean(g) - mean(b)) for g in group)
            elif t == "distance":
                (r1, c1), (r2, c2) = placed[a], placed[b]
                v = math.hypot((r1 - r2) * spacing[0], (c1 - c2) * spacing[1])
            elif t == "tool":
                v = tool_out.get(ms.get("tool"), {}).get(ms.get("output"))
            elif t == "diameter":
                v = 2 * ph.radius_px * (spacing[0] + spacing[1]) / 2
            else:
                v = None
                notes.append(f"Unknown measurement type '{t}' for {key}")
        except (KeyError, TypeError, ValueError):
            v = None
            notes.append(f"{ms.get('label') or key}: ROI missing from the design")
        metrics[key] = v
    notes += tctx["notes"]
    if abs(angle) >= 0.5:
        notes.append(f"Phantom rotated {angle:+.1f} deg from the reference; ROIs were rotated to match")
    res = AnalysisResult(metrics=metrics, rois=overlay, image=img, notes=notes, title=design.get("name") or "Phantom")
    res.extra = {"tools": tool_out, "curves": tctx["curves"], "angle": angle, "centre": centre, "means": [stats[r["key"]][0] for r in rois],
                 "diameter_mm": 2 * ph.radius_px * (spacing[0] + spacing[1]) / 2}
    return res
