"""Synthetic phantom DICOM generator for tests and demos.

These are NOT real phantoms: they are simple numerical images with known properties
so the analysis can be checked against ground truth.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import numpy as np
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

CT_IMAGE = "1.2.840.10008.5.1.4.1.1.2"
MR_IMAGE = "1.2.840.10008.5.1.4.1.1.4"
MG_IMAGE = "1.2.840.10008.5.1.4.1.1.1.2"  # Digital Mammography For Presentation


def _base(sop_class, modality, station, series_desc, when: datetime, study_uid, series_uid, inst=1):
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = sop_class
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(None, {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID, ds.SOPInstanceUID = sop_class, meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID, ds.SeriesInstanceUID = study_uid, series_uid
    ds.Modality, ds.StationName, ds.SeriesDescription = modality, station, series_desc
    ds.Manufacturer, ds.ManufacturerModelName = "SYNTHETIC", "Phantom Sim"
    ds.PatientName, ds.PatientID = "QC^PHANTOM", "QC0001"
    ds.StudyDate = ds.SeriesDate = ds.AcquisitionDate = when.strftime("%Y%m%d")
    ds.StudyTime = ds.SeriesTime = ds.AcquisitionTime = when.strftime("%H%M%S")
    ds.InstanceNumber = inst
    ds.SeriesNumber = 1
    return ds


def _pixels(ds, arr: np.ndarray, slope=1.0, intercept=0.0, signed=False):
    ds.Rows, ds.Columns = arr.shape
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 1 if signed else 0
    ds.RescaleSlope, ds.RescaleIntercept = slope, intercept
    stored = np.round((arr - intercept) / slope)
    stored = np.clip(stored, -32768, 32767) if signed else np.clip(stored, 0, 65535)
    stored = stored.astype(np.int16 if signed else np.uint16)
    ds.PixelData = stored.tobytes()


def ct_water(when: datetime, station="CT1", water_hu=0.0, noise=4.0, edge_offset=0.0,
             diameter_mm=200.0, n_slices=3, seed=0, series_desc="Daily QC Water"):
    rng = np.random.default_rng(seed)
    n, px = 512, 0.5  # 256 mm FOV
    yy, xx = np.mgrid[:n, :n]
    r = np.hypot(yy - n / 2 + 0.5, xx - n / 2 + 0.5) * px
    R = diameter_mm / 2
    study, series = generate_uid(), generate_uid()
    out = []
    for k in range(n_slices):
        img = np.full((n, n), -1000.0)
        Rw = R - 3  # water inside a 3 mm acrylic shell; R is the outer diameter
        inside = r <= Rw
        # cupping / capping profile: edges differ from centre by edge_offset
        img[inside] = water_hu + edge_offset * (r[inside] / Rw) ** 2
        img[(r > Rw) & (r <= R)] = 120  # acrylic shell
        img += rng.normal(0, noise, img.shape) * (r <= R)
        img += rng.normal(0, 2, img.shape) * (r > R)
        ds = _base(CT_IMAGE, "CT", station, series_desc, when, study, series, inst=k + 1)
        ds.PixelSpacing = [px, px]
        ds.SliceThickness = 5
        ds.KVP = 120
        ds.ImagePositionPatient = [-n * px / 2, -n * px / 2, k * 5.0]
        ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
        _pixels(ds, img, 1.0, -1024.0)
        out.append(ds)
    return out


def _res_insert(n, px, cy, cx, psf_mm, water, plate_signal, rp=None):
    """High-resolution rendering of the ACR-style resolution insert, blurred by a Gaussian PSF
    and block-averaged to the image grid. Returns (image_patch_full, mask_full)."""
    from scipy import ndimage
    from .analysis.mri_acr import RES_DEFAULTS, _array_layout, _plate_extent
    rp = rp or RES_DEFAULTS
    f = 5
    fine = px / f
    hh, hw = _plate_extent(rp)
    oy, ox = rp["insert_offset_mm"]
    yy, xx = np.mgrid[:n * f, :n * f]
    y_mm = (yy + 0.5) * fine - (cy + 0.5) * px - oy
    x_mm = (xx + 0.5) * fine - (cx + 0.5) * px - ox
    plate = (np.abs(y_mm) <= hh) & (np.abs(x_mm) <= hw)
    val = np.where(plate, plate_signal, water)
    for d, _, _, holes in _array_layout(rp):
        for r, c in holes.reshape(-1, 2):
            val[plate & ((y_mm - r) ** 2 + (x_mm - c) ** 2 <= (d / 2) ** 2)] = water
    if psf_mm > 0:
        val = ndimage.gaussian_filter(val, psf_mm / fine)
    return val.reshape(n, f, n, f).mean(axis=(1, 3))


def mr_acr(when: datetime, station="MR1", signal=1000.0, noise=10.0, nonuniformity=0.04,
           ghost=0.0, diameter_mm=190.0, freq_mhz=63.8765, seed=0, series_desc="ACR AX T1",
           psf_mm=0.35, transmit_gain=None, centre_offset_mm=(0.0, 0.0, 0.0), study_uid=None,
           phantom="large", fov_mm=250.0):
    """11-slice axial ACR-like series. Slice 1 contains a resolution insert; psf_mm controls
    blurring (0.35 resolves 0.9 mm holes, ~0.8 loses them). centre_offset_mm = phantom (x, y, z)."""
    from .analysis.mri_acr import settings
    st = settings({"phantom": phantom})
    if diameter_mm == 190.0 and phantom != "large":
        diameter_mm = st["diameter_mm"]
    rng = np.random.default_rng(seed)
    n, px = 256, fov_mm / 256
    yy, xx = np.mgrid[:n, :n]
    cy = n / 2 - 0.5 + centre_offset_mm[1] / px
    cx = n / 2 - 0.5 + centre_offset_mm[0] / px
    r = np.hypot(yy - cy, xx - cx) * px
    R = diameter_mm / 2
    sub = (np.arange(4) + 0.5) / 4 - 0.5
    cover = np.zeros((n, n))
    for dy in sub:
        for dx in sub:
            cover += np.hypot(yy + dy - cy, xx + dx - cx) * px <= R
    cover /= 16
    study, series = study_uid or generate_uid(), generate_uid()
    out = []
    for k in range(st["n_slices"]):
        inside = r <= R
        # left-right linear intensity gradient gives a known PIU;
        # edge pixels get partial-volume coverage like a real acquisition
        grad = 1 + nonuniformity * (xx - cx) / (R / px)
        img = signal * grad * cover
        if k == 0:
            ins = _res_insert(n, px, cy, cx, psf_mm, 1.0, 0.05, st["resolution"])
            img = img * ins
        if ghost:
            shifted = np.roll(img, n // 2, axis=0) * ghost
            img = img + np.where(inside, 0, shifted)
        re = img + rng.normal(0, noise, img.shape)
        im = rng.normal(0, noise, img.shape)
        img = np.hypot(re, im)
        ds = _base(MR_IMAGE, "MR", station, series_desc, when, study, series, inst=k + 1)
        ds.Manufacturer = "GE MEDICAL SYSTEMS"
        ds.PixelSpacing = [px, px]
        ds.SliceThickness = 5
        ds.ImagingFrequency = freq_mhz
        ds.MagneticFieldStrength = 1.5
        ds.ImagePositionPatient = [-(n / 2 - 0.5) * px, -(n / 2 - 0.5) * px, -50 + k * 10.0 - centre_offset_mm[2]]
        ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
        if transmit_gain is not None:
            ds.add_new((0x0019, 0x0010), "LO", "GEMS_ACQU_01")
            ds.add_new((0x0019, 0x1094), "SS", int(transmit_gain))
        _pixels(ds, img)
        out.append(ds)
    return out


def mr_localizer(when: datetime, station="MR1", study_uid=None, length_mm=148.0, diameter_mm=190.0,
                 si_offset_mm=0.0, ap_offset_mm=0.0, signal=800.0, noise=8.0, seed=0,
                 series_desc="3pl loc SAG"):
    """Sagittal localizer: rows run head->foot (-z), columns anterior->posterior (+y)."""
    rng = np.random.default_rng(seed)
    n, px = 256, 1.0
    yy, xx = np.mgrid[:n, :n]
    z = (n / 2 - 0.5 - yy) * px      # +z = superior = up
    y = (xx - (n / 2 - 0.5)) * px    # +y = posterior = right
    img = np.zeros((n, n))
    f = 4
    for dy in (np.arange(f) + 0.5) / f - 0.5:
        for dx in (np.arange(f) + 0.5) / f - 0.5:
            zz, yv = z - dy * px, y + dx * px
            img += (np.abs(zz - si_offset_mm) <= length_mm / 2) & (np.abs(yv - ap_offset_mm) <= diameter_mm / 2)
    img = signal * img / f ** 2
    img = np.hypot(img + rng.normal(0, noise, img.shape), rng.normal(0, noise, img.shape))
    ds = _base(MR_IMAGE, "MR", station, series_desc, when, study_uid or generate_uid(), generate_uid())
    ds.Manufacturer = "GE MEDICAL SYSTEMS"
    ds.SeriesNumber = 0
    ds.ImageType = ["ORIGINAL", "PRIMARY", "LOCALIZER"]
    ds.PixelSpacing = [px, px]
    ds.ImagingFrequency = 63.8765
    ds.ImageOrientationPatient = [0, 1, 0, 0, 0, -1]
    ds.ImagePositionPatient = [0.0, -(n / 2 - 0.5) * px, (n / 2 - 0.5) * px]
    _pixels(ds, img)
    return [ds]


def mammo_acr(when: datetime, station="MAMMO1", background=2000.0, disk_contrast=0.05, noise=25.0,
              heel=0.04, kvp=29, mas=80.0, agd_mgy=1.5, seed=0, series_desc="ACR Phantom QC"):
    rng = np.random.default_rng(seed)
    rows, cols, px = 1200, 960, 0.1   # 120 x 96 mm crop
    yy, xx = np.mgrid[:rows, :cols]
    img = np.full((rows, cols), 300.0)          # direct exposure (dark in presentation)
    ph = (yy > 150) & (yy < 1050) & (xx > 0) & (xx < 800)  # phantom against chest wall (left)
    img[ph] = background * (1 + heel * (yy[ph] - rows / 2) / rows)
    dr, dc = 600, 500
    disk = np.hypot(yy - dr, xx - dc) <= 50       # 10 mm disk
    img[disk & ph] *= 1 + disk_contrast
    img += rng.normal(0, noise, img.shape)
    ds = _base(MG_IMAGE, "MG", station, series_desc, when, generate_uid(), generate_uid())
    ds.ImagerPixelSpacing = [px, px]
    ds.PixelSpacing = [px, px]
    ds.KVP, ds.Exposure = kvp, int(mas)
    ds.OrganDose = agd_mgy / 100.0
    ds.PresentationIntentType = "FOR PRESENTATION"
    _pixels(ds, np.clip(img, 0, 65535))
    return [ds]


def write(datasets, folder: Path) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for ds in datasets:
        p = folder / f"{ds.SOPInstanceUID}.dcm"
        ds.save_as(p, enforce_file_format=True)
        paths.append(p)
    return paths


def mammo_flat(when: datetime, station="MAMMO1", study_uid=None, signal=2000.0, noise=20.0, heel=0.08,
               dust=False, line=False, bad_pixels=0, seed=0, series_desc="Flat Field 4cm Acrylic"):
    """4 cm acrylic flat-field exposure covering the detector, with optional artifacts:
    dust = 1.5 mm spot of -3 %, line = a column +0.6 % over most of the image,
    bad_pixels = number of isolated dead pixels."""
    rng = np.random.default_rng(seed)
    rows, cols, px = 1500, 1200, 0.1
    yy, xx = np.mgrid[:rows, :cols]
    img = signal * (1 + heel * (yy - rows / 2) / rows) + rng.normal(0, noise, (rows, cols))
    if dust:
        img[np.hypot(yy - 400, xx - 300) <= 7.5] *= 0.97
    if line:
        img[200:1300, 700] *= 1.006
    for k in range(bad_pixels):
        img[300 + 97 * k, 250 + 61 * k] = 0
    ds = _base(MG_IMAGE, "MG", station, series_desc, when, study_uid or generate_uid(), generate_uid())
    ds.ImagerPixelSpacing = [px, px]
    ds.PixelSpacing = [px, px]
    ds.KVP, ds.Exposure = 28, 100
    ds.PresentationIntentType = "FOR PROCESSING"
    _pixels(ds, np.clip(img, 0, 65535))
    return [ds]


NM_IMAGE = "1.2.840.10008.5.1.4.1.1.20"
DX_IMAGE = "1.2.840.10008.5.1.4.1.1.1.1"   # Digital X-Ray For Presentation


def _ct_series(slices, when, station, series_desc, px, kvp=120, ctdivol=None):
    study, series = generate_uid(), generate_uid()
    out = []
    n = slices[0][1].shape[0]
    for k, (z, img) in enumerate(slices):
        ds = _base(CT_IMAGE, "CT", station, series_desc, when, study, series, inst=k + 1)
        ds.PixelSpacing = [px, px]
        ds.SliceThickness = 5
        ds.KVP = kvp
        if ctdivol is not None:
            ds.CTDIvol = ctdivol
        ds.ImagePositionPatient = [-n * px / 2, -n * px / 2, z]
        ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
        _pixels(ds, img, 1.0, -1024.0)
        out.append(ds)
    return out


def ct_acr(when: datetime, station="CT2", noise=5.0, water_hu=0.0, bone_hu=955.0, edge_offset=0.0,
           rod_contrast=6.0, ctdivol=14.0, seed=0, series_desc="ACR CT Phantom"):
    """Simplified ACR CT (Gammex 464): module 1 inserts, module 2 low-contrast rod, module 3 uniform,
    module 4 (just water here). Slices every 10 mm through the 4 x 40 mm modules."""
    rng = np.random.default_rng(seed)
    n, px = 512, 0.49
    yy, xx = np.mgrid[:n, :n]
    cy = cx = n / 2 - 0.5
    r = np.hypot(yy - cy, xx - cx) * px
    R = 100.0
    out = []
    for z in np.arange(5.0, 160.0, 10.0):
        module = int(z // 40) + 1
        img = np.full((n, n), -1000.0)
        inside = r <= R
        bg = 90.0 if module == 2 else water_hu
        img[inside] = bg + edge_offset * (r[inside] / R) ** 2
        if module == 1:
            for ang, hu in ((45, -1000.0), (135, bone_hu), (225, -95.0), (315, 120.0)):
                a = np.deg2rad(ang)
                ry, rx = cy - 50 / px * np.sin(a), cx + 50 / px * np.cos(a)
                img[np.hypot(yy - ry, xx - rx) * px <= 12.5] = hu
        if module == 2:
            a = np.deg2rad(60)
            ry, rx = cy - 60 / px * np.sin(a), cx + 60 / px * np.cos(a)
            img[np.hypot(yy - ry, xx - rx) * px <= 12.5] += rod_contrast
        img += rng.normal(0, noise, img.shape) * inside + rng.normal(0, 2, img.shape) * ~inside
        out.append((float(z), img))
    return _ct_series(out, when, station, series_desc, px, ctdivol=ctdivol)


def catphan(when: datetime, station="CT2", noise=4.0, teflon_hu=990.0, model="catphan600", seed=0,
            series_desc="Catphan QA"):
    """Simplified Catphan: CTP404 at z=0 (7 inserts on a 58.5 mm ring), CTP515 15 mm 1 % disk, CTP486 uniform."""
    rng = np.random.default_rng(seed)
    n, px = 512, 0.39
    yy, xx = np.mgrid[:n, :n]
    cy = cx = n / 2 - 0.5
    r = np.hypot(yy - cy, xx - cx) * px
    R = 100.0
    offs = {"catphan504": (30, 65), "catphan600": (110, 160), "catphan604": (110, 160)}[model]
    zs = sorted({0.0, -float(offs[0]), -float(offs[1]), -20.0, -50.0, -80.0, -130.0})
    out = []
    mats = [-1000.0, -200.0, -100.0, -35.0, 120.0, 340.0, teflon_hu]
    for z in zs:
        img = np.full((n, n), -1000.0)
        img[r <= R] = 0.0  # module bodies are close to water
        if z == 0:
            for i, hu in enumerate(mats):
                a = np.deg2rad(90 + i * 360 / 8)
                ry, rx = cy - 58.5 / px * np.sin(a), cx + 58.5 / px * np.cos(a)
                img[np.hypot(yy - ry, xx - rx) * px <= 6.0] = hu
        if z == -offs[0]:
            a = np.deg2rad(30)
            ry, rx = cy - 50 / px * np.sin(a), cx + 50 / px * np.cos(a)
            img[np.hypot(yy - ry, xx - rx) * px <= 7.5] += 10.0
        img += rng.normal(0, noise, img.shape) * (r <= R) + rng.normal(0, 2, img.shape) * (r > R)
        out.append((z, img))
    # Catphan outer diameter is 200 mm but measurement modules are 150 mm; simulate 150 mm
    out2 = []
    for z, img in out:
        img = img.copy()
        img[(r > 75.0)] = -1000.0 + rng.normal(0, 2, img.shape)[(r > 75.0)]
        out2.append((z, img))
    return _ct_series(out2, when, station, series_desc, px)


def nm_flood(when: datetime, station="NM1", counts_per_pixel=400.0, hot_spot=0.0, heads=2, seed=0,
             series_desc="Intrinsic Flood"):
    """Flood image per head (multi-frame), 256 x 256 at 2.2 mm, field 540 x 400 mm rectangle."""
    rng = np.random.default_rng(seed)
    n, px = 256, 2.2
    yy, xx = np.mgrid[:n, :n]
    field = (np.abs(yy - n / 2) * px <= 200) & (np.abs(xx - n / 2) * px <= 270)
    frames = []
    for h in range(heads):
        lam = np.where(field, counts_per_pixel, 0.0)
        if hot_spot and h == 0:
            lam = lam * (1 + hot_spot * np.exp(-((yy - 100) ** 2 + (xx - 150) ** 2) / (2 * 8.0 ** 2)))
        frames.append(rng.poisson(lam).astype(np.uint16))
    arr = np.stack(frames)
    ds = _base(NM_IMAGE, "NM", station, series_desc, when, generate_uid(), generate_uid())
    ds.PixelSpacing = [px, px]
    ds.NumberOfFrames = heads
    ds.Rows, ds.Columns = n, n
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.PixelData = arr.tobytes()
    return [ds]


def dx_flat(when: datetime, station="DR1", signal=3000.0, noise=30.0, heel=0.06, dust=False, seed=0,
            series_desc="QC Flat Field"):
    rng = np.random.default_rng(seed)
    rows, cols, px = 1400, 1400, 0.3   # 42 x 42 cm detector at 0.3 mm (downsampled)
    yy, xx = np.mgrid[:rows, :cols]
    img = signal * (1 + heel * (xx - cols / 2) / cols) + rng.normal(0, noise, (rows, cols))
    if dust:
        img[np.hypot(yy - 500, xx - 800) <= 6] *= 0.96
    ds = _base(DX_IMAGE, "DX", station, series_desc, when, generate_uid(), generate_uid())
    ds.ImagerPixelSpacing = [px, px]
    ds.PixelSpacing = [px, px]
    ds.KVP, ds.ExposureIndex = 70, 400
    ds.PresentationIntentType = "FOR PROCESSING"
    _pixels(ds, np.clip(img, 0, 65535))
    return [ds]


PET_IMAGE = "1.2.840.10008.5.1.4.1.1.128"


def pet_uniform(when: datetime, station="PET1", suv_error=0.0, activity_mbq=70.0, weight_kg=6.3, minutes_after=60,
                noise_cov=0.05, slices=40, seed=0, series_desc="PET Daily QC Uniform"):
    """Uniform cylinder (200 mm) in Bq/ml with correct DICOM dose information; suv_error biases the image."""
    from pydicom.dataset import Dataset
    rng = np.random.default_rng(seed)
    n, px = 128, 4.0
    yy, xx = np.mgrid[:n, :n]
    inside = np.hypot(yy - n / 2 + 0.5, xx - n / 2 + 0.5) * px <= 100
    t_dose = when
    t_scan = when + __import__("datetime").timedelta(minutes=minutes_after)
    decayed = activity_mbq * 1e6 * 0.5 ** (minutes_after * 60 / 6586.2)
    conc = decayed / (weight_kg * 1000) * (1 + suv_error)
    study, series = generate_uid(), generate_uid()
    out = []
    for k in range(slices):
        img = np.where(inside, conc * (1 + rng.normal(0, noise_cov, (n, n))), 0.0)
        ds = _base(PET_IMAGE, "PT", station, series_desc, t_scan, study, series, inst=k + 1)
        ds.PixelSpacing = [px, px]
        ds.SliceThickness = 4
        ds.ImagePositionPatient = [-n * px / 2, -n * px / 2, k * 4.0]
        ds.ImageOrientationPatient = [1, 0, 0, 0, 1, 0]
        ds.Units, ds.DecayCorrection = "BQML", "START"
        ds.PatientWeight = weight_kg
        rp = Dataset()
        rp.RadionuclideTotalDose = activity_mbq * 1e6
        rp.RadionuclideHalfLife = 6586.2
        rp.RadiopharmaceuticalStartTime = t_dose.strftime("%H%M%S")
        ds.RadiopharmaceuticalInformationSequence = [rp]
        _pixels(ds, img, slope=round(conc * 2 / 30000, 6) or 1.0)
        out.append(ds)
    return out


def nm_bars(when: datetime, station="NM1", fwhm_mm=3.8, bars=(2.0, 2.5, 3.0, 3.5), counts=300.0, seed=0,
            series_desc="Intrinsic Bar Phantom"):
    """Four-quadrant bar phantom (lead bars absorb), blurred with a Gaussian of `fwhm_mm`, Poisson noise."""
    from scipy import ndimage as ndi
    rng = np.random.default_rng(seed)
    n, px = 512, 1.0
    yy, xx = np.mgrid[:n, :n]
    field = (np.abs(yy - n / 2) <= 200) & (np.abs(xx - n / 2) <= 240)
    img = np.ones((n, n))
    for q, w in enumerate(bars):
        top, left = q // 2, q % 2
        sel = ((yy < n / 2) if top == 0 else (yy >= n / 2)) & ((xx < n / 2) if left == 0 else (xx >= n / 2))
        coord = xx if q % 2 == 0 else yy          # alternate bar direction
        img[sel & ((coord // (w / px)) % 2 == 0)] = 0.03
    img = ndi.gaussian_filter(img, fwhm_mm / 2.3548 / px) * field
    arr = rng.poisson(img * counts).astype(np.uint16)
    ds = _base(NM_IMAGE, "NM", station, series_desc, when, generate_uid(), generate_uid())
    ds.PixelSpacing = [px, px]
    _pixels(ds, arr.astype(float))
    return [ds]


# A made-up "vendor" QC phantom for the phantom builder: 200 mm water-like disc with four inserts on a
# 60 mm ring (+120, +340, -95, -1000 relative units) and a 2 mm pin 40 mm right of centre.
VENDOR_INSERTS = [  # (name, angle deg clockwise from 12 o'clock, radius mm, value)
    ("bone", 0, 10.0, 950.0), ("acrylic", 90, 10.0, 120.0), ("poly", 180, 10.0, -95.0), ("air", 270, 10.0, -1000.0)]


def vendor_phantom(when: datetime, station="CT1", modality="CT", series_desc="Vendor QC Phantom", noise=5.0,
                   shift_mm=(0.0, 0.0), rotation=0.0, px=0.5, n=None, insert_scale=1.0, seed=0, n_slices=3):
    rng = np.random.default_rng(seed)
    n = n or int(round(256 / px))
    yy, xx = np.mgrid[:n, :n]
    cy, cx = n / 2 - 0.5 + shift_mm[1] / px, n / 2 - 0.5 + shift_mm[0] / px
    dy, dx = (yy - cy) * px, (xx - cx) * px
    study, series = generate_uid(), generate_uid()
    out = []
    for k in range(n_slices):
        img = np.full((n, n), -1000.0)
        img[np.hypot(dy, dx) <= 100] = 0.0
        for _, ang, rad, val in VENDOR_INSERTS:
            a = np.radians(ang + rotation)
            iy, ix = -60 * np.cos(a), 60 * np.sin(a)
            img[np.hypot(dy - iy, dx - ix) <= rad] = val * insert_scale if val > -1000 else -1000.0
        a = np.radians(90 + rotation)
        img[np.hypot(dy + 40 * np.cos(a), dx - 40 * np.sin(a)) <= 1.0] = 1500.0
        img = img + rng.normal(0, noise, img.shape) * (img > -900)
        sop = CT_IMAGE if modality == "CT" else MR_IMAGE
        ds = _base(sop, modality, station, series_desc, when, study, series, inst=k + 1)
        ds.PixelSpacing = [px, px]
        ds.SliceThickness = 5.0
        if modality == "CT":
            _pixels(ds, img, slope=1.0, intercept=-1024.0)
        else:
            _pixels(ds, np.clip(img + 1000, 0, None))
        out.append(ds)
    return out


# Made-up multi-test phantom for the phantom builder tools (positions in mm from centre, x right, y down):
FEATURE = {
    "ramp": (0.0, -55.0),        # bright 10:1 ramp seen as a bar 10 x slice thickness long (along x), 4 mm tall
    "ramp2": (0.0, -45.0),       # second ramp, opposite tilt (crossed pair)
    "edge": (50.0, 0.0),         # 30 mm square block tilted 5 deg, for edge MTF
    "bars": [(-60.0, 35.0, 0.5), (-40.0, 35.0, 0.75), (-20.0, 35.0, 1.0), (0.0, 35.0, 1.5)],   # x, y, lp/mm
    "lcd": [(-40.0, 65.0, 8.0), (-20.0, 65.0, 4.0), (0.0, 65.0, 2.0), (20.0, 65.0, 1.0), (40.0, 65.0, 0.3)],  # contrast
    "pins": {"a": (-70.0, -30.0), "b": (-70.0, 30.0), "c": (-30.0, -30.0)},
}


def feature_phantom(when: datetime, station="MR2", modality="MR", series_desc="Vendor ACR-style test", px=0.25,
                    blur_mm=0.25, slice_mm=5.0, slice2_mm=None, noise=2.0, rotation=0.0, shift_mm=(0.0, 0.0),
                    diameter=180.0, seed=0, lcd_r=3.0):
    """Known answers: edge/bars blurred by a Gaussian (sigma blur_mm) plus the pixel aperture; ramp bar lengths
    10 x slice_mm (and 10 x slice2_mm); LCD disc contrasts as listed on a 100 background with SD `noise`."""
    rng = np.random.default_rng(seed)
    over = 4
    n = int(round((diameter + 30) / px))
    N = n * over
    h = px / over
    yy, xx = np.mgrid[:N, :N]
    cy, cx = N / 2 - 0.5 + shift_mm[1] / h, N / 2 - 0.5 + shift_mm[0] / h
    a = np.radians(rotation)
    X0, Y0 = (xx - cx) * h, (yy - cy) * h
    X, Y = X0 * np.cos(a) + Y0 * np.sin(a), -X0 * np.sin(a) + Y0 * np.cos(a)    # phantom frame
    img = np.zeros((N, N), dtype=np.float32)
    img[np.hypot(X, Y) <= diameter / 2] = 100.0
    rx, ry = FEATURE["ramp"]
    img[(np.abs(X - rx) <= 5 * slice_mm) & (np.abs(Y - ry) <= 2)] = 400.0
    rx, ry = FEATURE["ramp2"]
    img[(np.abs(X - rx) <= 5 * (slice2_mm or slice_mm)) & (np.abs(Y - ry) <= 2)] = 400.0
    ex, ey = FEATURE["edge"]
    e = np.radians(5.0)
    U, V = (X - ex) * np.cos(e) + (Y - ey) * np.sin(e), -(X - ex) * np.sin(e) + (Y - ey) * np.cos(e)
    img[(np.abs(U) <= 15) & (np.abs(V) <= 15)] = 300.0
    for bx, by, f in FEATURE["bars"]:
        box = (np.abs(X - bx) <= 4) & (np.abs(Y - by) <= 4)
        on = (np.floor((X - bx + 4) * f * 2) % 2) == 0
        img[box & on] = 300.0
    for (lx, ly, c) in FEATURE["lcd"]:
        img[np.hypot(X - lx, Y - ly) <= lcd_r] = 100.0 + c
    for (px_, py_) in FEATURE["pins"].values():
        img[np.hypot(X - px_, Y - py_) <= 1.0] = 600.0
    from scipy import ndimage as ndi
    img = ndi.gaussian_filter(img, blur_mm / h)
    img = img.reshape(n, over, n, over).mean(axis=(1, 3))            # pixel aperture
    img = img + rng.normal(0, noise, img.shape) * (img > 20)
    sop = MR_IMAGE if modality == "MR" else CT_IMAGE
    ds = _base(sop, modality, station, series_desc, when, generate_uid(), generate_uid(), inst=1)
    ds.PixelSpacing = [px, px]
    ds.SliceThickness = slice_mm
    _pixels(ds, np.clip(img, 0, None))
    return [ds]
