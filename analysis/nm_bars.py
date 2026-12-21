"""Gamma camera intrinsic resolution from a four-quadrant bar phantom.

Each image quadrant holds one bar pattern. For each quadrant the bar direction is found, a profile
across the bars is taken, and its dominant frequency (bar pitch) and modulation are measured. With a
Gaussian blur the fundamental of a square-wave bar pattern is reduced by exp(-2 pi^2 sigma^2 f^2), which
gives an estimate of the intrinsic FWHM from the finest quadrant that is still modulated.

  smallest_bar_resolved_mm  narrowest bar width whose modulation exceeds params.min_modulation (0.10)
  modulation_finest         modulation of the finest bar pattern (relative to an ideal square wave)
  fwhm_mm                   FWHM estimated from the finest pattern with usable modulation
"""
from __future__ import annotations

import numpy as np

from .common import ROI, AnalysisError, AnalysisResult, latest_image, pixel_spacing

VERSION = "nm_bars/1.0"
M_IDEAL = 4 / np.pi   # relative fundamental amplitude of a 50 % duty square wave


def _quadrant(q: np.ndarray, px: float):
    rows, cols = q.mean(axis=1), q.mean(axis=0)
    prof = cols if cols.std() > rows.std() else rows
    prof = prof - np.polyval(np.polyfit(np.arange(len(prof)), prof, 1), np.arange(len(prof)))
    mean = q.mean()
    win = np.hanning(len(prof))
    spec = np.abs(np.fft.rfft(prof * win))
    freqs = np.fft.rfftfreq(len(prof), d=px)
    spec[:3] = 0
    k = int(np.argmax(spec))
    amp = 2 * spec[k] / win.sum()
    f = freqs[k]
    return {"bar_mm": 1 / (2 * f) if f > 0 else None, "f": f, "modulation": float(amp / mean / M_IDEAL) if mean > 0 else 0}


def analyze(images: dict, params: dict) -> AnalysisResult:
    ds = latest_image(images.get("main") or next(iter(images.values()), []))
    if ds is None:
        raise AnalysisError("No images")
    arr = ds.pixel_array.astype(float)
    img = arr[0] if arr.ndim == 3 else arr
    try:
        sr, sc = pixel_spacing(ds)
        px = (sr + sc) / 2
    except AnalysisError:
        px = float((params or {}).get("pixel_mm", 1.0))
    field = img > 0.3 * np.percentile(img, 95)
    rr, cc = np.nonzero(field)
    if rr.size < 100:
        raise AnalysisError("No flood field in the image")
    r0, r1, c0, c1 = rr.min(), rr.max(), cc.min(), cc.max()
    cr, ccen = (r0 + r1) // 2, (c0 + c1) // 2
    inset_r, inset_c = int((r1 - r0) * 0.08), int((c1 - c0) * 0.08)
    quads, rois = [], []
    for name, (a, b, c, d) in {"Q1": (r0 + inset_r, cr - inset_r // 2, c0 + inset_c, ccen - inset_c // 2),
                               "Q2": (r0 + inset_r, cr - inset_r // 2, ccen + inset_c // 2, c1 - inset_c),
                               "Q3": (cr + inset_r // 2, r1 - inset_r, c0 + inset_c, ccen - inset_c // 2),
                               "Q4": (cr + inset_r // 2, r1 - inset_r, ccen + inset_c // 2, c1 - inset_c)}.items():
        res = _quadrant(img[a:b, c:d], px)
        res["name"] = name
        quads.append(res)
        rois.append(ROI("rect", f"{name} {res['bar_mm']:.1f} mm M={res['modulation']:.2f}" if res["bar_mm"] else name,
                        (a + b) / 2, (c + d) / 2, height=b - a, width=d - c))
    thr = float((params or {}).get("min_modulation", 0.10))
    ok = [q for q in quads if q["bar_mm"] and q["modulation"] >= thr]
    finest = min((q for q in quads if q["bar_mm"]), key=lambda q: q["bar_mm"])
    fw = None
    usable = [q for q in ok if q["modulation"] < 0.95]
    if usable:
        q = min(usable, key=lambda q: q["bar_mm"])
        sigma = np.sqrt(np.log(1 / q["modulation"]) / (2 * np.pi ** 2 * q["f"] ** 2))
        fw = float(2.3548 * sigma)
    best = min((q["bar_mm"] for q in ok), default=None)
    return AnalysisResult(metrics={"smallest_bar_resolved_mm": float(best) if best is not None else None,
                                   "modulation_finest": finest["modulation"], "fwhm_mm": fw},
                          rois=rois, image=img, title="Bar phantom",
                          notes=["; ".join(f"{q['name']}: {q['bar_mm']:.2f} mm bars, modulation {q['modulation']:.2f}"
                                           for q in quads if q["bar_mm"])])
