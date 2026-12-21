"""Mammography weekly phantom analysis (ACR digital mammography phantom or similar).

Automated measurements:
  * snr                 background mean / background SD next to the contrast disk
  * cnr                 |disk mean - background mean| / background SD
  * uniformity_percent  (max - min) / mean of a heavily smoothed (20 mm) image over the
                        inner phantom area, ignoring the disk neighbourhood
  * kvp, mas, agd_mgy   from the DICOM header (OrganDose is stored in dGy)

The contrast disk is located automatically as the strongest disk-sized contrast feature
inside the phantom; its expected diameter is params.disk_diameter_mm. Visual object
scores (fibers / specks / masses) are entered manually.

For SNR on raw ("FOR PROCESSING") images set params.detector_offset to the vendor's
pixel offset so it is subtracted from the means.
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage

from .common import (
    ROI, AnalysisError, AnalysisResult, circle_mask, latest_image, otsu_threshold, pixel_array,
    pixel_spacing, roi_stats,
)
from . import mammo_flat

VERSION = "mammo_acr/1.1"


def _phantom_mask(img: np.ndarray) -> np.ndarray:
    thr = otsu_threshold(img)
    lo, hi = img[img <= thr], img[img > thr]
    if lo.size == 0 or hi.size == 0 or abs(hi.mean() - lo.mean()) < 0.1 * abs(hi.mean()):
        return np.ones(img.shape, bool)  # no direct-exposure region in the image
    cr, cc = img.shape[0] // 2, img.shape[1] // 2
    m = img > thr if img[cr, cc] > thr else img <= thr
    m = ndimage.binary_opening(m, iterations=3)
    lab, _ = ndimage.label(m)
    k = lab[cr, cc]
    if k == 0:
        raise AnalysisError("Image centre is not on the phantom - check positioning")
    return ndimage.binary_fill_holes(lab == k)


def analyze(images: dict, params: dict) -> AnalysisResult:
    """Roles: `phantom` (ACR DM phantom image) and `flat` (4 cm acrylic flat-field image).
    Either may be missing; the metrics of the missing image are then left blank."""
    ph_ds = latest_image(images.get("phantom") or images.get("main"))
    flat_ds = latest_image(images.get("flat"))
    if ph_ds is None and flat_ds is None:
        raise AnalysisError("Neither a phantom image nor an acrylic flat-field image was received")
    notes = []
    if ph_ds is not None:
        result = analyze_phantom(ph_ds, params)
    else:
        result = AnalysisResult(metrics={})
        notes.append("No ACR phantom image received")
    if flat_ds is not None:
        try:
            fm, fimg, frois = mammo_flat.analyze_flat(flat_ds, params.get("flat") or {})
            result.metrics.update(fm)
            result.extra_panels.append(("4 cm acrylic: uniformity and artifacts", fimg, frois))
        except AnalysisError as exc:
            notes.append(f"Acrylic flat-field: {exc}")
    else:
        notes.append("No 4 cm acrylic flat-field image received")
    result.notes = notes + result.notes
    return result


def analyze_phantom(ds, params: dict) -> AnalysisResult:
    img = pixel_array(ds) - float(params.get("detector_offset", 0))
    sr, sc = pixel_spacing(ds)
    px = (sr + sc) / 2

    mask = _phantom_mask(img)
    disk_r = float(params.get("disk_diameter_mm", 10)) / 2 / px
    roi_r = disk_r * 0.6
    inner = ndimage.binary_erosion(mask, iterations=max(int(disk_r * 4), 3))
    if inner.sum() < 50:
        raise AnalysisError("Phantom region too small")

    # Contrast map: local disk-sized mean versus surrounding mean.
    local = ndimage.uniform_filter(img, size=max(int(roi_r * 1.6), 3))
    surround = ndimage.uniform_filter(img, size=max(int(disk_r * 5), 9))
    contrast = np.abs(local - surround)
    contrast[~inner] = 0
    pr, pc = np.unravel_index(int(np.argmax(contrast)), img.shape)
    # refine: centre of mass of the strong-contrast blob around the peak
    w = int(disk_r * 2)
    r0, c0 = max(pr - w, 0), max(pc - w, 0)
    win = contrast[r0: pr + w + 1, c0: pc + w + 1]
    blob = win >= 0.5 * contrast[pr, pc]
    lab, _ = ndimage.label(blob)
    k = lab[pr - r0, pc - c0]
    cr, cc = ndimage.center_of_mass(lab == k)
    dr, dc = float(r0 + cr), float(c0 + cc)

    disk_mean, _ = roi_stats(img, circle_mask(img.shape, dr, dc, roi_r))
    rois = [ROI("circle", f"disk {disk_mean:.0f}", dr, dc, roi_r)]

    bg_vals = []
    off = disk_r * 2.5
    for r, c in ((dr - off, dc), (dr + off, dc), (dr, dc - off), (dr, dc + off)):
        m = circle_mask(img.shape, r, c, roi_r) & mask
        if m.sum() > 10:
            bg_vals.append(img[m])
            rois.append(ROI("circle", "bg", r, c, roi_r))
    if not bg_vals:
        raise AnalysisError("No background ROI fits next to the contrast disk")
    bg = np.concatenate(bg_vals)
    bg_mean, bg_sd = float(bg.mean()), float(bg.std(ddof=1))
    snr = bg_mean / bg_sd if bg_sd > 0 else None
    cnr = abs(disk_mean - bg_mean) / bg_sd if bg_sd > 0 else None

    # Uniformity over the inner phantom (excluding the disk neighbourhood).
    sm = ndimage.uniform_filter(img, size=max(int(20 / px), 5))
    region = ndimage.binary_erosion(mask, iterations=max(int(15 / px), 3))
    region &= ~circle_mask(img.shape, dr, dc, disk_r * 4)
    if region.sum() > 100:
        v = sm[region]
        uniformity = float((v.max() - v.min()) / abs(v.mean()) * 100) if v.mean() else None
    else:
        uniformity = None

    def num(name):
        v = getattr(ds, name, None)
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    mas = num("Exposure")
    if mas is None and num("ExposureInuAs") is not None:
        mas = num("ExposureInuAs") / 1000
    organ = num("OrganDose")

    return AnalysisResult(
        metrics={
            "snr": snr,
            "cnr": cnr,
            "uniformity_percent": uniformity,
            "kvp": num("KVP"),
            "mas": mas,
            "agd_mgy": organ * 100 if organ is not None else None,
        },
        rois=rois,
        image=img,
        title="ACR phantom: SNR / CNR",
        notes=_intent_note(ds, "SNR"),
    )


def _intent_note(ds, what: str) -> list[str]:
    """Processed (FOR PRESENTATION) images change noise and offsets: absolute limits do not apply."""
    if str(getattr(ds, "PresentationIntentType", "")).upper() == "FOR PRESENTATION":
        return [f"Processed (FOR PRESENTATION) image: {what} is useful only against this unit's own baseline. "
                "Send the FOR PROCESSING image for values comparable with ACR / EUREF limits."]
    return []
