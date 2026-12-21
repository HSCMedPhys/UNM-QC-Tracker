"""Turn DICOM files into scored QC sessions.

A session is one (study, protocol) pair. Each image in the study is assigned a *role*
from the protocol's `images:` rules (e.g. MRI "axial" and "localizer", mammo "phantom"
and "flat"), so a test that needs several series or images is analysed together.
Images that arrive later for the same study are added and the session is re-analysed.
"""
from __future__ import annotations

import logging
import re
import shutil
import threading
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np
import pydicom
from pydicom.errors import InvalidDicomError

from . import alerts, overlay
from .analysis import REGISTRY, AnalysisError
from .config import AppConfig, ProtocolDef, ScannerDef
from . import privacy
from .db import Baseline, Measurement, QCSession, UnmatchedSeries, audit, now_local
from .scoring import CONTEXT_LABELS, contexts, effective, overall, score

log = logging.getLogger("qcapp.pipeline")

HEADER_TAGS = [
    "Modality", "Manufacturer", "ManufacturerModelName", "StationName", "DeviceSerialNumber",
    "InstitutionName", "SoftwareVersions", "StudyDescription", "SeriesDescription", "ProtocolName",
    "ImageType", "PatientID", "PatientName", "StudyDate", "StudyTime", "SeriesDate", "SeriesTime",
    "AcquisitionDate", "AcquisitionTime", "KVP", "XRayTubeCurrent", "Exposure", "ConvolutionKernel",
    "SliceThickness", "PixelSpacing", "ImagerPixelSpacing", "Rows", "Columns",
    "MagneticFieldStrength", "ImagingFrequency", "RepetitionTime", "EchoTime", "ReceiveCoilName",
    "AnodeTargetMaterial", "FilterMaterial", "BodyPartThickness", "OrganDose", "PresentationIntentType",
    "ViewPosition", "ImageLaterality",
]


def orientation(ds) -> str | None:
    iop = getattr(ds, "ImageOrientationPatient", None)
    if not iop or len(iop) != 6:
        return None
    n = np.abs(np.cross(np.array(iop[:3], float), np.array(iop[3:], float)))
    return ("SAGITTAL", "CORONAL", "AXIAL")[int(np.argmax(n))]


def header_dict(ds) -> dict:
    out = {}
    for t in HEADER_TAGS:
        v = getattr(ds, t, None)
        if v in (None, ""):
            continue
        if isinstance(v, pydicom.multival.MultiValue):
            v = [float(x) if isinstance(x, (int, float, pydicom.valuerep.DSfloat)) else str(x) for x in v]
        elif isinstance(v, (pydicom.valuerep.DSfloat, pydicom.valuerep.IS)):
            v = float(v)
        else:
            v = str(v)
        out[t] = v
    o = orientation(ds)
    if o:
        out["Orientation"] = o  # derived: AXIAL / SAGITTAL / CORONAL, usable in rules
    return out


def acquired_at(ds) -> datetime | None:
    for d, t in (("AcquisitionDate", "AcquisitionTime"), ("SeriesDate", "SeriesTime"),
                 ("ContentDate", "ContentTime"), ("StudyDate", "StudyTime")):
        dv = getattr(ds, d, None)
        if dv:
            tv = str(getattr(ds, t, "") or "000000").split(".")[0].ljust(6, "0")[:6]
            try:
                return datetime.strptime(str(dv) + tv, "%Y%m%d%H%M%S")
            except ValueError:
                continue
    return None


def _rules_match(rules: dict, hdr: dict) -> bool:
    for tag, pattern in rules.items():
        val = hdr.get(tag)
        if val is None:
            return False
        if isinstance(val, list):
            val = "\\".join(str(x) for x in val)
        if not re.search(str(pattern), str(val), re.IGNORECASE):
            return False
    return True


def match_role(protocol: ProtocolDef, hdr: dict) -> str | None:
    if protocol.kind != "image" or not protocol.images:
        return None
    if not _rules_match(protocol.identify, hdr):
        return None
    return next((role for role, rules in protocol.images.items() if _rules_match(rules, hdr)), None)


def route(cfg: AppConfig, hdr: dict) -> tuple[ScannerDef | None, ProtocolDef | None, str | None, str]:
    scanner = next((s for s in cfg.scanners.values()
                    if s.match and getattr(s, "active", True) and _rules_match(s.match, hdr)), None)
    if scanner is None:
        return None, None, None, (
            f"No scanner matched (Modality={hdr.get('Modality')!r}, StationName={hdr.get('StationName')!r}, "
            f"DeviceSerialNumber={hdr.get('DeviceSerialNumber')!r})")
    # phantom-builder designs are site-specific, so they are tried before the broader built-in rules
    order = sorted(scanner.protocols, key=lambda pid: cfg.protocols[pid].analysis != "roi_phantom")
    for pid in order:
        p = cfg.protocols[pid]
        role = match_role(p, hdr)
        if role:
            return scanner, p, role, ""
    return scanner, None, None, (
        f"Scanner '{scanner.id}' matched but no protocol recognised SeriesDescription="
        f"{hdr.get('SeriesDescription')!r}")


def _read(f: Path):
    try:
        ds = pydicom.dcmread(f)
    except (InvalidDicomError, OSError):
        return None
    if "PixelData" not in ds:
        return None
    ds.filename = str(f)
    return ds


def read_folder(folder: Path) -> list:
    return [ds for f in sorted(folder.rglob("*")) if f.is_file() and (ds := _read(f)) is not None]


def read_session_dir(folder: Path) -> dict[str, list]:
    """Session archive layout: <session dir>/<role>/<SOPInstanceUID>.dcm"""
    out: dict[str, list] = {}
    if folder.exists():
        for role_dir in sorted(p for p in folder.iterdir() if p.is_dir()):
            dsets = read_folder(role_dir)
            if dsets:
                out[role_dir.name] = dsets
    return out


def _change_note(mdef, value, pv) -> str:
    from .scoring import change
    if not pv:
        return f"{mdef.label}: first result, nothing to compare with yet"
    p, when = pv
    pu = (mdef.previous or {}).get("units", "abs")
    extra = f" ({change(mdef, value, p):.2f} ppm)" if pu == "ppm" else (
        f" ({change(mdef, value, p) * 100:.1f}%)" if pu == "relative" else "")
    return f"{mdef.label}: {value - p:+.1f} {mdef.units}{extra} since {when:%Y-%m-%d}".replace("  ", " ")


def _safe(s: str) -> str:
    return "".join(ch for ch in s if ch.isalnum() or ch in ".-_")[:120] or "unknown"


class Pipeline:
    def __init__(self, cfg: AppConfig, Session):
        self.cfg = cfg
        self.Session = Session
        self._lock = threading.RLock()
        for d in (cfg.incoming_dir, cfg.archive_dir, cfg.overlay_dir):
            d.mkdir(parents=True, exist_ok=True)
        from . import catalog
        from .analysis import load_plugins
        load_plugins(cfg.plugins_dir)
        catalog.reload(cfg, Session)  # equipment, test-builder tests and limit overrides from the DB

    # ------------------------------------------------------------------ ingest
    def process_folder(self, folder: Path, source: str = "dicom", move: bool = True,
                       force: tuple[str, str] | None = None) -> list[int]:
        """Analyse every image under `folder`. Returns created/updated session ids.

        `force=(scanner_id, protocol_id)` skips scanner/protocol routing (inbox assignment).
        """
        groups: dict[tuple, list] = defaultdict(list)  # (scanner, protocol, study) -> [(ds, role)]
        unmatched: dict[str, list] = defaultdict(list)  # series uid -> [(ds, reason, study)]
        guard = privacy.settings(self.cfg)
        flagged: dict[str, list] = defaultdict(list)   # station -> attribute names removed
        rejected = 0
        for ds in read_folder(folder):
            phi = privacy.check(ds, self.cfg)
            hdr = header_dict(ds)   # routing may use PatientName/ID patterns, so decide first
            if phi:
                station = str(getattr(ds, "StationName", "") or getattr(ds, "Modality", "") or "unknown")
                if guard["action"] == "reject":
                    rejected += 1
                    flagged[station] += []
                    if move:
                        Path(ds.filename).unlink(missing_ok=True)
                    continue
                flagged[station] += privacy.strip(ds)
            study = str(getattr(ds, "StudyInstanceUID", "") or "nostudy")
            if force:
                scanner, protocol = self.cfg.scanners[force[0]], self.cfg.protocols[force[1]]
                role = match_role(protocol, hdr) or next(iter(protocol.images))
                reason = ""
            else:
                scanner, protocol, role, reason = route(self.cfg, hdr)
            if phi and guard["action"] == "quarantine":
                scanner = protocol = None
                reason = f"Held for review: {phi}. Patient identifiers were removed."
            if scanner and protocol:
                gid = study
                if protocol.group_by == "day":
                    when = acquired_at(ds)
                    gid = f"day-{when:%Y%m%d}" if when else study
                groups[(scanner.id, protocol.id, gid)].append((ds, role))
            else:
                unmatched[str(getattr(ds, "SeriesInstanceUID", "unknown"))].append((ds, reason, study))

        if flagged:
            self._record_phi(flagged, guard["action"], rejected)
        ids = []
        for (sid, pid, study), items in groups.items():
            try:
                ids.append(self._ingest(sid, pid, study, items, source, move, bool(force)))
            except Exception:  # never let one bad study kill the receiver
                log.exception("Failed processing study %s / %s", study, pid)
        matched_studies = {str(getattr(ds, "StudyInstanceUID", "")) for items in groups.values() for ds, _ in items}
        for series_uid, items in unmatched.items():
            try:
                self._unmatched(series_uid, items, matched_studies, move)
            except Exception:
                log.exception("Failed recording unmatched series %s", series_uid)
        return ids

    def _archive(self, ds, dest: Path, move: bool) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        src = Path(ds.filename)
        target = dest / (_safe(str(getattr(ds, "SOPInstanceUID", src.stem))) + ".dcm")
        if src.resolve() == target.resolve():
            return
        if getattr(ds, "_qc_identifiers_removed", None) is not None:
            ds.save_as(target, enforce_file_format=False)   # stored copy without identifiers
            if move:
                src.unlink(missing_ok=True)
        elif move:
            shutil.move(str(src), target)
        else:
            shutil.copy2(src, target)
        ds.filename = str(target)

    def _record_phi(self, flagged: dict, action: str, rejected: int) -> None:
        """Audit that patient identifiers arrived. Only station names and attribute names are kept."""
        with self._lock, self.Session() as db:
            for station, removed in flagged.items():
                attrs = ", ".join(sorted(set(removed))) or "not stored"
                verb = {"reject": "rejected (not stored)", "quarantine": "identifiers removed, held for review",
                        "strip": "identifiers removed"}[action]
                audit(db, "system", "patient_data_guard", f"Image(s) from {station} looked like a real patient: "
                      f"{verb}. Attributes: {attrs}")
            db.commit()
        log.warning("Patient-data guard: %s image group(s) flagged (%s); %d rejected", len(flagged), action, rejected)

    def _unmatched(self, series_uid, items, matched_studies, move) -> None:
        study = items[0][2]
        with self._lock, self.Session() as db:
            # Extra images of a QC study we already track (scouts, other recons...) are ignored
            # quietly instead of filling the inbox.
            if study in matched_studies or db.query(QCSession).filter_by(study_uid=study).first():
                log.info("Ignoring %d image(s) of series %s (part of a tracked QC study)", len(items), series_uid)
                return
            dest = self.cfg.archive_dir / "_unmatched" / _safe(series_uid)
            for ds, _, _ in items:
                self._archive(ds, dest, move)
            reason = items[0][1]
            um = db.query(UnmatchedSeries).filter_by(series_uid=series_uid).one_or_none()
            if um is None:
                db.add(UnmatchedSeries(series_uid=series_uid, reason=reason, tags=header_dict(items[0][0]),
                                       files_dir=str(dest), n_images=len(list(dest.glob("*.dcm")))))
            else:
                um.n_images, um.reason, um.resolved = len(list(dest.glob("*.dcm"))), reason, False
            db.commit()
        log.warning("Unmatched series %s: %s", series_uid, reason)

    def _ingest(self, scanner_id, protocol_id, study, items, source, move, forced) -> int:
        protocol = self.cfg.protocols[protocol_id]
        with self._lock, self.Session() as db:
            key = f"{scanner_id}|{study}|{protocol_id}"
            sess = db.query(QCSession).filter_by(group_key=key).one_or_none()
            if sess is None:
                sess = QCSession(group_key=key)
                db.add(sess)
            dest = self.cfg.archive_dir / scanner_id / _safe(f"{study}_{protocol_id}")
            for ds, role in items:
                self._archive(ds, dest / role, move)
            if sess.locked:
                # Signed records are never changed automatically. Keep the images, log it.
                audit(db, "system", "images_after_lock",
                      f"{len(items)} image(s) arrived for locked session {sess.id}; not re-analysed",
                      scanner_id=scanner_id, session_id=sess.id)
                db.commit()
                log.warning("Session %s is locked; %d new image(s) archived only", sess.id, len(items))
                return sess.id
            images = read_session_dir(dest)
            first = items[0][0]
            primary = images.get(next(iter(protocol.images)), [first])[0]
            sess.scanner_id, sess.protocol_id = scanner_id, protocol_id
            sess.study_uid = str(getattr(primary, "StudyInstanceUID", "")) or None
            sess.series_uid = str(getattr(primary, "SeriesInstanceUID", "")) or None
            sess.acquired_at = acquired_at(primary)
            sess.received_at = now_local()
            sess.source = source
            sess.n_images = sum(len(v) for v in images.values())
            sess.roles = {k: len(v) for k, v in images.items()}
            sess.header = header_dict(primary)
            if any(getattr(ds, "_qc_identifiers_removed", None) is not None for ds, _ in items) \
                    or str(getattr(primary, "PatientIdentityRemoved", "")).upper() == "YES" and \
                    "patient-data guard" in str(getattr(primary, "DeidentificationMethod", "")):
                sess.header["_phi_removed"] = True
            processed = sorted(r for r, dss in images.items()
                               if any(str(getattr(d, "PresentationIntentType", "")).upper() == "FOR PRESENTATION" for d in dss))
            if processed:
                sess.header["_processed_roles"] = processed
            sess.files_dir = str(dest)
            sess.alert_sent = False
            db.flush()
            self._analyse(db, sess, protocol, images)
            if forced:
                for ds, _ in items:
                    um = db.query(UnmatchedSeries).filter_by(
                        series_uid=str(getattr(ds, "SeriesInstanceUID", ""))).one_or_none()
                    if um:
                        um.resolved = True
            db.commit()
            sid, status = sess.id, sess.status
        log.info("Session %s (%s/%s) -> %s", sid, scanner_id, protocol_id, status)
        self._maybe_alert(sid)
        return sid

    # --------------------------------------------------------------- analysis
    def _baselines(self, db, scanner_id: str, protocol_id: str) -> dict[str, float]:
        rows = db.query(Baseline).filter_by(scanner_id=scanner_id, protocol_id=protocol_id).all()
        return {b.metric_key: b.value for b in rows}

    @staticmethod
    def previous_values(db, sess: QCSession, protocol: ProtocolDef) -> dict:
        """Latest earlier value of each metric that is scored against the previous result: key -> (value, when)."""
        keys = {k for k, m in protocol.metrics.items() if m.previous}
        if not keys or sess.acquired_at is None:
            return {}
        out = {}
        earlier = (db.query(QCSession).filter(QCSession.scanner_id == sess.scanner_id,
                                              QCSession.protocol_id == sess.protocol_id,
                                              QCSession.voided.is_(False), QCSession.id != sess.id,
                                              QCSession.acquired_at < sess.acquired_at)
                   .order_by(QCSession.acquired_at.desc()).limit(20))
        for s in earlier:
            for m in s.measurements:
                if m.metric_key in keys and m.metric_key not in out and m.value is not None:
                    out[m.metric_key] = (m.value, s.acquired_at)
            if len(out) == len(keys):
                break
        return out

    def _analyse(self, db, sess: QCSession, protocol: ProtocolDef, images: dict[str, list]) -> None:
        module = REGISTRY.get(protocol.analysis)
        if module is None:
            sess.status, sess.error = "error", f"Unknown analysis '{protocol.analysis}'"
            return
        sess.analysis_version = module.VERSION
        if isinstance((protocol.params or {}).get("design"), dict):      # phantom-builder design version
            sess.analysis_version = f"{module.VERSION} v{protocol.params['design'].get('version', 1)}"
        try:
            result = module.analyze(images, protocol.params)
        except AnalysisError as exc:
            sess.status, sess.error = "error", str(exc)
            result = None
        except Exception as exc:  # unexpected - keep the images, flag it
            log.exception("Analysis crashed")
            sess.status, sess.error = "error", f"Analysis crashed: {exc}"
            result = None

        existing = {m.metric_key: m for m in sess.measurements}
        baselines = self._baselines(db, sess.scanner_id, sess.protocol_id)
        for key, mdef in protocol.metrics.items():
            m = existing.get(key)
            if m is None:
                m = Measurement(metric_key=key, manual=mdef.manual)
                sess.measurements.append(m)
            if not mdef.manual:
                m.value = None if result is None else _clean(result.metrics.get(key))
            m.tolerance_text = mdef.describe()
        self.derive(protocol, sess)
        ctx = contexts(sess.header)
        used = set()
        prev = self.previous_values(db, sess, protocol)
        change_notes = []
        for m in sess.measurements:
            mdef = protocol.metrics.get(m.metric_key)
            if mdef:
                eff, c = effective(mdef, ctx)
                if c:
                    used.add(c)
                m.tolerance_text = eff.describe() + (f" ({CONTEXT_LABELS[c]})" if c else "")
                pv = prev.get(m.metric_key)
                m.status, m.reference = score(eff, m.value, baselines.get(m.metric_key), pv[0] if pv else None)
                if eff.previous and m.value is not None:
                    change_notes.append(_change_note(eff, m.value, pv))

        if result is not None:
            sess.error = "; ".join(result.notes + change_notes + [f"Scored with {CONTEXT_LABELS[c]}" for c in sorted(used)]
                                   + (["Patient identifiers were removed on arrival"] if (sess.header or {}).get("_phi_removed") else [])) or None
            sess.status = overall([m.status for m in sess.measurements])
            self._flag_unmeasured(protocol, sess)
            files = []
            for i, (title, img, rois) in enumerate(result.panels()):
                path = self.cfg.overlay_dir / f"session_{sess.id}_{i}.png"
                overlay.render(img, rois, path)
                files.append({"file": path.name, "title": title})
            sess.overlay_file = files[0]["file"] if files else None
            sess.header = {**(sess.header or {}), "_overlays": files}

    @staticmethod
    def derive(protocol, sess: QCSession) -> None:
        """Compute formula (derived) metrics from the session's other values."""
        from .catalog import eval_formula
        vals = {m.metric_key: m.value for m in sess.measurements}
        for m in sess.measurements:
            mdef = protocol.metrics.get(m.metric_key)
            if mdef and mdef.formula:
                m.value = _clean(eval_formula(mdef.formula, vals))
                vals[m.metric_key] = m.value

    def rescore(self, db, sess: QCSession) -> None:
        protocol = self.cfg.protocols.get(sess.protocol_id)
        if protocol is None:
            return
        if protocol.kind == "image":
            self.derive(protocol, sess)
        baselines = self._baselines(db, sess.scanner_id, sess.protocol_id)
        ctx = contexts(sess.header) if protocol.kind == "image" else []
        prev = self.previous_values(db, sess, protocol)
        for m in sess.measurements:
            mdef = protocol.metrics.get(m.metric_key)
            if mdef:
                mdef, _ = effective(mdef, ctx)
                # keep the baseline the session was originally scored against
                ref = m.reference if m.reference is not None and mdef.baseline else baselines.get(m.metric_key)
                pv = prev.get(m.metric_key)
                m.status, m.reference = score(mdef, m.value, ref, pv[0] if pv else None)
        if sess.status != "error":
            sess.status = overall([m.status for m in sess.measurements])
            if protocol.kind == "image":
                self._flag_unmeasured(protocol, sess)

    @staticmethod
    def _flag_unmeasured(protocol, sess: QCSession) -> None:
        """An automated, scored measurement that could not be made is not a pass: it is a warning."""
        missing = [protocol.metrics[m.metric_key].label for m in sess.measurements
                   if m.status == "missing" and m.metric_key in protocol.metrics
                   and not protocol.metrics[m.metric_key].manual
                   and (protocol.metrics[m.metric_key].required if protocol.metrics[m.metric_key].required is not None
                        else "header" not in protocol.metrics[m.metric_key].label.lower())]
        if missing:
            if sess.status == "pass":
                sess.status = "warn"
            note = f"Not measured: {', '.join(missing)}"
            if note not in (sess.error or ""):
                sess.error = f"{sess.error}; {note}" if sess.error else note

    def reanalyse(self, session_id: int, user: str | None = None) -> None:
        with self._lock, self.Session() as db:
            sess = db.get(QCSession, session_id)
            if sess is None or not sess.files_dir:
                return
            protocol = self.cfg.protocols[sess.protocol_id]
            sess.alert_sent = False
            self._analyse(db, sess, protocol, read_session_dir(Path(sess.files_dir)))
            audit(db, user, "reanalyse", f"session {session_id}")
            db.commit()
        self._maybe_alert(session_id)

    def _maybe_alert(self, session_id: int) -> None:
        try:
            alerts.notify_if_needed(self.cfg, self.Session, session_id)
        except Exception:
            log.exception("Alerting failed")
        try:
            from . import personal
            with self.Session() as db:
                sess = db.get(QCSession, session_id)
                if sess is not None:
                    personal.on_result(self.cfg, db, sess)
                    db.commit()
        except Exception:
            log.exception("Personal notifications failed")


def _clean(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) != float("inf") else None
