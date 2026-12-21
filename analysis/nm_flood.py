"""Gamma camera flood-field uniformity (NEMA NU 1).

Works on intrinsic or extrinsic flood images sent from the camera / PACS, one frame per detector head.
Following NEMA NU 1:
  1. the useful field of view (UFOV) is the area of the flood above 50 % of the median count, shrunk
     by 5 % (95 % of the linear size); the central FOV (CFOV) is 75 % of the UFOV linear size;
  2. the image is re-binned to pixels of about 6.4 mm (params.bin_mm);
  3. pixels on the EDGE of the UFOV with fewer than 75 % of the CFOV mean are dropped, then any pixel
     left with a dropped (zero) 4-neighbour is dropped too. Interior pixels are never dropped, so a
     cold defect inside the field (e.g. a failed PMT) is always counted;
  4. a 9-point smoothing filter (1 2 1 / 2 4 2 / 1 2 1) is applied using only pixels inside the field.
  integral uniformity     = 100 * (max - min) / (max + min) over the field
  differential uniformity = largest 100 * (max - min) / (max + min) over any 5 pixels in a row or column

Metrics (worst detector head): iu_ufov, iu_cfov, du_ufov, du_cfov, counts_k (total kcounts, all heads),
counts_per_pixel (mean CFOV counts per binned pixel; NEMA asks for 10 000 for acceptance testing),
iu_noise_floor (IU expected from counting statistics alone at this count density).

Low-count daily floods: with fewer than ~10 000 counts per 6.4 mm pixel, Poisson noise alone adds
roughly 2 x 3.5 x 0.375 / sqrt(counts) to the integral uniformity, so daily IU is not comparable with
the manufacturer's NEMA specification. Compare daily IU with the camera's own baseline and set limits
above iu_noise_floor.
"""
from __future__ import annotations

import numpy as np
from scipy import ndimage

from .common import ROI, AnalysisError, AnalysisResult, latest_image, pixel_spacing

VERSION = "nm_flood/1.1"
KERNEL = np.array([[1, 2, 1], [2, 4, 2], [1, 2, 1]], float) / 16


def _frames(ds) -> list[np.ndarray]:
    arr = ds.pixel_array.astype(np.float64)
    if arr.ndim == 2:
        return [arr]
    return [arr[i] for i in range(arr.shape[0])]


def _field(img: np.ndarray) -> np.ndarray:
    pos = img[img > 0]
    if pos.size == 0:
        raise AnalysisError("Empty flood image")
    m = img > 0.5 * np.median(pos)
    m = ndimage.binary_opening(m, iterations=2)
    lab, n = ndimage.label(m)
    if n == 0:
        raise AnalysisError("No flood field found")
    k = int(np.argmax(ndimage.sum(m, lab, range(1, n + 1)))) + 1
    return ndimage.binary_fill_holes(lab == k)


def _shrink(mask: np.ndarray, factor: float) -> np.ndarray:
    """Scale a field mask about its centre by `factor` (linear)."""
    rows, cols = np.nonzero(mask)
    r0, r1, c0, c1 = rows.min(), rows.max(), cols.min(), cols.max()
    cr, cc = (r0 + r1) / 2, (c0 + c1) / 2
    rr, cc_ = np.indices(mask.shape)
    src_r = cr + (rr - cr) / factor
    src_c = cc + (cc_ - cc) / factor
    return ndimage.map_coordinates(mask.astype(float), [src_r, src_c], order=0, mode="constant") > 0.5


def _bin(img: np.ndarray, mask: np.ndarray, f: int):
    if f <= 1:
        return img.copy(), mask.copy()
    h, w = (img.shape[0] // f) * f, (img.shape[1] // f) * f
    b = img[:h, :w].reshape(h // f, f, w // f, f).sum(axis=(1, 3))
    m = mask[:h, :w].reshape(h // f, f, w // f, f).all(axis=(1, 3))
    return b, m


def _iu(v):
    return float(100 * (v.max() - v.min()) / (v.max() + v.min())) if v.size and (v.max() + v.min()) > 0 else None


def _du(img: np.ndarray, mask: np.ndarray) -> float | None:
    best = None
    for a in (img, img.T):
        ma = mask if a is img else mask.T
        for row, mrow in zip(a, ma):
            for i in range(len(row) - 4):
                if mrow[i:i + 5].all():
                    w = row[i:i + 5]
                    s = w.max() + w.min()
                    if s > 0:
                        d = float(100 * (w.max() - w.min()) / s)
                        best = d if best is None or d > best else best
    return best


def _edge(mask: np.ndarray) -> np.ndarray:
    """Pixels of the mask that have at least one 4-neighbour outside it."""
    return mask & ~ndimage.binary_erosion(mask, structure=ndimage.generate_binary_structure(2, 1),
                                          border_value=0)


def _smooth_in(img: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """NEMA 9-point smoothing using only pixels inside the field (renormalised weights at the edge)."""
    num = ndimage.convolve(np.where(mask, img, 0.0), KERNEL, mode="constant")
    den = ndimage.convolve(mask.astype(float), KERNEL, mode="constant")
    return np.where(mask & (den > 0), num / np.where(den > 0, den, 1), 0.0)


def analyze_frame(img: np.ndarray, px_mm: float, bin_mm: float = 6.4):
    field = _field(img)
    ufov = _shrink(field, 0.95)
    cfov = _shrink(ufov, 0.75)
    f = max(1, int(round(bin_mm / px_mm)))
    b, bu = _bin(img, ufov, f)
    _, bc = _bin(img, cfov, f)
    if bc.sum() < 4:
        raise AnalysisError("Field of view too small for NEMA analysis")
    cmean = b[bc].mean()
    # NEMA NU 1: only edge pixels below 75 % of the CFOV mean are removed, then pixels touching them
    low_edge = _edge(bu) & (b < 0.75 * cmean)
    if low_edge.any():
        bu = bu & ~low_edge
        bu = bu & ~(_edge(bu) & ndimage.binary_dilation(low_edge, structure=ndimage.generate_binary_structure(2, 1)))
    bc = bc & bu
    sm = _smooth_in(b, bu)
    cpp = float(b[bc].mean())
    floor = float(2 * 3.5 * 0.375 / np.sqrt(cpp) * 100) if cpp > 0 else None
    res = {"iu_ufov": _iu(sm[bu]), "iu_cfov": _iu(sm[bc]), "du_ufov": _du(sm, bu), "du_cfov": _du(sm, bc),
           "counts_per_pixel": cpp, "counts": float(img.sum()), "iu_noise_floor": floor}
    # overlay: field outlines + hottest / coldest pixel in UFOV
    rois = []
    for name, m in (("UFOV", ufov), ("CFOV", cfov)):
        rows, cols = np.nonzero(m)
        rois.append(ROI("rect", name, (rows.min() + rows.max()) / 2, (cols.min() + cols.max()) / 2,
                        height=rows.max() - rows.min(), width=cols.max() - cols.min()))
    v = np.where(bu, sm, np.nan)
    hi = np.unravel_index(int(np.nanargmax(v)), v.shape)
    lo = np.unravel_index(int(np.nanargmin(v)), v.shape)
    rois.append(ROI("point", "max", (hi[0] + 0.5) * f, (hi[1] + 0.5) * f, status="warn"))
    rois.append(ROI("point", "min", (lo[0] + 0.5) * f, (lo[1] + 0.5) * f, status="warn"))
    return res, rois


def analyze(images: dict, params: dict) -> AnalysisResult:
    ds = latest_image(images.get("main") or next(iter(images.values()), []))
    if ds is None:
        raise AnalysisError("No images")
    try:
        sr, sc = pixel_spacing(ds)
        px = (sr + sc) / 2
    except AnalysisError:
        px = float((params or {}).get("pixel_mm", 2.4))
    frames = _frames(ds)
    per, panels = [], []
    for i, fr in enumerate(frames):
        if fr.sum() <= 0:
            continue
        res, rois = analyze_frame(fr, px, float((params or {}).get("bin_mm", 6.4)))
        per.append(res)
        panels.append((f"Detector {i + 1}" if len(frames) > 1 else "Flood", fr, rois))
    if not per:
        raise AnalysisError("All frames are empty")
    worst = lambda k: max((r[k] for r in per if r[k] is not None), default=None)
    metrics = {k: worst(k) for k in ("iu_ufov", "iu_cfov", "du_ufov", "du_cfov")}
    metrics["counts_per_pixel"] = min(r["counts_per_pixel"] for r in per)
    metrics["counts_k"] = sum(r["counts"] for r in per) / 1000
    metrics["iu_noise_floor"] = max(r["iu_noise_floor"] or 0 for r in per)
    notes = []
    if metrics["counts_per_pixel"] < 10000:
        notes.append(f"{metrics['counts_per_pixel']:.0f} counts per 6.4 mm pixel (NEMA: 10 000). Counting noise alone "
                     f"adds about {metrics['iu_noise_floor']:.1f} % to IU, so compare with this camera's baseline, "
                     "not the NEMA specification.")
    if len(per) > 1:
        notes.append("; ".join(f"Head {i + 1}: IU UFOV {r['iu_ufov']:.2f}%, CFOV {r['iu_cfov']:.2f}%"
                               for i, r in enumerate(per)))
    title, img, rois = panels[0]
    return AnalysisResult(metrics=metrics, rois=rois, image=img, extra_panels=panels[1:], title=title,
                          notes=notes, extra={"heads": len(per)})
