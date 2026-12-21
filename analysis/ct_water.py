"""CT daily water phantom analysis.

Measures, on the central slice of the series:
  * water_hu        mean CT number in a central ROI (~400 mm^2, as in the ACR CT manual)
  * noise_sd        standard deviation in that ROI
  * uniformity_max  max |edge ROI mean - centre mean| over 4 peripheral ROIs (12/3/6/9 o'clock)
  * artifact_index  max |local ROI-sized mean - centre mean| anywhere in the inner 85 % of the phantom
  * phantom_diameter_mm  mean of horizontal & vertical edge-to-edge diameters (50 % level)
  * kvp             from the DICOM header
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage

from .common import (
    ROI, AnalysisError, AnalysisResult, circle_mask, disk_kernel, find_phantom,
    pick_series, pixel_array, pixel_spacing, profile_length, roi_stats,
)

VERSION = "ct_water/1.0"


def analyze(images: dict, params: dict) -> AnalysisResult:
    datasets = pick_series(images.get("main") or next(iter(images.values()), []))
    datasets = sorted(datasets, key=lambda d: int(getattr(d, "InstanceNumber", 0) or 0))
    if not datasets:
        raise AnalysisError("No images")
    ds = datasets[len(datasets) // 2]
    img = pixel_array(ds)
    sr, sc = pixel_spacing(ds)
    px = (sr + sc) / 2

    ph = find_phantom(img, bright=True)
    radius_mm = ph.radius_px * px
    if radius_mm < 50:
        raise AnalysisError(f"Phantom too small ({2 * radius_mm:.0f} mm) - wrong image?")

    roi_r = np.sqrt(400 / np.pi) / px  # 400 mm^2 ROI
    roi_r = min(roi_r, ph.radius_px * 0.15)
    centre = circle_mask(img.shape, ph.row, ph.col, roi_r)
    c_mean, c_sd = roi_stats(img, centre)

    rois = [ROI("circle", f"C {c_mean:.1f}", ph.row, ph.col, roi_r)]

    # Peripheral ROIs: centred 1 cm + one ROI radius inside the edge.
    off = ph.radius_px - roi_r - 10 / px
    edge_devs = []
    for name, dr, dc in (("12", -1, 0), ("3", 0, 1), ("6", 1, 0), ("9", 0, -1)):
        r, c = ph.row + dr * off, ph.col + dc * off
        m, _ = roi_stats(img, circle_mask(img.shape, r, c, roi_r))
        edge_devs.append(abs(m - c_mean))
        rois.append(ROI("circle", f"{name}: {m:.1f}", r, c, roi_r))

    # Artifact index: ROI-sized moving average inside the inner phantom.
    smooth = ndimage.convolve(img, disk_kernel(roi_r), mode="nearest")
    inner = circle_mask(img.shape, ph.row, ph.col, ph.radius_px * 0.85 - roi_r)
    dev = np.abs(smooth - c_mean)
    dev[~inner] = 0
    art_idx = float(dev.max())
    ar, ac = np.unravel_index(int(np.argmax(dev)), dev.shape)
    rois.append(ROI("point", f"max dev {art_idx:.1f}", float(ar), float(ac)))

    # Diameter at the 50 % level between water and air.
    air = float(np.median(img[~ndimage.binary_dilation(ph.mask, iterations=5)])) \
        if (~ph.mask).sum() > 100 else -1000.0
    level = (c_mean + air) / 2
    ext = ph.radius_px * 1.3
    d_h = profile_length(img, ph.row, ph.col - ext, ph.row, ph.col + ext, (sr, sc), level)
    d_v = profile_length(img, ph.row - ext, ph.col, ph.row + ext, ph.col, (sr, sc), level)
    rois.append(ROI("line", f"{d_h:.1f} mm", ph.row, ph.col - d_h / sc / 2, row2=ph.row, col2=ph.col + d_h / sc / 2))
    rois.append(ROI("line", f"{d_v:.1f} mm", ph.row - d_v / sr / 2, ph.col, row2=ph.row + d_v / sr / 2, col2=ph.col))

    kvp = getattr(ds, "KVP", None)
    return AnalysisResult(
        metrics={
            "water_hu": c_mean,
            "noise_sd": c_sd,
            "uniformity_max": float(max(edge_devs)),
            "artifact_index": art_idx,
            "phantom_diameter_mm": (d_h + d_v) / 2,
            "kvp": float(kvp) if kvp not in (None, "") else None,
        },
        rois=rois,
        image=img,
        extra={"slice_index": len(datasets) // 2, "n_slices": len(datasets)},
    )
