"""Patient-data guard.

QC phantom studies should never carry a real patient's identity. Every incoming image is checked before
it is stored. When the patient name (or, if there is no name, the patient ID) does not look like a
phantom registration, the configured action is taken:

  strip       (default) remove the patient identifiers from the stored copy and analyse it as usual
  quarantine  remove the identifiers and hold the series in the Unassigned inbox for an admin to review
  reject      do not store or analyse it; only a log and audit entry are kept (no identifiers)

Identifiers burned into the pixels cannot be detected; phantoms do not have them.
"""
from __future__ import annotations

import re

# Patient-identifying attributes blanked when a study is flagged (DICOM PS3.15 basic profile subset).
IDENTIFYING_TAGS = (
    "PatientName", "PatientID", "PatientBirthDate", "PatientBirthTime", "PatientSex", "PatientAge",
    "PatientAddress", "PatientTelephoneNumbers", "PatientMotherBirthName", "OtherPatientIDs",
    "OtherPatientNames", "OtherPatientIDsSequence", "MedicalRecordLocator", "EthnicGroup",
    "PatientComments", "ReferringPhysicianName", "AccessionNumber", "AdmittingDiagnosesDescription",
    "MilitaryRank", "PatientInsurancePlanCodeSequence", "IssuerOfPatientID",
)

DEFAULT_PHANTOM_WORDS = [
    "phantom", "qc", "qa", "acr", "water", "catphan", "gammex", "cirs", "flood", "nema", "uniformity",
    "uniform", "test", "physics", "physicist", "daily", "weekly", "monthly", "annual", "calibration", "cal",
    "acrylic", "pmma", "flatfield", "flat", "field", "cylinder", "jaszczak", "ge", "siemens", "philips",
    "hologic", "canon", "toshiba", "fuji", "service", "constancy", "monitor", "detector", "dummy", "anon",
    "anonymous", "noname", "unknown", "mammo", "mr", "mri", "ct", "pet", "spect", "nm", "dr", "cr", "dx",
    "us", "large", "medium", "small", "head", "body", "breast", "hd", "sd", "mg",
]

ACTIONS = ("strip", "quarantine", "reject")


def settings(cfg) -> dict:
    raw = getattr(cfg, "privacy", None) or {}
    action = str(raw.get("on_patient_data", "strip")).lower()
    if action not in ACTIONS:
        action = "strip"
    words = {w.lower() for w in (raw.get("phantom_words") or DEFAULT_PHANTOM_WORDS)}
    words |= {w.lower() for w in (raw.get("extra_phantom_words") or [])}
    return {"action": action, "words": words, "enabled": raw.get("enabled", True)}


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z]+", text.lower()) if t]


def looks_like_phantom(text: str, words: set[str]) -> bool:
    """True when every alphabetic word in the name is a phantom/QC word, e.g. 'ACR^PHANTOM', 'QC0001',
    'CT DAILY WATER'. Any other word (a person's name) makes it look like a patient."""
    text = str(text or "").strip()
    if not text:
        return True
    if "phantom" in text.lower():
        return True
    toks = _tokens(text)
    if not toks:           # digits only, e.g. "000123"
        return False
    return all(t in words for t in toks)


def check(ds, cfg) -> str | None:
    """Return a short reason if the image looks like it belongs to a real patient, else None."""
    s = settings(cfg)
    if not s["enabled"]:
        return None
    name = str(getattr(ds, "PatientName", "") or "").strip()
    pid = str(getattr(ds, "PatientID", "") or "").strip()
    if name:
        return None if looks_like_phantom(name, s["words"]) else "patient name does not look like a phantom"
    if pid:
        return None if looks_like_phantom(pid, s["words"]) else "patient ID does not look like a phantom"
    return None


def strip(ds) -> list[str]:
    """Blank identifying attributes in place. Returns the attribute names removed (never their values)."""
    removed = []
    for tag in IDENTIFYING_TAGS:
        if tag in ds:
            removed.append(tag)
            if tag.endswith("Sequence"):
                del ds[tag]
            else:
                setattr(ds, tag, "")
    ds.PatientIdentityRemoved = "YES"
    ds.DeidentificationMethod = "QC app patient-data guard: identifiers removed on arrival"
    ds._qc_identifiers_removed = removed
    return removed
