"""Digital radiography detector flat-field: uniformity, noise and artifacts.

For the technologist's weekly / monthly flat-field (uniform exposure of the bare detector or through
a uniform filter, e.g. 1 mm Cu). Uses the same algorithm as the mammography acrylic flat-field
(see mammo_flat.py) with radiography defaults. Metrics are the mammo_flat ones without the "flat_"
prefix: snr, mean_deviation_percent, snr_deviation_percent, local_nonuniformity_percent,
artifact_count, artifact_max_percent, line_artifact_count, line_artifact_percent, bad_pixels,
plus exposure_index from the header when the vendor sends it.
"""
from __future__ import annotations

from .common import AnalysisError, AnalysisResult, latest_image
from .mammo_flat import analyze_flat

VERSION = "dx_flat/1.0"
DEFAULTS = {"border_mm": 15.0, "roi_mm": 20.0, "background_mm": 8.0, "blob_mm": 1.5}


def analyze(images: dict, params: dict) -> AnalysisResult:
    ds = latest_image(images.get("main") or next(iter(images.values()), []))
    if ds is None:
        raise AnalysisError("No images")
    metrics, img, rois = analyze_flat(ds, {**DEFAULTS, **(params or {})})
    out = {k.removeprefix("flat_"): v for k, v in metrics.items()}
    ei = getattr(ds, "ExposureIndex", None)
    out["exposure_index"] = float(ei) if ei not in (None, "") else None
    from .mammo_acr import _intent_note
    return AnalysisResult(metrics=out, rois=rois, image=img, title="Detector flat-field",
                          notes=_intent_note(ds, "uniformity and SNR"))
