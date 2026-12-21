"""CT image-quality phantoms: ACR CT accreditation phantom (Gammex 464) and Catphan (504 / 600 / 604).

Both are multi-module phantoms scanned as one axial series. Modules are found from the images
themselves (no fixed table positions needed):

  * the sensitometry module (ACR module 1 / Catphan CTP404) is the slice whose material inserts
    include air and a dense material (bone / Teflon);
  * the uniformity module (ACR module 3 / Catphan CTP486) is the most uniform slice;
  * the low-contrast module (ACR module 2 / Catphan CTP515) is found at its nominal distance from the
    sensitometry module (params.low_contrast_offset_mm; sign found automatically).

Measured:
  <material>_hu         mean CT number of each insert (inner 60 % of the insert)
  water_hu              ACR: water background of module 1. Catphan: centre of CTP486
  noise_sd              SD of the centre ROI of the uniformity module
  uniformity_max        max |edge ROI - centre ROI| (4 edge ROIs, 12/3/6/9 o'clock)
  cnr                   low-contrast CNR of the largest rod: |rod - background| / SD(background)
  phantom_diameter_mm   diameter of the uniformity module
  ctdivol / kvp         from the DICOM header, when present
Visual scores (resolution, low-contrast groups seen) are entered by hand (manual metrics).
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage

from .common import (
    ROI, AnalysisError, AnalysisResult, circle_mask, find_phantom, pick_series, pixel_array, pixel_spacing,
    profile_length, roi_stats,
)

VERSION = "ct_phantom/1.1"

# nominal CT numbers (HU) used only to recognise which insert is which
MATERIALS = {
    "acr": {"air": -1000, "poly": -95, "acrylic": 120, "bone": 955, "water": 0},
    "catphan": {"air": -1000, "pmp": -200, "ldpe": -100, "polystyrene": -35, "acrylic": 120, "delrin": 340,
                "teflon": 990},
}
PRESETS = {
    "acr":        {"family": "acr", "diameter_mm": 200, "insert_mm": 25, "low_contrast_offset_mm": 40,
                   "rod_mm": 25, "uniformity_offset_mm": 80},
    "catphan504": {"family": "catphan", "diameter_mm": 150, "insert_mm": 12, "low_contrast_offset_mm": 30,
                   "rod_mm": 15, "uniformity_offset_mm": 65},
    "catphan600": {"family": "catphan", "diameter_mm": 150, "insert_mm": 12, "low_contrast_offset_mm": 110,
                   "rod_mm": 15, "uniformity_offset_mm": 160},
    "catphan604": {"family": "catphan", "diameter_mm": 150, "insert_mm": 12, "low_contrast_offset_mm": 110,
                   "rod_mm": 15, "uniformity_offset_mm": 160},
}


def _z(ds) -> float:
    ipp = getattr(ds, "ImagePositionPatient", None)
    if ipp is not None:
        return float(ipp[2])
    return float(getattr(ds, "SliceLocation", 0) or 0) or float(getattr(ds, "InstanceNumber", 0) or 0)


def _inserts(img, ph, px, insert_mm, table, min_contrast=25.0):
    """Material inserts inside the phantom: list of dicts (name, hu, row, col, r)."""
    inner = circle_mask(img.shape, ph.row, ph.col, ph.radius_px * 0.85)
    bkg = float(np.median(img[inner]))
    sm = ndimage.gaussian_filter(img, 1.0)
    cand = (np.abs(sm - bkg) > min_contrast) & inner
    cand = ndimage.binary_opening(cand, iterations=1)
    lab, n = ndimage.label(cand)
    area0 = np.pi * (insert_mm / 2 / px) ** 2
    found = []
    for k in range(1, n + 1):
        m = lab == k
        a = m.sum()
        if not (0.45 * area0 <= a <= 1.8 * area0):
            continue
        r, c = ndimage.center_of_mass(m)
        rr = np.sqrt(a / np.pi)
        hu, sd = roi_stats(img, circle_mask(img.shape, r, c, max(rr * 0.6, 2)))
        found.append({"hu": hu, "sd": sd, "row": float(r), "col": float(c), "r": float(rr)})
    # assign each material to the closest unused insert
    out = {}
    for f in sorted(found, key=lambda x: x["hu"]):
        name = min(table, key=lambda k: abs(table[k] - f["hu"]))
        if abs(table[name] - f["hu"]) > max(80.0, 0.25 * abs(table[name])) or name == "water":
            continue
        if name not in out or abs(table[name] - f["hu"]) < abs(table[name] - out[name]["hu"]):
            out[name] = {**f, "name": name}
    return out, bkg


def _uniformity(img, ph, px):
    roi_r = min(np.sqrt(400 / np.pi) / px, ph.radius_px * 0.15)
    c_mean, c_sd = roi_stats(img, circle_mask(img.shape, ph.row, ph.col, roi_r))
    off = ph.radius_px - roi_r - 10 / px
    rois = [ROI("circle", f"C {c_mean:.1f}", ph.row, ph.col, roi_r)]
    devs = []
    for name, dr, dc in (("12", -1, 0), ("3", 0, 1), ("6", 1, 0), ("9", 0, -1)):
        r, c = ph.row + dr * off, ph.col + dc * off
        m, _ = roi_stats(img, circle_mask(img.shape, r, c, roi_r))
        devs.append(abs(m - c_mean))
        rois.append(ROI("circle", f"{name}: {m:.1f}", r, c, roi_r))
    return c_mean, c_sd, float(max(devs)), rois


def _uniform_score(img, ph, px) -> float:
    """Spread of local means inside the phantom (lower = more uniform)."""
    inner = circle_mask(img.shape, ph.row, ph.col, ph.radius_px * 0.8)
    sm = ndimage.uniform_filter(img, size=max(3, int(8 / px)))
    v = sm[inner]
    return float(np.percentile(v, 99.5) - np.percentile(v, 0.5))


def _cnr(img, ph, px, rod_mm):
    """CNR of the largest low-contrast rod: the brightest smoothed disk of the rod's size."""
    rod_r = rod_mm / 2 / px
    inner = circle_mask(img.shape, ph.row, ph.col, ph.radius_px * 0.8 - rod_r)
    k = np.zeros((int(2 * rod_r * 0.7) | 1,) * 2)
    yy, xx = np.mgrid[:k.shape[0], :k.shape[1]] - k.shape[0] // 2
    k[(yy ** 2 + xx ** 2) <= (k.shape[0] // 2) ** 2] = 1
    sm = ndimage.convolve(img, k / k.sum(), mode="nearest")
    bkg_ring = inner & ~circle_mask(img.shape, ph.row, ph.col, ph.radius_px * 0.15)
    med = float(np.median(sm[inner]))
    dev = np.where(inner, sm - med, -np.inf)
    r, c = np.unravel_index(int(np.argmax(dev)), dev.shape)
    rod_mean, _ = roi_stats(img, circle_mask(img.shape, r, c, rod_r * 0.6))
    # background ROI of the same size next to the rod, towards the centre
    vec = np.array([ph.row - r, ph.col - c])
    vec = vec / (np.linalg.norm(vec) or 1)
    br, bc = r + vec[0] * rod_r * 2.6, c + vec[1] * rod_r * 2.6
    b_mean, b_sd = roi_stats(img, circle_mask(img.shape, br, bc, rod_r * 0.6))
    _ = bkg_ring
    cnr = abs(rod_mean - b_mean) / b_sd if b_sd > 0 else None
    rois = [ROI("circle", f"rod {rod_mean:.1f}", float(r), float(c), rod_r * 0.6),
            ROI("circle", f"bkg {b_mean:.1f}", float(br), float(bc), rod_r * 0.6)]
    return cnr, rois


def analyze(images: dict, params: dict) -> AnalysisResult:
    model = (params or {}).get("phantom", "acr")
    if model not in PRESETS:
        raise AnalysisError(f"Unknown CT phantom '{model}' (use one of {', '.join(PRESETS)})")
    p = {**PRESETS[model], **(params or {})}
    table = MATERIALS[p["family"]]
    datasets = pick_series(images.get("main") or next(iter(images.values()), []))
    if not datasets:
        raise AnalysisError("No images")
    datasets = sorted(datasets, key=_z)
    slices = []
    for ds in datasets:
        img = pixel_array(ds)
        sr, sc = pixel_spacing(ds)
        px = (sr + sc) / 2
        try:
            ph = find_phantom(img, bright=True)
        except AnalysisError:
            continue
        if abs(2 * ph.radius_px * px - p["diameter_mm"]) > 0.25 * p["diameter_mm"]:
            continue
        slices.append({"ds": ds, "img": img, "px": px, "sp": (sr, sc), "ph": ph, "z": _z(ds)})
    if not slices:
        raise AnalysisError(f"No slice shows a {p['diameter_mm']} mm phantom - wrong phantom or protocol?")

    notes = []
    # 1. sensitometry module
    best = None
    for s in slices:
        ins, bkg = _inserts(s["img"], s["ph"], s["px"], p["insert_mm"], table)
        score = len(ins) + (2 if "air" in ins else 0) + (2 if ("bone" in ins or "teflon" in ins) else 0)
        if best is None or score > best[0]:
            best = (score, s, ins, bkg)
    _, sens, ins, bkg = best
    if "air" not in ins:
        raise AnalysisError("Could not find the sensitometry module (no air insert found)")
    metrics: dict[str, float | None] = {f"{k}_hu": None for k in table if k != "water"}
    rois = []
    for name, f in ins.items():
        metrics[f"{name}_hu"] = f["hu"]
        rois.append(ROI("circle", f"{name} {f['hu']:.0f}", f["row"], f["col"], f["r"] * 0.6))
    missing = [k for k in table if k != "water" and k not in ins]
    if missing:
        notes.append(f"Inserts not found: {', '.join(missing)}")
    if p["family"] == "acr":
        sph = sens["ph"]
        wr = min(np.sqrt(200 / np.pi) / sens["px"], sph.radius_px * 0.1)
        off = p.get("acr_water_insert_mm")
        if off:
            wrow, wcol = sph.row + float(off[0]) / sens["px"], sph.col + float(off[1]) / sens["px"]
            label = "water insert"
        else:
            wrow, wcol = sph.row, sph.col
            label = "module 1 background"
            notes.append("Water CT number is from the module 1 background (water-equivalent), a surrogate for the "
                         "ACR water insert. Set params.acr_water_insert_mm to measure the insert itself.")
        metrics["water_hu"], _ = roi_stats(sens["img"], circle_mask(sens["img"].shape, wrow, wcol, wr))
        rois.append(ROI("circle", f"{label} {metrics['water_hu']:.1f}", wrow, wcol, wr))

    # 2. uniformity module: most uniform slice at least 2 insert-diameters away from module 1
    far = [s for s in slices if abs(s["z"] - sens["z"]) >= 20] or slices
    uni = min(far, key=lambda s: _uniform_score(s["img"], s["ph"], s["px"]))
    c_mean, c_sd, umax, urois = _uniformity(uni["img"], uni["ph"], uni["px"])
    metrics["noise_sd"], metrics["uniformity_max"] = c_sd, umax
    if p["family"] == "catphan":
        metrics["water_hu"] = c_mean
    ph = uni["ph"]
    air = float(np.median(uni["img"][~ndimage.binary_dilation(ph.mask, iterations=5)]))
    level = (c_mean + air) / 2
    ext = ph.radius_px * 1.3
    try:
        d_h = profile_length(uni["img"], ph.row, ph.col - ext, ph.row, ph.col + ext, uni["sp"], level)
        d_v = profile_length(uni["img"], ph.row - ext, ph.col, ph.row + ext, ph.col, uni["sp"], level)
        metrics["phantom_diameter_mm"] = (d_h + d_v) / 2
    except AnalysisError:
        metrics["phantom_diameter_mm"] = None

    # 3. low-contrast module at its nominal offset (direction: away from the uniformity module side
    #    for Catphan, towards it for ACR - simply try both and keep the slice with the strongest rod)
    lc_panel = None
    metrics["cnr"] = None
    off = float(p["low_contrast_offset_mm"])
    cands = []
    for sign in (1, -1):
        target = sens["z"] + sign * off
        near = min(slices, key=lambda s: abs(s["z"] - target))
        if abs(near["z"] - target) <= 6 and near is not uni and near is not sens:
            cands.append(near)
    if p["family"] == "acr" and cands:
        # ACR order is 1-2-3-4: module 2 lies between module 1 and module 3
        cands.sort(key=lambda s: abs(s["z"] - uni["z"]))
    best_lc = None
    for s in cands[:1] if p["family"] == "acr" else cands:
        cnr, lrois = _cnr(s["img"], s["ph"], s["px"], p["rod_mm"])
        if cnr is not None and (best_lc is None or cnr > best_lc[0]):
            best_lc = (cnr, s, lrois)
    if best_lc:
        metrics["cnr"] = best_lc[0]
        lc_panel = ("Low contrast", best_lc[1]["img"], best_lc[2])
    else:
        notes.append("Low-contrast module not found at the expected position")

    ds0 = sens["ds"]
    kvp = getattr(ds0, "KVP", None)
    ctdi = getattr(ds0, "CTDIvol", None)
    metrics["kvp"] = float(kvp) if kvp not in (None, "") else None
    metrics["ctdivol"] = float(ctdi) if ctdi not in (None, "") else None
    extra = [("Uniformity / noise", uni["img"], urois)]
    if lc_panel:
        extra.append(lc_panel)
    return AnalysisResult(metrics=metrics, rois=rois, image=sens["img"], notes=notes,
                          extra_panels=extra, title="CT number / sensitometry",
                          extra={"n_slices": len(datasets), "phantom": model})
