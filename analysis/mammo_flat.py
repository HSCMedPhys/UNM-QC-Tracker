"""Flat-field (4 cm acrylic) uniformity and artifact analysis for digital mammography.

Designed for the weekly Hologic-style acrylic flat-field exposure but works for any
uniform-attenuator image. All metrics are computed inside the attenuator region, shrunk
by `border_mm` to stay away from the chest-wall edge, paddle and collimation edges.

  flat_snr                       mean / SD in a 10 x 10 mm ROI at the image centre
  flat_mean_deviation_percent    max |ROI mean - global mean| / global mean (10 mm ROI grid)
  flat_snr_deviation_percent     max |ROI SNR - mean SNR| / mean SNR (EUREF-style)
  flat_local_nonuniformity_percent  max difference between neighbouring ROI means
  flat_artifact_count            number of blob-like artifacts (dust, detector defects, ...)
  flat_artifact_max_percent      strongest blob artifact contrast vs local background
  flat_line_artifact_count       rows / columns whose mean deviates more than `line_z` sigma
  flat_line_artifact_percent     strongest line artifact contrast
  flat_bad_pixels                isolated pixels more than `pixel_z` sigma from their surroundings

Parameters (protocol params.flat): border_mm (10), roi_mm (10), background_mm (5),
blob_mm (1.0), blob_z (5), line_z (6), pixel_z (10), detector_offset (0).
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage

from .common import ROI, AnalysisError, otsu_threshold, pixel_array, pixel_spacing

DEFAULTS = {"border_mm": 10.0, "roi_mm": 10.0, "background_mm": 5.0, "blob_mm": 1.0,
            "blob_z": 5.0, "line_z": 6.0, "pixel_z": 10.0, "detector_offset": 0.0}


def _region(img: np.ndarray) -> np.ndarray:
    thr = otsu_threshold(img)
    lo, hi = img[img <= thr], img[img > thr]
    if lo.size == 0 or hi.size == 0 or abs(hi.mean() - lo.mean()) < 0.15 * abs(hi.mean()):
        return np.ones(img.shape, bool)  # acrylic covers the whole image
    cr, cc = img.shape[0] // 2, img.shape[1] // 2
    m = img > thr if img[cr, cc] > thr else img <= thr
    lab, _ = ndimage.label(ndimage.binary_opening(m, iterations=3))
    k = lab[cr, cc]
    if k == 0:
        raise AnalysisError("Image centre is not on the acrylic")
    return ndimage.binary_fill_holes(lab == k)


def _robust_sd(v: np.ndarray) -> float:
    v = v[np.isfinite(v)]
    return float(1.4826 * np.median(np.abs(v - np.median(v)))) if v.size else 0.0


def _masked_smooth(img, mask, sigma):
    num = ndimage.gaussian_filter(np.where(mask, img, 0.0), sigma)
    den = ndimage.gaussian_filter(mask.astype(float), sigma)
    return num / np.maximum(den, 1e-6)


def analyze_flat(ds, params: dict):
    p = {**DEFAULTS, **(params or {})}
    img = pixel_array(ds) - float(p["detector_offset"])
    sr, sc = pixel_spacing(ds)
    px = (sr + sc) / 2

    region = _region(img)
    # erode by distance so the border is the same in mm on every side
    dist = ndimage.distance_transform_edt(np.pad(region, 1))[1:-1, 1:-1] * px
    roi = dist >= p["border_mm"]
    if roi.sum() < (30 / px) ** 2:
        raise AnalysisError("Acrylic region too small to analyse")

    # ---------------- bad pixels (found first, then removed from the other analyses) ----
    local = ndimage.median_filter(img, size=3)
    resid = img - local
    sigma_px = _robust_sd(resid[roi])
    bad = roi & (np.abs(resid) > p["pixel_z"] * sigma_px)
    lab_b, nb = ndimage.label(bad)
    sizes = ndimage.sum(bad, lab_b, range(1, nb + 1)) if nb else np.array([])
    bad_pixels = int((sizes <= 2).sum())
    img = np.where(bad, local, img)

    bg = _masked_smooth(img, region, p["background_mm"] / px)
    hp = np.where(region, img - bg, 0.0)
    bg_mean = float(bg[roi].mean())
    rois: list[ROI] = []
    for lb in range(1, min(nb, 50) + 1):
        rr, cc0 = ndimage.center_of_mass(lab_b == lb)
        rois.append(ROI("circle", "pixel", float(rr), float(cc0), 10, status="warn"))

    # ---------------- ROI grid uniformity ----------------
    n = max(int(round(p["roi_mm"] / px)), 4)
    rows, cols = np.where(roi)
    r0, r1, c0, c1 = rows.min(), rows.max(), cols.min(), cols.max()
    means = np.full(((r1 - r0) // n, (c1 - c0) // n), np.nan)
    snrs = np.full_like(means, np.nan)
    for i in range(means.shape[0]):
        for j in range(means.shape[1]):
            rs, cs = slice(r0 + i * n, r0 + (i + 1) * n), slice(c0 + j * n, c0 + (j + 1) * n)
            if roi[rs, cs].all():
                block = img[rs, cs]
                means[i, j] = block.mean()
                sd = block.std(ddof=1)
                snrs[i, j] = block.mean() / sd if sd > 0 else np.nan
    if np.isfinite(means).sum() < 4:
        raise AnalysisError("Not enough ROIs fit inside the acrylic region")
    gmean, gsnr = np.nanmean(means), np.nanmean(snrs)
    dev = np.abs(means - gmean) / gmean * 100
    snr_dev = np.abs(snrs - gsnr) / gsnr * 100
    neigh = []
    for a, b in ((means[1:, :], means[:-1, :]), (means[:, 1:], means[:, :-1])):
        d = np.abs(a - b) / gmean * 100
        neigh.append(np.nanmax(d) if np.isfinite(d).any() else 0.0)
    i, j = np.unravel_index(int(np.nanargmax(dev)), dev.shape)
    rois.append(ROI("rect", f"max dev {dev[i, j]:.1f}%", r0 + (i + 0.5) * n, c0 + (j + 0.5) * n,
                    height=n, width=n, status="warn"))

    cr, cc = img.shape[0] // 2, img.shape[1] // 2
    centre = img[cr - n // 2: cr + n // 2, cc - n // 2: cc + n // 2]
    flat_snr = float(centre.mean() / centre.std(ddof=1)) if centre.size > 4 else None
    rois.append(ROI("rect", f"SNR {flat_snr:.0f}" if flat_snr else "SNR", cr, cc, height=n, width=n))

    # ---------------- blob artifacts ----------------
    k = max(int(round(p["blob_mm"] / px)), 1)
    hs = ndimage.uniform_filter(hp, size=k)
    sigma_s = _robust_sd(hs[roi])
    z = np.where(roi, hs / sigma_s if sigma_s > 0 else 0.0, 0.0)
    lab, nlab = ndimage.label(np.abs(z) > p["blob_z"])
    blobs, max_blob = 0, 0.0
    min_area = max(k * k // 2, 2)
    if nlab:
        areas = ndimage.sum(np.ones_like(z), lab, range(1, nlab + 1))
        for idx, area in enumerate(areas, start=1):
            if area < min_area:
                continue
            comp = lab == idx
            contrast = float(np.abs(hs[comp]).max()) / bg_mean * 100
            blobs += 1
            max_blob = max(max_blob, contrast)
            (rr, cc2) = ndimage.center_of_mass(comp)
            rad = max(np.sqrt(area / np.pi) * 3, 12)
            if blobs <= 50:
                rois.append(ROI("circle", f"{contrast:.1f}%", float(rr), float(cc2), rad, status="fail"))

    # ---------------- line artifacts ----------------
    inner = roi[r0:r1 + 1, c0:c1 + 1]
    sub = hp[r0:r1 + 1, c0:c1 + 1]
    line_count, max_line = 0, 0.0
    for axis, label in ((1, "row"), (0, "col")):
        cnt = inner.sum(axis=axis)
        prof = np.where(cnt > 0, (sub * inner).sum(axis=axis) / np.maximum(cnt, 1), np.nan)
        valid = cnt >= 0.5 * cnt.max()
        sd = _robust_sd(prof[valid])
        if sd <= 0:
            continue
        zline = np.where(valid, np.abs(prof) / sd, 0)
        hits = np.where(zline > p["line_z"])[0]
        # merge adjacent rows/columns into one line
        groups = np.split(hits, np.where(np.diff(hits) > 1)[0] + 1) if hits.size else []
        for g in groups:
            line_count += 1
            g_peak = g[int(np.argmax(np.abs(prof[g])))]
            pct = abs(float(prof[g_peak])) / bg_mean * 100
            max_line = max(max_line, pct)
            if axis == 1:
                rr = r0 + g_peak
                rois.append(ROI("line", f"{label} {pct:.2f}%", rr, c0, row2=rr, col2=c1, status="fail"))
            else:
                cc3 = c0 + g_peak
                rois.append(ROI("line", f"{label} {pct:.2f}%", r0, cc3, row2=r1, col2=cc3, status="fail"))

    metrics = {
        "flat_snr": flat_snr,
        "flat_mean_deviation_percent": float(np.nanmax(dev)),
        "flat_snr_deviation_percent": float(np.nanmax(snr_dev)),
        "flat_local_nonuniformity_percent": float(max(neigh)),
        "flat_artifact_count": float(blobs),
        "flat_artifact_max_percent": max_blob,
        "flat_line_artifact_count": float(line_count),
        "flat_line_artifact_percent": max_line,
        "flat_bad_pixels": float(bad_pixels),
    }
    return metrics, img, rois
