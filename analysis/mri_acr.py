"""MRI weekly QC on the ACR large, medium or small phantom (params.phantom).

Image roles (set in the protocol's `images:` rules):
  axial      the 11-slice axial ACR series (required)
  localizer  the sagittal localizer (optional, used for length and table position)

Automated measurements (following the ACR MRI QC manual methods where they exist):
  center_frequency_hz      ImagingFrequency from the header
  transmit_gain            vendor header: params.transmit_gain_tag, else GE (0019,1094),
                           else Siemens CSA "flReferenceAmplitude"
  diameter_*_mm            geometric accuracy on slice 5: H, V and both diagonals at 50 % signal
  piu_percent              percent integral uniformity, slice 7, 195 cm^2 ROI, 1 cm^2 min / max
  ghosting_ratio           percent-signal ghosting, slice 7, 4 background ROIs (10 cm^2, 4:1)
  snr                      0.655 * mean(large ROI) / SD(background corners)
  resolution_ul_mm         high-contrast spatial resolution, slice 1: smallest hole array (1.1 /
  resolution_lr_mm         1.0 / 0.9 mm) with one row (UL, left-right) or column (LR, up-down)
                           of 4 holes resolved. Insert geometry is configurable (params.resolution).
  localizer_length_mm      phantom length on the sagittal localizer (ACR: 148 mm)
  table_si_offset_mm       phantom centre vs isocentre along the bore, from the localizer
  table_ap_offset_mm       phantom centre vs isocentre anterior-posterior, from the localizer
  table_rl_offset_mm       phantom centre vs isocentre left-right, from axial slice 1
"""
from __future__ import annotations

import re

import numpy as np
from scipy import ndimage, signal

from .common import (
    ROI, AnalysisError, AnalysisResult, circle_mask, disk_kernel, find_phantom, latest_image,
    pick_series, pixel_array, pixel_spacing, profile_length, rect_mask, roi_stats,
)

VERSION = "mri_acr/1.2"

# ACR phantom presets (ACR MRI accreditation phantom test guidance: large/medium 2022,
# small phantom guidance). Choose with params.phantom: large | medium | small; any key can
# be overridden in the protocol params.
#
# The resolution-insert position is approximate (scaled from the large phantom) and in mm
# relative to the phantom centre (row offset positive = down on a standard axial display).
# Check the slice 1 overlay on your own images and override params.resolution if needed.
PRESETS = {
    "large":  {"diameter_mm": 190.0, "length_mm": 148.0, "n_slices": 11, "geometry_slice": 5,
               "uniformity_slice": 7, "piu_roi_cm2": 200.0, "ghost_roi_cm2": 10.0, "ghost_aspect": 4.0,
               "hole_sizes_mm": [1.1, 1.0, 0.9]},
    "medium": {"diameter_mm": 165.0, "length_mm": 134.0, "n_slices": 11, "geometry_slice": 5,
               "uniformity_slice": 7, "piu_roi_cm2": 160.0, "ghost_roi_cm2": 10.0, "ghost_aspect": 4.0,
               "hole_sizes_mm": [1.1, 1.0, 0.9, 0.8]},
    "small":  {"diameter_mm": 100.0, "length_mm": 100.0, "n_slices": 7, "geometry_slice": 3,
               "uniformity_slice": 4, "piu_roi_cm2": 55.0, "ghost_roi_cm2": 3.0, "ghost_aspect": 8.0,
               "hole_sizes_mm": [0.9, 0.8, 0.7]},
}


def settings(params: dict) -> dict:
    """Merge the phantom preset with protocol params; returns a full settings dict."""
    name = str(params.get("phantom", "large")).lower()
    if name not in PRESETS:
        raise AnalysisError(f"Unknown ACR phantom size '{name}' (use large, medium or small)")
    st = {"phantom": name, **PRESETS[name]}
    st.update({k: v for k, v in params.items() if k not in ("resolution", "phantom")})
    scale = st["diameter_mm"] / 190.0
    dmax = max(st["hole_sizes_mm"])
    rp = {
        "slice": 1,
        "hole_sizes_mm": st["hole_sizes_mm"],
        "insert_offset_mm": [28.0 * scale, 0.0],
        "pair_spacing_mm": max(22.0 * scale, 2 * (6.5 * dmax + 0.5) + 2),
        "threshold": 0.08,   # min peak prominence of each hole, as a fraction of water-plate contrast
        "search_mm": 12.0 * max(scale, 0.6),
    }
    rp.update(params.get("resolution") or {})
    st["resolution"] = rp
    return st


RES_DEFAULTS = settings({})["resolution"]   # large phantom, kept for reference


# ----------------------------------------------------------------------------- helpers
def _sort_slices(datasets: list) -> list:
    if all(getattr(d, "InstanceNumber", None) not in (None, "") for d in datasets):
        return sorted(datasets, key=lambda d: int(d.InstanceNumber))

    def key(ds):
        ipp = getattr(ds, "ImagePositionPatient", None)
        iop = getattr(ds, "ImageOrientationPatient", None)
        if ipp is not None and iop is not None:
            normal = np.cross(np.array(iop[:3], float), np.array(iop[3:], float))
            return float(np.dot(normal, np.array(ipp, float)))
        return 0.0
    return sorted(datasets, key=key)


def _pick(slices: list, one_based: int):
    if len(slices) >= one_based:
        return slices[one_based - 1], one_based - 1
    i = len(slices) // 2
    return slices[i], i


def _tag_value(ds, tag: str):
    group, elem = (int(x, 16) for x in tag.replace("(", "").replace(")", "").split(","))
    v = ds[group, elem].value
    if isinstance(v, (list, tuple)):
        v = v[0]
    if isinstance(v, bytes):
        v = v.decode(errors="ignore").strip("\x00 ")
    return float(v)


def transmit_gain(ds, params: dict) -> tuple[float | None, str]:
    tag = params.get("transmit_gain_tag")
    if tag:
        try:
            return _tag_value(ds, tag), f"tag {tag}"
        except Exception:
            return None, f"tag {tag} not found"
    manu = str(getattr(ds, "Manufacturer", "")).upper()
    if "GE" in manu:
        try:
            return _tag_value(ds, "0019,1094"), "GE (0019,1094)"
        except Exception:
            pass
    if "SIEMENS" in manu:
        for t in ((0x0029, 0x1020), (0x0029, 0x1120)):
            if t in ds:
                raw = ds[t].value
                text = raw.decode("latin-1", errors="ignore") if isinstance(raw, bytes) else str(raw)
                m = re.search(r"flReferenceAmplitude\s*=\s*([0-9.]+)", text)
                if m:
                    return float(m.group(1)), "Siemens reference amplitude"
    return None, "no transmit gain tag known for this vendor (set params.transmit_gain_tag)"


def pixel_to_patient(ds, row: float, col: float) -> np.ndarray:
    ipp = np.array(ds.ImagePositionPatient, float)
    iop = np.array(ds.ImageOrientationPatient, float)
    sr, sc = pixel_spacing(ds)
    return ipp + iop[:3] * sc * col + iop[3:] * sr * row


# ----------------------------------------------------------------- spatial resolution
def _array_layout(rp: dict):
    """Yield (size, kind, centre_mm, hole_centres_mm[4x4x2]) relative to the insert centre."""
    for k, d in enumerate(rp["hole_sizes_mm"]):
        cx = (k - (len(rp["hole_sizes_mm"]) - 1) / 2) * rp["pair_spacing_mm"]
        off = 3.5 * d + 0.5
        for kind, sgn in (("ul", -1), ("lr", 1)):
            c = np.array([sgn * off, cx + sgn * off])
            ii, jj = np.meshgrid(np.arange(4) - 1.5, np.arange(4) - 1.5, indexing="ij")
            holes = np.stack([c[0] + ii * 2 * d, c[1] + jj * 2 * d], axis=-1)
            yield d, kind, c, holes


def _plate_extent(rp: dict) -> tuple[float, float]:
    half_w = rp["pair_spacing_mm"] * (len(rp["hole_sizes_mm"]) - 1) / 2 + 7.5 * max(rp["hole_sizes_mm"]) + 2
    half_h = 7.5 * max(rp["hole_sizes_mm"]) + 2
    return half_h, half_w


def resolution_template(rp: dict, px: float, margin_mm: float = 5.0) -> np.ndarray:
    """Water = 1, plastic plate = 0, holes = 1, sampled on the image pixel grid (centre = insert centre)."""
    hh, hw = _plate_extent(rp)
    nr, nc = int(np.ceil((hh + margin_mm) / px)), int(np.ceil((hw + margin_mm) / px))
    yy, xx = np.mgrid[-nr: nr + 1, -nc: nc + 1] * px
    t = np.ones(yy.shape)
    t[(np.abs(yy) <= hh) & (np.abs(xx) <= hw)] = 0
    for d, _, _, holes in _array_layout(rp):
        for r, c in holes.reshape(-1, 2):
            t[(yy - r) ** 2 + (xx - c) ** 2 <= (d / 2) ** 2] = 1
    return t


def analyze_resolution(img: np.ndarray, sr: float, sc: float, ph, rp: dict):
    px = (sr + sc) / 2
    tmpl = resolution_template(rp, px)
    exp_r = ph.row + rp["insert_offset_mm"][0] / sr
    exp_c = ph.col + rp["insert_offset_mm"][1] / sc
    sh = int(rp["search_mm"] / px)
    tr, tc = tmpl.shape[0] // 2, tmpl.shape[1] // 2
    r0, c0 = int(round(exp_r)) - tr - sh, int(round(exp_c)) - tc - sh
    win = img[max(r0, 0): r0 + tmpl.shape[0] + 2 * sh, max(c0, 0): c0 + tmpl.shape[1] + 2 * sh]
    if r0 < 0 or c0 < 0 or win.shape[0] < tmpl.shape[0] or win.shape[1] < tmpl.shape[1]:
        raise AnalysisError("Resolution insert search window falls outside the image")
    corr = signal.correlate(win - win.mean(), tmpl - tmpl.mean(), mode="valid", method="fft")
    pr, pc = np.unravel_index(int(np.argmax(corr)), corr.shape)
    ins_r, ins_c = r0 + pr + tr, c0 + pc + tc   # registered insert centre (px)

    hh, hw = _plate_extent(rp)
    water = float(np.median(img[rect_mask(img.shape, ins_r - (hh + 3.5) / sr, ins_c, 3 / sr, hw / sc)]))
    # plate signal: the strip between the UL and LR arrays of the middle pair is solid plastic
    plate = float(np.median(img[rect_mask(img.shape, ins_r + (hh - 1.0) / sr, ins_c - (hw - 2.5) / sc,
                                          1.5 / sr, 2 / sc)]))
    contrast = water - plate
    if contrast <= 0:
        raise AnalysisError("Resolution insert not found (no contrast between plate and water)")

    resolved = {"ul": [], "lr": []}
    rois = []
    prom = rp["threshold"] * contrast
    for d, kind, centre, holes in _array_layout(rp):
        # UL array: rows of holes, resolution left-right. LR array: columns, resolution up-down.
        lines = holes if kind == "ul" else holes.transpose(1, 0, 2)
        ok_any, best = False, 0
        for line in lines:
            # profile along the native pixel grid, on the pixel rows/cols nearest the hole line
            if kind == "ul":
                across = ins_r + line[0, 0] / sr
                a0, a1 = ins_c + (line[0, 1] - d) / sc, ins_c + (line[-1, 1] + d) / sc
            else:
                across = ins_c + line[0, 1] / sc
                a0, a1 = ins_r + (line[0, 0] - d) / sr, ins_r + (line[-1, 0] + d) / sr
            lo, hi = int(np.floor(a0)), int(np.ceil(a1)) + 1
            for k in (-1, 0, 1):
                i = int(round(across)) + k
                prof = img[i, lo:hi] if kind == "ul" else img[lo:hi, i]
                peaks, _ = signal.find_peaks(prof, prominence=prom)
                best = max(best, len(peaks))
                period_px = 2 * d / (sc if kind == "ul" else sr)
                # 4 peaks at the hole pitch; aliased patterns give the wrong spacing
                if len(peaks) == 4 and np.all(np.abs(np.diff(peaks) - period_px) <= 0.75):
                    ok_any = True
        if ok_any:
            resolved[kind].append(d)
        r, c = ins_r + centre[0] / sr, ins_c + centre[1] / sc
        rois.append(ROI("rect", f"{d:g} {kind.upper()} {'ok' if ok_any else 'X'}", r, c,
                        height=8 * d / sr, width=8 * d / sc, status="pass" if ok_any else "fail"))
    worse = round(max(rp["hole_sizes_mm"]) + 0.1, 3)  # "not even the largest array resolved"
    out = {
        "resolution_ul_mm": min(resolved["ul"]) if resolved["ul"] else worse,
        "resolution_lr_mm": min(resolved["lr"]) if resolved["lr"] else worse,
    }
    return out, rois


# ----------------------------------------------------------------------- localizer
def analyze_localizer(ds, params: dict):
    img = pixel_array(ds)
    sr, sc = pixel_spacing(ds)
    ph = find_phantom(img, bright=True)
    level = float(img[ndimage.binary_erosion(ph.mask, iterations=4)].mean()) / 2
    iop = np.array(getattr(ds, "ImageOrientationPatient", [0, 1, 0, 0, 0, -1]), float)
    # which image axis runs along the bore (patient z)?
    si_axis_is_cols = abs(iop[2]) > abs(iop[5])
    ext = ph.radius_px * 1.6
    if si_axis_is_cols:
        length = profile_length(img, ph.row, ph.col - ext, ph.row, ph.col + ext, (sr, sc), level)
        line = ROI("line", f"L {length:.1f} mm", ph.row, ph.col - length / sc / 2,
                   row2=ph.row, col2=ph.col + length / sc / 2)
    else:
        length = profile_length(img, ph.row - ext, ph.col, ph.row + ext, ph.col, (sr, sc), level)
        line = ROI("line", f"L {length:.1f} mm", ph.row - length / sr / 2, ph.col,
                   row2=ph.row + length / sr / 2, col2=ph.col)
    metrics = {"localizer_length_mm": length}
    rois = [line, ROI("point", "phantom centre", ph.row, ph.col)]
    if getattr(ds, "ImagePositionPatient", None) is not None and getattr(ds, "ImageOrientationPatient", None):
        p = pixel_to_patient(ds, ph.row, ph.col)
        exp = params.get("expected_centre_mm") or [0.0, 0.0, 0.0]
        metrics["table_si_offset_mm"] = float(p[2] - exp[2])
        metrics["table_ap_offset_mm"] = float(p[1] - exp[1])
        # image centre marker = isocentre projection when the localizer is centred on it
        iso = np.linalg.lstsq(np.stack([iop[:3] * sc, iop[3:] * sr], axis=1),
                              np.array(exp, float) - np.array(ds.ImagePositionPatient, float), rcond=None)[0]
        rois.append(ROI("point", "isocentre", float(iso[1]), float(iso[0]), status="warn"))
    return metrics, img, rois


# --------------------------------------------------------------------------- main
def analyze(images: dict, params: dict) -> AnalysisResult:
    st = settings(params)
    params = st
    axial = pick_series(images.get("axial") or images.get("main"))
    if not axial:
        raise AnalysisError("No axial ACR series received")
    slices = _sort_slices(axial)
    notes = []
    if len(slices) != st["n_slices"]:
        notes.append(f"Axial series has {len(slices)} slices (ACR {st['phantom']} phantom protocol uses "
                     f"{st['n_slices']})")

    # ---------------- Geometric accuracy (slice 5) -----------------
    gds, gi = _pick(slices, int(st["geometry_slice"]))
    gimg = pixel_array(gds)
    sr, sc = pixel_spacing(gds)
    gph = find_phantom(gimg, bright=True)
    measured = 2 * gph.radius_px * (sr + sc) / 2
    if abs(measured - st["diameter_mm"]) > 0.12 * st["diameter_mm"]:
        guess = min(PRESETS, key=lambda k: abs(PRESETS[k]["diameter_mm"] - measured))
        raise AnalysisError(
            f"Phantom measures ~{measured:.0f} mm but the protocol expects the ACR {st['phantom']} phantom "
            f"({st['diameter_mm']:.0f} mm). This looks like the {guess} phantom - check routing / protocol.")
    level = float(gimg[ndimage.binary_erosion(gph.mask, iterations=5)].mean()) / 2
    ext = gph.radius_px * 1.35
    d = ext / np.sqrt(2)
    lines = {
        "diameter_h_mm": (gph.row, gph.col - ext, gph.row, gph.col + ext),
        "diameter_v_mm": (gph.row - ext, gph.col, gph.row + ext, gph.col),
        "diameter_d1_mm": (gph.row - d, gph.col - d, gph.row + d, gph.col + d),
        "diameter_d2_mm": (gph.row - d, gph.col + d, gph.row + d, gph.col - d),
    }
    diam = {k: profile_length(gimg, *v, (sr, sc), level) for k, v in lines.items()}
    groi = []
    for k, (r0, c0, r1, c1) in lines.items():
        frac = diam[k] / (np.hypot((r1 - r0) * sr, (c1 - c0) * sc))
        mr, mc = (r0 + r1) / 2, (c0 + c1) / 2
        groi.append(ROI("line", f"{diam[k]:.1f}", mr - (mr - r0) * frac, mc - (mc - c0) * frac,
                        row2=mr + (r1 - mr) * frac, col2=mc + (c1 - mc) * frac))

    # ---------------- Uniformity / ghosting / SNR (slice 7) -------------
    uds, ui = _pick(slices, int(st["uniformity_slice"]))
    img = pixel_array(uds)
    sr, sc = pixel_spacing(uds)
    px = (sr + sc) / 2
    ph = find_phantom(img, bright=True)

    large_r = min(np.sqrt(st["piu_roi_cm2"] * 100 / np.pi) / px, ph.radius_px * 0.92)
    large = circle_mask(img.shape, ph.row, ph.col, large_r)
    s_mean, _ = roi_stats(img, large)
    small_r = np.sqrt(100 / np.pi) / px                               # 1 cm^2
    smooth = ndimage.convolve(img, disk_kernel(small_r), mode="nearest")
    allowed = circle_mask(img.shape, ph.row, ph.col, large_r - small_r)
    vals = smooth[allowed]
    hi, lo = float(vals.max()), float(vals.min())
    piu = 100.0 * (1 - (hi - lo) / (hi + lo)) if (hi + lo) else None
    idx = np.flatnonzero(allowed.ravel())
    hr, hc = np.unravel_index(idx[int(np.argmax(vals))], img.shape)
    lr, lc = np.unravel_index(idx[int(np.argmin(vals))], img.shape)
    rois = [
        ROI("circle", f"S {s_mean:.0f}", ph.row, ph.col, large_r),
        ROI("circle", f"max {hi:.0f}", float(hr), float(hc), small_r),
        ROI("circle", f"min {lo:.0f}", float(lr), float(lc), small_r),
    ]

    g_area, g_asp = st["ghost_roi_cm2"] * 100, st["ghost_aspect"]
    long_px, short_px = np.sqrt(g_area * g_asp) / px, np.sqrt(g_area / g_asp) / px
    rows, cols = img.shape
    top_gap, bot_gap = ph.row - ph.radius_px, rows - (ph.row + ph.radius_px)
    left_gap, right_gap = ph.col - ph.radius_px, cols - (ph.col + ph.radius_px)
    min_gap = min(top_gap, bot_gap, left_gap, right_gap)
    if min_gap < 6:
        raise AnalysisError("Phantom fills the field of view - no room for ghosting ROIs")
    short, long_ = min(short_px, min_gap * 0.6), min(long_px, ph.radius_px * 1.6)
    ghost = {}
    for name, r, c, h, w in (
        ("T", top_gap / 2, ph.col, short, long_), ("B", rows - bot_gap / 2, ph.col, short, long_),
        ("L", ph.row, left_gap / 2, long_, short), ("R", ph.row, cols - right_gap / 2, long_, short),
    ):
        ghost[name], _ = roi_stats(img, rect_mask(img.shape, r, c, h, w))
        rois.append(ROI("rect", f"{name} {ghost[name]:.1f}", r, c, height=h, width=w))
    ghosting = abs(((ghost["T"] + ghost["B"]) - (ghost["L"] + ghost["R"])) / (2 * s_mean))

    csz = max(min(min_gap * 0.5, 15 / px), 4)
    bg = []
    for r, c in ((csz, csz), (csz, cols - csz), (rows - csz, csz), (rows - csz, cols - csz)):
        bg.append(img[rect_mask(img.shape, r, c, csz, csz)])
        rois.append(ROI("rect", "bg", r, c, height=csz, width=csz))
    bg_sd = float(np.concatenate(bg).std(ddof=1))
    snr = 0.655 * s_mean / bg_sd if bg_sd > 0 else None

    metrics = {
        "center_frequency_hz": float(uds.ImagingFrequency) * 1e6
        if getattr(uds, "ImagingFrequency", None) not in (None, "") else None,
        **diam,
        "piu_percent": piu,
        "ghosting_ratio": float(ghosting),
        "snr": snr,
    }
    tg, tg_src = transmit_gain(uds, params)
    metrics["transmit_gain"] = tg
    if tg is None:
        notes.append(f"Transmit gain: {tg_src}")

    panels = [(f"Slice {gi + 1}: geometric accuracy", gimg, groi)]

    # ---------------- Spatial resolution (slice 1) ------------------
    rp = st["resolution"]
    rds, ri = _pick(slices, int(rp["slice"]))
    rimg = pixel_array(rds)
    rsr, rsc = pixel_spacing(rds)
    rph = find_phantom(rimg, bright=True)
    try:
        res, rroi = analyze_resolution(rimg, rsr, rsc, rph, rp)
        metrics.update(res)
        panels.append((f"Slice {ri + 1}: high-contrast resolution", rimg, rroi))
    except AnalysisError as exc:
        notes.append(f"Spatial resolution: {exc}")

    # table left-right offset from the axial slice 1 phantom centre
    if getattr(rds, "ImagePositionPatient", None) is not None and getattr(rds, "ImageOrientationPatient", None):
        exp = params.get("expected_centre_mm") or [0.0, 0.0, 0.0]
        metrics["table_rl_offset_mm"] = float(pixel_to_patient(rds, rph.row, rph.col)[0] - exp[0])

    # ---------------- Sagittal localizer ------------------
    loc = latest_image(images.get("localizer"))
    if loc is not None:
        try:
            lm, limg, lroi = analyze_localizer(loc, params)
            metrics.update(lm)
            panels.append(("Sagittal localizer: length and table position", limg, lroi))
        except AnalysisError as exc:
            notes.append(f"Localizer: {exc}")
    else:
        notes.append("No sagittal localizer received (length / table position not measured)")

    return AnalysisResult(
        metrics=metrics, rois=rois, image=img, notes=notes,
        title=f"Slice {ui + 1}: uniformity, ghosting, SNR",
        extra_panels=panels,
        extra={"geometry_slice_index": gi, "uniformity_slice_index": ui, "n_slices": len(slices)},
    )
