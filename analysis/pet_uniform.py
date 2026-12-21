"""PET uniform cylinder (daily / quarterly SUV check).

Uses the PET series of a uniform 18F (or 68Ge) cylinder. Activity concentration comes from the
rescaled pixel values (Units BQML); the injected/calibrated activity, its time and the half-life from
RadiopharmaceuticalInformationSequence; the "weight" from PatientWeight (enter the phantom's water
mass in kg, as for a patient). Override with params: activity_bq, activity_time (HHMMSS), weight_kg,
half_life_s.

  suv_mean                 mean SUVbw in a ROI of 70 % of the phantom radius, central 80 % of slices (expect 1.0)
  activity_kbq_ml          mean concentration
  axial_uniformity_percent max |slice mean - overall mean| / overall mean
  noise_cov_percent        mean of the per-slice coefficient of variation in the ROI

Decay: the dose is decayed from its calibration time (RadiopharmaceuticalStartDateTime, else the start
time on the series date) to the time the image values refer to, following DecayCorrection (0054,1102):
START -> series start (SeriesTime), ADMIN -> no decay (values already refer to the dose time),
NONE -> acquisition start. Pixel values must be in Bq/ml (Units BQML); other units are refused.
For long-lived 68Ge cylinders put the calibration date and time in params.activity_datetime
(YYYYMMDDHHMMSS) if the scanner does not send RadiopharmaceuticalStartDateTime.
"""
from __future__ import annotations

from datetime import datetime

import numpy as np

from .common import ROI, AnalysisError, AnalysisResult, circle_mask, find_phantom, pick_series, pixel_array

VERSION = "pet_uniform/1.1"


def _t(date_s, time_s) -> datetime | None:
    if not time_s:
        return None
    t = str(time_s).split(".")[0].ljust(6, "0")
    d = str(date_s or "19000101")
    return datetime.strptime(d[:8] + t[:6], "%Y%m%d%H%M%S")


def _dt(v) -> datetime | None:
    if not v:
        return None
    v = str(v).split(".")[0].split("+")[0].split("-")[0]
    return datetime.strptime(v.ljust(14, "0")[:14], "%Y%m%d%H%M%S")


def analyze(images: dict, params: dict) -> AnalysisResult:
    p = params or {}
    ds_list = pick_series(images.get("main") or next(iter(images.values()), []))
    if not ds_list:
        raise AnalysisError("No images")
    ds_list = sorted(ds_list, key=lambda d: float(getattr(d, "ImagePositionPatient", [0, 0, 0])[2]))
    d0 = ds_list[0]
    rp = (getattr(d0, "RadiopharmaceuticalInformationSequence", None) or [None])[0]
    dose = p.get("activity_bq") or (float(rp.RadionuclideTotalDose) if rp is not None and "RadionuclideTotalDose" in rp else None)
    half = p.get("half_life_s") or (float(rp.RadionuclideHalfLife) if rp is not None and "RadionuclideHalfLife" in rp else 6586.2)
    weight = p.get("weight_kg") or (float(d0.PatientWeight) if getattr(d0, "PatientWeight", None) else None)
    units = str(getattr(d0, "Units", "BQML") or "BQML").upper()
    if units != "BQML":
        raise AnalysisError(f"Pixel units are {units}; the SUV check needs activity concentration (BQML) images")
    t_dose = (_dt(p.get("activity_datetime"))
              or (_dt(getattr(rp, "RadiopharmaceuticalStartDateTime", None)) if rp is not None else None)
              or _t(getattr(d0, "SeriesDate", None), p.get("activity_time") or
                    (getattr(rp, "RadiopharmaceuticalStartTime", None) if rp is not None else None)))
    corr = str(getattr(d0, "DecayCorrection", "START") or "START").upper()
    if corr == "ADMIN":
        t_ref = t_dose
    elif corr == "NONE":
        t_ref = _t(getattr(d0, "AcquisitionDate", None) or getattr(d0, "SeriesDate", None),
                   getattr(d0, "AcquisitionTime", None) or getattr(d0, "SeriesTime", None))
    else:
        t_ref = _t(getattr(d0, "SeriesDate", None), getattr(d0, "SeriesTime", None) or getattr(d0, "AcquisitionTime", None))
    if not dose or not weight:
        raise AnalysisError("Need the calibrated activity (RadionuclideTotalDose) and phantom mass (PatientWeight) "
                            "- set params.activity_bq / weight_kg")
    elapsed = (t_ref - t_dose).total_seconds() if t_ref and t_dose else 0.0
    if elapsed < 0:
        raise AnalysisError("Dose calibration time is after the scan time - check the dose date/time")
    decayed = dose * (0.5 ** (elapsed / half))
    n = len(ds_list)
    keep = ds_list[int(n * 0.1): max(int(n * 0.9), int(n * 0.1) + 1)]
    means, covs, img_mid, rois = [], [], None, []
    for i, ds in enumerate(keep):
        img = pixel_array(ds)
        ph = find_phantom(img, bright=True)
        m = circle_mask(img.shape, ph.row, ph.col, ph.radius_px * 0.7)
        v = img[m]
        means.append(float(v.mean()))
        covs.append(float(v.std(ddof=1) / v.mean() * 100))
        if i == len(keep) // 2:
            img_mid = img
            rois = [ROI("circle", "70% ROI", ph.row, ph.col, ph.radius_px * 0.7)]
    conc = float(np.mean(means))  # Bq/ml
    suv = conc * weight * 1000 / decayed
    return AnalysisResult(metrics={
        "suv_mean": suv, "activity_kbq_ml": conc / 1000,
        "axial_uniformity_percent": float(max(abs(x - conc) for x in means) / conc * 100),
        "noise_cov_percent": float(np.mean(covs))}, rois=rois, image=img_mid, title="Uniform cylinder",
        extra={"slices_used": len(keep), "decayed_activity_bq": decayed, "decay_correction": corr,
               "elapsed_s": elapsed})
