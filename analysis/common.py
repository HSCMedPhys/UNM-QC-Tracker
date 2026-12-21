"""Shared image-analysis helpers."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy import ndimage


class AnalysisError(Exception):
    """Raised when an image cannot be analysed (wrong phantom, bad positioning...)."""


@dataclass
class ROI:
    """Region drawn on the overlay. Coordinates are in pixels (row, col)."""
    kind: str  # circle | rect | line | point
    label: str
    row: float
    col: float
    radius: float = 0.0
    height: float = 0.0
    width: float = 0.0
    row2: float = 0.0
    col2: float = 0.0
    status: str = "info"


@dataclass
class AnalysisResult:
    metrics: dict[str, float | None]
    rois: list[ROI] = field(default_factory=list)
    image: np.ndarray | None = None  # the slice the overlay is drawn on
    notes: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    # additional overlay images: (title, image, rois)
    extra_panels: list[tuple[str, np.ndarray, list[ROI]]] = field(default_factory=list)
    title: str = "Analysis"

    def panels(self) -> list[tuple[str, np.ndarray, list[ROI]]]:
        main = [(self.title, self.image, self.rois)] if self.image is not None else []
        return main + list(self.extra_panels)


def pick_series(datasets: list | None) -> list:
    """If images from several series share a role, use the series with the most images
    (latest acquisition wins a tie)."""
    if not datasets:
        return []
    groups: dict[str, list] = {}
    for ds in datasets:
        groups.setdefault(str(getattr(ds, "SeriesInstanceUID", "")), []).append(ds)
    def key(g):
        d = g[0]
        return (len(g), str(getattr(d, "AcquisitionDate", "")) + str(getattr(d, "AcquisitionTime", "")),
                str(getattr(d, "SeriesNumber", "")))
    return max(groups.values(), key=key)


def latest_image(datasets: list | None):
    if not datasets:
        return None
    return max(datasets, key=lambda d: (str(getattr(d, "AcquisitionDate", "")) + str(getattr(d, "AcquisitionTime", "")),
                                        int(getattr(d, "InstanceNumber", 0) or 0)))


def pixel_array(ds) -> np.ndarray:
    """Return modality-rescaled pixel data as float64."""
    arr = ds.pixel_array.astype(np.float64)
    slope = float(getattr(ds, "RescaleSlope", 1) or 1)
    intercept = float(getattr(ds, "RescaleIntercept", 0) or 0)
    return arr * slope + intercept


def pixel_spacing(ds) -> tuple[float, float]:
    sp = getattr(ds, "PixelSpacing", None) or getattr(ds, "ImagerPixelSpacing", None)
    if not sp:
        raise AnalysisError("Image has no PixelSpacing / ImagerPixelSpacing")
    return float(sp[0]), float(sp[1])


def otsu_threshold(img: np.ndarray, bins: int = 256) -> float:
    vals = img[np.isfinite(img)].ravel()
    hist, edges = np.histogram(vals, bins=bins)
    centers = (edges[:-1] + edges[1:]) / 2
    w0 = np.cumsum(hist)
    w1 = w0[-1] - w0
    m0 = np.cumsum(hist * centers) / np.maximum(w0, 1)
    mt = (hist * centers).sum()
    m1 = (mt - np.cumsum(hist * centers)) / np.maximum(w1, 1)
    between = w0 * w1 * (m0 - m1) ** 2
    return float(centers[int(np.argmax(between))])


@dataclass
class Phantom:
    mask: np.ndarray
    row: float
    col: float
    radius_px: float
    bright: bool


def find_phantom(img: np.ndarray, bright: bool | None = None, min_fraction: float = 0.01) -> Phantom:
    """Locate the phantom as the largest connected object separated by Otsu threshold.

    bright=True means the phantom is brighter than the background (CT, MR).
    bright=None picks whichever side produces a compact object away from the border.
    """
    thr = otsu_threshold(img)
    options = [True, False] if bright is None else [bright]
    best = None
    for b in options:
        m = img > thr if b else img < thr
        m = ndimage.binary_opening(m, iterations=2)
        lab, n = ndimage.label(m)
        if n == 0:
            continue
        sizes = ndimage.sum(m, lab, range(1, n + 1))
        k = int(np.argmax(sizes)) + 1
        obj = ndimage.binary_fill_holes(lab == k)
        area = obj.sum()
        if area < min_fraction * img.size:
            continue
        touches = obj[0, :].any() or obj[-1, :].any() or obj[:, 0].any() or obj[:, -1].any()
        score = area * (0.2 if touches and bright is None else 1.0)
        if best is None or score > best[0]:
            best = (score, obj, b)
    if best is None:
        raise AnalysisError("Could not find a phantom in the image")
    _, obj, b = best
    r, c = ndimage.center_of_mass(obj)
    radius = float(np.sqrt(obj.sum() / np.pi))
    return Phantom(mask=obj, row=float(r), col=float(c), radius_px=radius, bright=b)


def circle_mask(shape, row: float, col: float, radius: float) -> np.ndarray:
    rr, cc = np.ogrid[: shape[0], : shape[1]]
    return (rr - row) ** 2 + (cc - col) ** 2 <= radius ** 2


def rect_mask(shape, row: float, col: float, height: float, width: float) -> np.ndarray:
    m = np.zeros(shape, dtype=bool)
    r0, r1 = int(round(row - height / 2)), int(round(row + height / 2))
    c0, c1 = int(round(col - width / 2)), int(round(col + width / 2))
    r0, c0 = max(r0, 0), max(c0, 0)
    r1, c1 = min(r1, shape[0]), min(c1, shape[1])
    if r1 > r0 and c1 > c0:
        m[r0:r1, c0:c1] = True
    return m


def roi_stats(img: np.ndarray, mask: np.ndarray) -> tuple[float, float]:
    vals = img[mask]
    if vals.size < 4:
        raise AnalysisError("ROI fell outside the image")
    return float(vals.mean()), float(vals.std(ddof=1))


def disk_kernel(radius_px: float) -> np.ndarray:
    r = max(int(np.ceil(radius_px)), 1)
    yy, xx = np.mgrid[-r: r + 1, -r: r + 1]
    k = (yy ** 2 + xx ** 2 <= radius_px ** 2).astype(float)
    return k / k.sum()


def profile_length(img: np.ndarray, r0, c0, r1, c1, spacing: tuple[float, float], level: float) -> float:
    """Length (mm) of the segment of a line profile whose values exceed `level`.

    Uses sub-pixel linear interpolation at the two outermost crossings.
    `spacing` is the (row, col) pixel spacing in mm.
    """
    n = int(np.hypot(r1 - r0, c1 - c0) * 2) + 1
    rows = np.linspace(r0, r1, n)
    cols = np.linspace(c0, c1, n)
    prof = ndimage.map_coordinates(img, [rows, cols], order=1, mode="nearest")
    mm_per_sample = np.hypot((r1 - r0) * spacing[0], (c1 - c0) * spacing[1]) / (n - 1)
    above = np.where(prof > level)[0]
    if above.size < 2:
        raise AnalysisError("Phantom edge not found on profile")
    i0, i1 = above[0], above[-1]
    if i0 == 0 or i1 == n - 1:
        raise AnalysisError("Phantom touches the edge of the profile - check positioning")

    def cross(a, b):
        va, vb = prof[a], prof[b]
        return a + (level - va) / (vb - va) if vb != va else float(a)

    left = cross(i0 - 1, i0)
    right = cross(i1, i1 + 1)
    return float((right - left) * mm_per_sample)


def window_for_display(img: np.ndarray) -> np.ndarray:
    lo, hi = np.percentile(img, [1, 99])
    if hi <= lo:
        hi = lo + 1
    return np.clip((img - lo) / (hi - lo) * 255, 0, 255).astype(np.uint8)
