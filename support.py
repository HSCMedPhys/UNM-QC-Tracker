"""Support without outside access.

* `setup_logging` writes the app log to data/logs/qcapp.log, rotated daily.
* `self_test` checks the things that usually break (DICOM port, PACS, database, disk, mail relay,
  certificates, clock, recent analysis errors) and explains each problem in plain words.
* `build_bundle` makes a diagnostic .zip that an administrator downloads and reviews before sending
  it to a physicist or the vendor. It never contains images or patient data, and passwords, keys and
  (by default) host names, IP addresses and e-mail addresses are masked.

None of this connects outside the hospital network. The only connections the self-test makes are
to services named in the configuration (PACS, mail relay, internal NTP server) and to this server.
"""
from __future__ import annotations

import io
import json
import logging
import logging.handlers
import os
import platform
import re
import shutil
import socket
import struct
import sys
import time
import zipfile
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path

import yaml

from . import __version__

log = logging.getLogger("qcapp.support")

LOG_NAME = "qcapp.log"
SECRET_KEYS = re.compile(r"pass(word)?|secret|token|key$|_key|private|bind_password|credential|hash", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# DICOM person names / IDs that might slip into a log line, e.g. PatientName='DOE^JANE'
PHI_RE = re.compile(r"(Patient\w*|OtherPatient\w*|ReferringPhysicianName|AccessionNumber)\s*[=:]\s*('[^']*'|\"[^\"]*\"|\S+)")
HOST_KEYS = {"host", "smtp_host", "server", "url", "bind", "ntp_server", "uri", "base_dn", "user_dn_template"}


# ------------------------------------------------------------------ logging
class _Scrub(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = PHI_RE.sub(lambda m: f"{m.group(1)}=<removed>", msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        return True


def log_dir(cfg) -> Path:
    return cfg.data_dir / "logs"


def setup_logging(cfg) -> None:
    """Add a daily-rotated file log under data/logs. Safe to call more than once."""
    d = log_dir(cfg)
    d.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    target = str(d / LOG_NAME)
    if any(isinstance(h, logging.handlers.TimedRotatingFileHandler) and h.baseFilename == target
           for h in root.handlers):
        return
    keep = int((cfg.support or {}).get("log_days", 14))
    h = logging.handlers.TimedRotatingFileHandler(target, when="midnight", backupCount=keep, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    h.addFilter(_Scrub())
    root.addHandler(h)
    for other in root.handlers:
        if not any(isinstance(f, _Scrub) for f in other.filters):
            other.addFilter(_Scrub())


# ---------------------------------------------------------------- self-test
def _check(name, status, detail, fix=""):
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def _tcp(host: str, port: int, timeout: float = 3.0) -> str | None:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return None
    except OSError as exc:
        return str(exc) or exc.__class__.__name__


def _cert_days_left(path: str) -> tuple[int | None, str]:
    """Days until a PEM certificate expires (stdlib only)."""
    try:
        from cryptography import x509
        cert = x509.load_pem_x509_certificate(Path(path).read_bytes())
        end = cert.not_valid_after_utc.replace(tzinfo=None)
        return (end - datetime.utcnow()).days, cert.subject.rfc4514_string()
    except Exception as exc:
        return None, str(exc)


def _sntp_offset(server: str, timeout: float = 3.0) -> float:
    """Clock offset in seconds against an internal NTP server (one SNTP request, UDP 123)."""
    pkt = b"\x1b" + 47 * b"\0"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        t0 = time.time()
        s.sendto(pkt, (server, 123))
        data, _ = s.recvfrom(48)
        t1 = time.time()
    secs, frac = struct.unpack("!II", data[40:48])
    server_time = secs - 2208988800 + frac / 2 ** 32
    return server_time - (t0 + t1) / 2


def _os_clock_synced() -> bool | None:
    try:
        import subprocess
        out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                             capture_output=True, text=True, timeout=3)
        v = out.stdout.strip().lower()
        return {"yes": True, "no": False}.get(v)
    except Exception:
        return None


def self_test(cfg, Session, *, receiver_running: bool | None = None) -> list[dict]:
    from .db import AuditLog, QCSession, UnmatchedSeries, now_local
    out: list[dict] = []
    sup = cfg.support or {}

    # database
    try:
        with Session() as db:
            n = db.query(QCSession).count()
            bad = None
            if cfg.db_url.startswith("sqlite"):
                bad = db.execute(__import__("sqlalchemy").text("PRAGMA quick_check")).scalar()
        if bad not in (None, "ok"):
            out.append(_check("Database", "fail", f"Integrity check reported: {bad}",
                              "Stop the app, restore the latest backup of data/qc.sqlite3, and send a diagnostic bundle."))
        else:
            out.append(_check("Database", "pass", f"Opens and passes its integrity check ({n} QC sessions)."))
    except Exception as exc:
        out.append(_check("Database", "fail", f"Cannot open the database: {exc}",
                          "Check that data/ exists, is writable by the app's service account, and the disk is not full."))

    # data folder writable + disk space
    try:
        probe = cfg.data_dir / ".write_test"
        probe.write_text("ok")
        probe.unlink()
        du = shutil.disk_usage(cfg.data_dir)
        free_gb = du.free / 1e9
        warn_gb = float(sup.get("disk_warn_gb", 10))
        st = "pass" if free_gb >= warn_gb else ("warn" if free_gb >= warn_gb / 4 else "fail")
        out.append(_check("Disk space", st, f"{free_gb:.1f} GB free of {du.total / 1e9:.0f} GB on the data volume.",
                          "" if st == "pass" else "Free space or enlarge the volume. DICOM images are kept in data/archive."))
    except Exception as exc:
        out.append(_check("Data folder", "fail", f"Data folder is not writable: {exc}",
                          "Give the app's service account write access to the data folder."))

    # DICOM receiver
    rc = cfg.receiver
    if not rc.get("enabled", True):
        out.append(_check("DICOM receiver", "warn", "Turned off in the configuration (receiver.enabled).",
                          "Images can then only arrive by browser upload."))
    else:
        port = int(rc.get("port", 11112))
        host = rc.get("bind", "0.0.0.0")
        err = _tcp("127.0.0.1" if host in ("0.0.0.0", "::", "") else host, port, 2)
        if err and receiver_running is not False:
            out.append(_check("DICOM receiver", "fail", f"Nothing is listening on port {port} ({err}).",
                              "Restart the app. If it still fails, another program may be using the port; check the log."))
        elif err:
            out.append(_check("DICOM receiver", "warn", f"Not started in this process (port {port}).",
                              "Start the app without --no-receiver to accept images from PACS."))
        else:
            out.append(_check("DICOM receiver", "pass", f"Listening on port {port} as AE title {rc.get('ae_title')}."))

    # PACS association (C-ECHO)
    pe = sup.get("pacs_echo") or {}
    if pe.get("host"):
        try:
            from pynetdicom import AE
            from pynetdicom.sop_class import Verification
            ae = AE(ae_title=rc.get("ae_title", "QCTRACK"))
            ae.add_requested_context(Verification)
            ae.acse_timeout = ae.network_timeout = 5
            assoc = ae.associate(pe["host"], int(pe.get("port", 104)), ae_title=pe.get("ae_title") or "ANY-SCP")
            if assoc.is_established:
                status = assoc.send_c_echo()
                assoc.release()
                ok = status and status.Status == 0
                out.append(_check("PACS connection", "pass" if ok else "warn",
                                  "PACS answered a DICOM echo." if ok else "PACS accepted the association but the echo failed."))
            else:
                out.append(_check("PACS connection", "fail", "PACS refused or did not answer the DICOM association.",
                                  "Ask PACS admins to add this server's AE title, IP and port as a destination, and check "
                                  "support.pacs_echo (host, port, AE title)."))
        except Exception as exc:
            out.append(_check("PACS connection", "fail", f"Echo failed: {exc}", "Check support.pacs_echo and the network path."))
    else:
        out.append(_check("PACS connection", "info", "Not configured (support.pacs_echo).",
                          "Optional: add the PACS host, port and AE title so the self-test can confirm the link."))

    # last images received
    with Session() as db:
        last = db.query(QCSession).filter(QCSession.source == "dicom").order_by(QCSession.received_at.desc()).first()
        unm = db.query(UnmatchedSeries).filter_by(resolved=False).count()
        since = now_local() - timedelta(days=7)
        errs = db.query(QCSession).filter(QCSession.status == "error", QCSession.received_at >= since).count()
        phi = db.query(AuditLog).filter(AuditLog.action == "patient_data_guard", AuditLog.at >= since).count()
    if last is None:
        out.append(_check("Images from PACS", "info", "No images have arrived by DICOM yet."))
    else:
        age = now_local() - last.received_at
        st = "pass" if age < timedelta(days=2) else "warn"
        out.append(_check("Images from PACS", st, f"Last received {last.received_at:%Y-%m-%d %H:%M} ({age.days} day(s) ago).",
                          "" if st == "pass" else "Check that PACS auto-routing to this server is still active."))
    out.append(_check("Unassigned series", "pass" if unm == 0 else "warn", f"{unm} series waiting in Unassigned.",
                      "" if unm == 0 else "Assign them, or add a matching rule so they route automatically."))
    out.append(_check("Analysis errors (7 days)", "pass" if errs == 0 else "warn", f"{errs} session(s) could not be analysed.",
                      "" if errs == 0 else "Open them from the dashboard; the note explains why. Send a bundle if unclear."))
    out.append(_check("Patient-data guard (7 days)", "pass" if phi == 0 else "warn",
                      f"{phi} arrival(s) looked like real patients and were handled ({(cfg.privacy or {}).get('on_patient_data', 'strip')}).",
                      "" if phi == 0 else "Ask PACS admins why non-phantom studies are routed here (see Audit trail)."))

    # mail relay
    em = (cfg.alerts or {}).get("email") or {}
    if em.get("enabled"):
        err = _tcp(em.get("smtp_host", ""), int(em.get("smtp_port", 587)))
        out.append(_check("Mail relay", "pass" if not err else "fail",
                          f"{'Reachable' if not err else 'Cannot reach'} {em.get('smtp_host')}:{em.get('smtp_port')}"
                          + (f" ({err})" if err else "."),
                          "" if not err else "Check the internal relay name and port, and that the firewall allows this server to it."))
    else:
        out.append(_check("Mail relay", "info", "E-mail is turned off.", "Optional: alerts.email with your internal relay."))

    # certificates
    for label, tls in (("Web certificate", (cfg.web or {}).get("tls") or {}), ("DICOM TLS certificate", rc.get("tls") or {})):
        if not tls.get("enabled"):
            if label == "Web certificate":
                out.append(_check(label, "warn", "HTTPS is off in the app.",
                                  "Fine behind a hospital reverse proxy that terminates HTTPS; otherwise enable web.tls."))
            continue
        days, subj = _cert_days_left(tls.get("cert", ""))
        if days is None:
            out.append(_check(label, "fail", f"Cannot read the certificate: {subj}", "Check the cert path and permissions."))
        else:
            st = "pass" if days > 30 else ("warn" if days > 0 else "fail")
            out.append(_check(label, st, f"{subj}: expires in {days} day(s).",
                              "" if st == "pass" else "Ask IT for a renewed certificate from the hospital CA."))

    # clock
    ntp = sup.get("ntp_server")
    if ntp:
        try:
            off = _sntp_offset(ntp)
            st = "pass" if abs(off) < 2 else ("warn" if abs(off) < 60 else "fail")
            out.append(_check("Clock", st, f"{off:+.1f} s compared with {ntp}.",
                              "" if st == "pass" else "Signed records carry timestamps; point the server at the hospital NTP source."))
        except Exception as exc:
            out.append(_check("Clock", "warn", f"No answer from NTP server {ntp}: {exc}", "Check support.ntp_server."))
    else:
        synced = _os_clock_synced()
        out.append(_check("Clock", {True: "pass", False: "warn", None: "info"}[synced],
                          {True: "The operating system reports its clock is synchronised.",
                           False: "The operating system reports its clock is NOT synchronised.",
                           None: "Could not tell whether the clock is synchronised."}[synced],
                          "" if synced else "Point the server at the hospital NTP source, or set support.ntp_server."))

    # secret key permissions
    key = cfg.data_dir / "secret.key"
    if key.exists() and os.name == "posix":
        mode = key.stat().st_mode & 0o077
        out.append(_check("Session key file", "pass" if not mode else "warn",
                          "Readable only by the app's account." if not mode else "data/secret.key is readable by other accounts.",
                          "" if not mode else "Run: chmod 600 data/secret.key"))
    return out


# ---------------------------------------------------------- diagnostic bundle
def redact_config(raw: dict, mask_hosts: bool = True) -> dict:
    def walk(obj, key=""):
        if isinstance(obj, dict):
            return {k: walk(v, str(k)) for k, v in obj.items()}
        if isinstance(obj, list):
            if key == "users":
                return [{"username": "<user>", "role": (u or {}).get("role")} if isinstance(u, dict) else "<user>" for u in obj]
            return [walk(v, key) for v in obj]
        if isinstance(obj, str):
            if SECRET_KEYS.search(key) and obj:
                return "<removed>"
            if mask_hosts and (key in HOST_KEYS or EMAIL_RE.search(obj) or IPV4_RE.search(obj)) and obj not in ("0.0.0.0", "127.0.0.1"):
                return mask_text(obj)
        return obj
    return walk(raw)


def mask_text(text: str, mask_hosts: bool = True) -> str:
    text = PHI_RE.sub(lambda m: f"{m.group(1)}=<removed>", text)
    if mask_hosts:
        text = EMAIL_RE.sub("<email>", text)
        text = IPV4_RE.sub(lambda m: m.group(0) if m.group(0) in ("0.0.0.0", "127.0.0.1") else "<ip>", text)
        text = re.sub(r"\b[a-z0-9-]+(\.[a-z0-9-]+)*\.(org|com|net|edu|local|lan|internal|corp|int|gov)\b", "<host>", text, flags=re.I)
    return text


def _packages() -> dict:
    out = {}
    for name in ("fastapi", "uvicorn", "sqlalchemy", "pydicom", "pynetdicom", "numpy", "scipy", "jinja2",
                 "cryptography", "ldap3", "pillow", "pyyaml", "itsdangerous"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            pass
    return out


def bundle_contents(cfg, Session, days: int = 7) -> dict:
    """Everything that goes in the bundle, as Python objects (used for the review page and the .zip)."""
    from sqlalchemy import func, inspect

    from .db import AuditLog, QCSession, UnmatchedSeries, now_local
    since = now_local() - timedelta(days=days)
    with Session() as db:
        errors = [{"session": s.id, "machine": s.scanner_id, "test": s.protocol_id, "received": f"{s.received_at:%Y-%m-%d %H:%M}",
                   "status": s.status, "analysis": s.analysis_version, "note": s.error,
                   "flagged": {m.metric_key: {"value": m.value, "status": m.status} for m in s.measurements
                               if m.status in ("warn", "fail")}}
                  for s in db.query(QCSession).filter(QCSession.received_at >= since,
                                                       QCSession.status.in_(["error", "fail", "warn"]))
                  .order_by(QCSession.received_at.desc()).limit(300)]
        unmatched = [{"reason": u.reason, "images": u.n_images,
                      "tags": {k: v for k, v in (u.tags or {}).items()
                               if k in ("Modality", "Manufacturer", "ManufacturerModelName", "StationName",
                                        "DeviceSerialNumber", "SeriesDescription", "ProtocolName", "StudyDescription")}}
                     for u in db.query(UnmatchedSeries).filter_by(resolved=False).limit(200)]
        counts = dict(db.query(QCSession.status, func.count()).filter(QCSession.received_at >= since)
                      .group_by(QCSession.status).all())
        system_events = [{"at": f"{a.at:%Y-%m-%d %H:%M}", "action": a.action, "detail": a.detail}
                         for a in db.query(AuditLog).filter(AuditLog.at >= since, AuditLog.user == "system")
                         .order_by(AuditLog.at.desc()).limit(300)]
        tables = {}
        insp = inspect(db.get_bind())
        for t in insp.get_table_names():
            tables[t] = db.execute(__import__("sqlalchemy").text(f'SELECT COUNT(*) FROM "{t}"')).scalar()
    return {"errors": errors, "unmatched": unmatched, "status_counts": counts, "system_events": system_events,
            "tables": tables}


def _log_lines(cfg, days: int, mask_hosts: bool) -> list[tuple[str, str]]:
    d = log_dir(cfg)
    cutoff = time.time() - days * 86400
    files = []
    if d.exists():
        for f in sorted(d.glob(LOG_NAME + "*")):
            if f.stat().st_mtime >= cutoff:
                files.append((f.name, mask_text(f.read_text(encoding="utf-8", errors="replace"), mask_hosts)))
    return files


def build_bundle(cfg, Session, *, days: int = 7, mask_hosts: bool = True, by: str = "admin",
                 receiver_running: bool | None = None) -> tuple[str, bytes]:
    from .db import now_local
    stamp = now_local()
    tests = self_test(cfg, Session, receiver_running=receiver_running)
    contents = bundle_contents(cfg, Session, days)
    raw = yaml.safe_load(Path(cfg.path).read_text()) or {}
    manifest = {
        "app": "Imaging QC", "version": __version__, "generated": stamp.isoformat(timespec="seconds"),
        "generated_by_role": by, "days_covered": days, "hosts_masked": mask_hosts,
        "python": sys.version.split()[0], "platform": platform.platform(), "packages": _packages(),
        "db": "sqlite" if cfg.db_url.startswith("sqlite") else cfg.db_url.split(":", 1)[0],
        "contains_images": False, "contains_patient_data": False,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", README.format(version=__version__, when=manifest["generated"], days=days,
                                               masked="yes" if mask_hosts else "no"))
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
        z.writestr("self_test.json", json.dumps(tests, indent=2))
        z.writestr("self_test.txt", "\n".join(f"[{t['status'].upper():4}] {t['name']}: {mask_text(t['detail'], mask_hosts)}"
                                              + (f"\n       Fix: {t['fix']}" if t["fix"] else "") for t in tests))
        z.writestr("config_redacted.yaml", yaml.safe_dump(redact_config(raw, mask_hosts), sort_keys=False))
        for name, obj in contents.items():
            text = json.dumps(obj, indent=2, default=str)
            z.writestr(f"{name}.json", mask_text(text, mask_hosts))
        for name, text in _log_lines(cfg, days, mask_hosts):
            z.writestr(f"logs/{name}", text)
    return f"qc-diagnostics-{stamp:%Y%m%d-%H%M}.zip", buf.getvalue()


README = """Imaging QC diagnostic bundle
Version {version}, made {when}, covering the last {days} day(s). Host names, IPs and e-mails masked: {masked}.

What is in it
  manifest.json          app and package versions, platform, database type
  self_test.txt / .json  results of the built-in self-test with suggested fixes
  config_redacted.yaml   configuration with passwords, keys and secrets removed
  errors.json            sessions with errors, warnings or failures (machine, test, note; no images)
  unmatched.json         series waiting in Unassigned (equipment tags only)
  status_counts.json     result counts by status
  system_events.json     system audit entries (receiver, guard, notices)
  tables.json            row counts per database table
  logs/                  the application log, with patient attributes removed

What is NOT in it
  No DICOM images, no patient names, IDs or dates of birth, no passwords, no user password hashes,
  no signatures. Review the files before sending; they are plain text.

To diagnose: send the .zip to your physicist or support contact by your approved internal route.
"""


# ------------------------------------------------------------- network plan
def network_plan(cfg) -> list[dict]:
    """The only connections this configuration needs. Everything else can be blocked at the firewall."""
    rows = []
    web = cfg.web or {}
    tls = (web.get("tls") or {}).get("enabled")
    rows.append({"dir": "in", "what": "Staff browsers", "from": "Hospital workstations (or the reverse proxy)",
                 "to": "this server", "port": f"TCP {web.get('port', 8000)}", "proto": "HTTPS" if tls else "HTTP (put HTTPS in front)"})
    rc = cfg.receiver or {}
    if rc.get("enabled", True):
        aets = ", ".join(rc.get("allowed_calling_aets") or [])
        src = f"PACS router (AE {aets})" if aets else "PACS router only; any AE title accepted until receiver.allowed_calling_aets is set"
        rows.append({"dir": "in", "what": "Images from PACS", "from": src, "to": "this server",
                     "port": f"TCP {rc.get('port', 11112)}", "proto": "DICOM" + (" over TLS" if (rc.get("tls") or {}).get("enabled") else "")})
    em = (cfg.alerts or {}).get("email") or {}
    if em.get("enabled"):
        rows.append({"dir": "out", "what": "E-mail notices", "from": "this server", "to": f"internal relay {em.get('smtp_host')}",
                     "port": f"TCP {em.get('smtp_port', 587)}", "proto": "SMTP" + (" + STARTTLS" if em.get("use_tls") else "")})
    wh = (cfg.alerts or {}).get("webhook") or {}
    if wh.get("enabled") and wh.get("url"):
        rows.append({"dir": "out", "what": "Chat notices", "from": "this server", "to": f"internal relay {wh.get('url')}",
                     "port": "TCP 443", "proto": "HTTPS"})
    ld = (web.get("ldap") or {})
    if ld.get("enabled"):
        rows.append({"dir": "out", "what": "Sign-in (LDAP/AD)", "from": "this server", "to": f"domain controller {ld.get('url')}",
                     "port": "TCP 636" if str(ld.get("url", "")).startswith("ldaps") else "TCP 389", "proto": "LDAPS"})
    sup = cfg.support or {}
    if (sup.get("pacs_echo") or {}).get("host"):
        pe = sup["pacs_echo"]
        rows.append({"dir": "out", "what": "Self-test PACS echo", "from": "this server", "to": f"PACS {pe['host']}",
                     "port": f"TCP {pe.get('port', 104)}", "proto": "DICOM C-ECHO"})
    if sup.get("ntp_server"):
        rows.append({"dir": "out", "what": "Clock check", "from": "this server", "to": f"NTP {sup['ntp_server']}",
                     "port": "UDP 123", "proto": "NTP"})
    rows.append({"dir": "out", "what": "Everything else, including the internet", "from": "this server", "to": "any",
                 "port": "all", "proto": "BLOCK"})
    return rows
