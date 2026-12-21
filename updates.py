"""Signed offline updates.

The app never downloads anything. An update is a single signed file (.qcu) that hospital IT copies to the
server by its approved route, then verifies and installs from the command line:

    python -m qcapp update verify  imaging-qc-1.8.1.qcu
    python -m qcapp update apply   imaging-qc-1.8.1.qcu     (with the service stopped)
    python -m qcapp update rollback                          (restores the code backed up by apply)

Package layout (a zip):
    manifest.json   version, minimum version it upgrades from, release notes, SHA-256 of every file
    manifest.sig    ECDSA P-256 / SHA-256 signature of manifest.json (FIPS 186-5 approved)
    payload/...     the files: qcapp/, requirements.txt, config/builtin_tests.yaml, docs, optional wheels/

Only packages signed by a public key in `updates.trusted_keys_dir` are accepted. A package with any file
missing, added, changed, or with an unsafe path is refused. The site's qc_config.yaml and data/ are never
touched. Building and signing happens on the publisher's machine with the private key, which never goes
to a hospital server.
"""
from __future__ import annotations

import base64
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from . import __version__

FORMAT = 1
PRODUCT = "imaging-qc"
PROTECTED = ("config/qc_config.yaml", "data/", "plugins/")   # never written by an update
SOURCE_ITEMS = ("qcapp", "requirements.txt", "config/builtin_tests.yaml", "config/qc_config.example.yaml",
                "README.md", "docs", "scripts", "Dockerfile", "docker-compose.yml")


class UpdateError(Exception):
    pass


def install_root() -> Path:
    return Path(__file__).resolve().parent.parent


def vtuple(v: str) -> tuple:
    return tuple(int(x) for x in str(v).split("+")[0].split(".") if x.isdigit())


def _crypto():
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError as exc:  # pragma: no cover
        raise UpdateError("The 'cryptography' package is required for signed updates") from exc
    return InvalidSignature, hashes, serialization, ec


def fingerprint(pem: bytes) -> str:
    _, _, serialization, _ = _crypto()
    key = serialization.load_pem_public_key(pem)
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    h = hashlib.sha256(der).hexdigest()
    return ":".join(h[i:i + 4] for i in range(0, 32, 4))


def trusted_keys(cfg) -> list[tuple[str, bytes]]:
    d = Path((cfg.updates or {}).get("trusted_keys_dir") or "config/update_keys")
    if not d.is_absolute():
        d = Path(cfg.path).resolve().parent.parent / d
    return [(f.name, f.read_bytes()) for f in sorted(d.glob("*.pem"))] if d.exists() else []


# -------------------------------------------------------------- publisher side
def keygen(out_dir: Path, passphrase: bytes | None = None) -> tuple[Path, Path]:
    _, _, serialization, ec = _crypto()
    out_dir.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    enc = (serialization.BestAvailableEncryption(passphrase) if passphrase else serialization.NoEncryption())
    priv, pub = out_dir / "update_signing_private.pem", out_dir / "update_signing_public.pem"
    priv.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, enc))
    priv.chmod(0o600)
    pub.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
                                                  serialization.PublicFormat.SubjectPublicKeyInfo))
    return priv, pub


def build(source: Path, key_pem: bytes, out: Path, *, version: str, notes: str = "", min_version: str = "1.0.0",
          wheels: Path | None = None, passphrase: bytes | None = None, image: Path | None = None) -> Path:
    _, hashes, serialization, ec = _crypto()
    key = serialization.load_pem_private_key(key_pem, password=passphrase)
    files: dict[str, Path] = {}
    for item in SOURCE_ITEMS:
        p = source / item
        if p.is_file():
            files[item] = p
        elif p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and "__pycache__" not in f.parts and f.suffix not in (".pyc",):
                    files[f.relative_to(source).as_posix()] = f
    if wheels:
        for f in sorted(Path(wheels).glob("*.whl")):
            files[f"wheels/{f.name}"] = f
    if image:   # Docker installs: the container image (docker save | gzip) travels in the same signed package
        files[f"image/{Path(image).name}"] = Path(image)
    manifest = {
        "format": FORMAT, "product": PRODUCT, "kind": "source", "version": version, "min_version": min_version,
        "created": datetime.now().isoformat(timespec="seconds"), "notes": notes,
        "files": {rel: hashlib.sha256(f.read_bytes()).hexdigest() for rel, f in files.items()},
    }
    body = json.dumps(manifest, indent=2, sort_keys=True).encode()
    sig = key.sign(body, ec.ECDSA(hashes.SHA256()))
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", body)
        z.writestr("manifest.sig", base64.b64encode(sig))
        for rel, f in files.items():
            z.write(f, f"payload/{rel}")
    return out


# ------------------------------------------------------------------ site side
@dataclass
class Verified:
    manifest: dict
    signer: str
    fingerprint: str


def _safe_rel(rel: str) -> bool:
    p = PurePosixPath(rel)
    return bool(rel) and not p.is_absolute() and ".." not in p.parts and "\\" not in rel and ":" not in rel


def verify(cfg, package: Path, *, allow_downgrade: bool = False) -> Verified:
    InvalidSignature, hashes, serialization, ec = _crypto()
    keys = trusted_keys(cfg)
    if not keys:
        raise UpdateError("No trusted update keys installed (updates.trusted_keys_dir). Nothing can be verified.")
    try:
        z = zipfile.ZipFile(package)
    except (zipfile.BadZipFile, OSError) as exc:
        raise UpdateError(f"Not an update package: {exc}") from exc
    with z:
        names = set(z.namelist())
        if not {"manifest.json", "manifest.sig"} <= names:
            raise UpdateError("Package has no manifest or signature")
        body, sig = z.read("manifest.json"), base64.b64decode(z.read("manifest.sig"))
        signer = None
        for name, pem in keys:
            try:
                serialization.load_pem_public_key(pem).verify(sig, body, ec.ECDSA(hashes.SHA256()))
                signer = (name, fingerprint(pem))
                break
            except InvalidSignature:
                continue
        if signer is None:
            raise UpdateError("Signature does not match any trusted key: the package was altered or is not from your publisher")
        m = json.loads(body)
        if m.get("format") != FORMAT or m.get("product") != PRODUCT:
            raise UpdateError("Package is not an Imaging QC update")
        payload = {n[len("payload/"):] for n in names if n.startswith("payload/") and not n.endswith("/")}
        listed = set(m["files"])
        if payload != listed:
            raise UpdateError(f"Package contents differ from the signed list ({len(payload ^ listed)} file(s))")
        for rel, digest in m["files"].items():
            if not _safe_rel(rel) or any(rel == p or rel.startswith(p) for p in PROTECTED):
                raise UpdateError(f"Unsafe or protected path in package: {rel}")
            if hashlib.sha256(z.read(f"payload/{rel}")).hexdigest() != digest:
                raise UpdateError(f"File changed after signing: {rel}")
    if vtuple(__version__) < vtuple(m.get("min_version", "0")):
        raise UpdateError(f"This package needs version {m['min_version']} or later first (installed: {__version__})")
    if not allow_downgrade and vtuple(m["version"]) <= vtuple(__version__):
        raise UpdateError(f"Package version {m['version']} is not newer than installed {__version__}")
    return Verified(m, signer[0], signer[1])


def _history_file(cfg) -> Path:
    return cfg.data_dir / "updates.jsonl"


def history(cfg) -> list[dict]:
    f = _history_file(cfg)
    if not f.exists():
        return []
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()][::-1]


def _record(cfg, entry: dict) -> None:
    f = _history_file(cfg)
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a") as fh:
        fh.write(json.dumps(entry) + "\n")


def _backup_db(cfg, dest: Path) -> None:
    if cfg.db_url.startswith("sqlite:///"):
        src = Path(cfg.db_url[len("sqlite:///"):])
        if src.exists():
            with sqlite3.connect(src) as a, sqlite3.connect(dest / "qc.sqlite3") as b:
                a.backup(b)


def apply(cfg, package: Path, *, root: Path | None = None, run_pip: bool = True, allow_downgrade: bool = False) -> dict:
    v = verify(cfg, package, allow_downgrade=allow_downgrade)
    root = root or install_root()
    if not any(r.startswith("qcapp/") for r in v.manifest["files"]):
        raise UpdateError("This package holds a container image only: use 'update extract-image' and docker load")
    probe = root / ".update_write_test"
    try:
        probe.write_text("x")
        probe.unlink()
    except OSError:
        raise UpdateError(f"{root} is read-only (Docker install?). Use 'update extract-image', then docker load "
                          "and docker compose up -d")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = cfg.data_dir / "backups" / f"pre-update-{__version__}-to-{v.manifest['version']}-{stamp}"
    backup.mkdir(parents=True)
    _backup_db(cfg, backup)
    code_backup = backup / "code"
    for item in SOURCE_ITEMS:
        p = root / item
        if p.exists():
            dst = code_backup / item
            dst.parent.mkdir(parents=True, exist_ok=True)
            (shutil.copytree if p.is_dir() else shutil.copy2)(p, dst)
    # replace the code package wholesale so removed modules do not linger
    if (root / "qcapp").exists() and any(r.startswith("qcapp/") for r in v.manifest["files"]):
        shutil.rmtree(root / "qcapp")
    wheels = []
    with zipfile.ZipFile(package) as z:
        for rel in v.manifest["files"]:
            if rel.startswith(("wheels/", "image/")):
                wheels.append(rel)
                target = backup / rel
            else:
                target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(f"payload/{rel}"))
    pip = None
    if wheels and run_pip:
        cmd = [sys.executable, "-m", "pip", "install", "--no-index", "--find-links", str(backup / "wheels"),
               "-r", str(root / "requirements.txt")]
        pip = subprocess.run(cmd, capture_output=True, text=True).returncode
    entry = {"at": datetime.now().isoformat(timespec="seconds"), "action": "apply", "from": __version__,
             "to": v.manifest["version"], "signer": v.signer, "fingerprint": v.fingerprint,
             "package_sha256": hashlib.sha256(package.read_bytes()).hexdigest(), "backup": str(backup),
             "pip_returncode": pip}
    _record(cfg, entry)
    return entry


def extract_image(cfg, package: Path, out_dir: Path, *, allow_downgrade: bool = False) -> list[Path]:
    """Verify the package, then write its container image file(s) for `docker load`."""
    v = verify(cfg, package, allow_downgrade=allow_downgrade)
    imgs = [r for r in v.manifest["files"] if r.startswith("image/")]
    if not imgs:
        raise UpdateError("This package has no container image")
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    with zipfile.ZipFile(package) as z:
        for rel in imgs:
            t = out_dir / PurePosixPath(rel).name
            t.write_bytes(z.read(f"payload/{rel}"))
            written.append(t)
    _record(cfg, {"at": datetime.now().isoformat(timespec="seconds"), "action": "extract-image",
                  "to": v.manifest["version"], "signer": v.signer, "fingerprint": v.fingerprint,
                  "package_sha256": hashlib.sha256(package.read_bytes()).hexdigest()})
    return written


def rollback(cfg, *, root: Path | None = None, restore_database: bool = False) -> dict:
    """Put back the code from the last update backup. The database is left as it is (results recorded since
    the update are kept) unless restore_database is set, which discards them."""
    root = root or install_root()
    backups = sorted((cfg.data_dir / "backups").glob("pre-update-*")) if (cfg.data_dir / "backups").exists() else []
    if not backups:
        raise UpdateError("No update backup to roll back to")
    b = backups[-1]
    code = b / "code"
    if (code / "qcapp").exists():
        shutil.rmtree(root / "qcapp", ignore_errors=True)
    for item in SOURCE_ITEMS:
        src = code / item
        if src.exists():
            dst = root / item
            if dst.is_dir():
                shutil.rmtree(dst)
            (shutil.copytree if src.is_dir() else shutil.copy2)(src, dst)
    db_restored = False
    if restore_database and (b / "qc.sqlite3").exists() and cfg.db_url.startswith("sqlite:///"):
        with sqlite3.connect(b / "qc.sqlite3") as a, sqlite3.connect(cfg.db_url[len("sqlite:///"):]) as t:
            a.backup(t)
        db_restored = True
    b.rename(b.with_name(b.name.replace("pre-update-", "rolled-back-")))
    entry = {"at": datetime.now().isoformat(timespec="seconds"), "action": "rollback", "backup": str(b),
             "database_restored": db_restored}
    _record(cfg, entry)
    return entry
