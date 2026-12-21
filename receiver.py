"""DICOM C-STORE receiver. PACS auto-routes QC series here.

Instances are written to data/incoming/<SeriesInstanceUID>/. A background thread
watches for series that have received no new images for `series_settle_seconds`
and hands them to the pipeline.
"""
from __future__ import annotations

import ipaddress
import logging
import shutil
import ssl
import threading
import time
from pathlib import Path

from pynetdicom import AE, ALL_TRANSFER_SYNTAXES, AllStoragePresentationContexts, evt
from pynetdicom.sop_class import Verification

from .config import AppConfig
from .pipeline import Pipeline

log = logging.getLogger("qcapp.receiver")


class SeriesAssembler:
    def __init__(self, cfg: AppConfig, pipeline: Pipeline):
        self.cfg = cfg
        self.pipeline = pipeline
        self.settle = float(cfg.receiver.get("series_settle_seconds", 20))
        self.last_seen: dict[str, float] = {}
        self.lock = threading.Lock()
        self._stop = threading.Event()
        # Pick up anything left behind by a previous run.
        for d in cfg.incoming_dir.glob("*"):
            if d.is_dir():
                self.last_seen[d.name] = 0.0

    def touch(self, series_uid: str) -> None:
        with self.lock:
            self.last_seen[series_uid] = time.monotonic()

    def due(self) -> list[str]:
        now = time.monotonic()
        with self.lock:
            ready = [s for s, t in self.last_seen.items() if now - t >= self.settle]
            for s in ready:
                del self.last_seen[s]
        return ready

    def flush(self, series_uid: str) -> None:
        folder = self.cfg.incoming_dir / series_uid
        if not folder.exists():
            return
        try:
            self.pipeline.process_folder(folder, source="dicom", move=True)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def run(self) -> None:
        while not self._stop.is_set():
            for s in self.due():
                self.flush(s)
            self._stop.wait(1.0)

    def stop(self) -> None:
        self._stop.set()


def _safe(uid: str) -> str:
    return "".join(ch for ch in uid if ch.isalnum() or ch in ".-_")[:128] or "unknown"


def make_ae(cfg: AppConfig, assembler: SeriesAssembler) -> tuple[AE, list]:
    ae = AE(ae_title=cfg.receiver.get("ae_title", "QCTRACK"))
    for cx in AllStoragePresentationContexts:
        ae.add_supported_context(cx.abstract_syntax, ALL_TRANSFER_SYNTAXES)
    ae.add_supported_context(Verification)
    ae.maximum_pdu_size = 0
    ae.require_called_aet = True  # reject senders that do not address our AE title
    allowed = [a.strip() for a in cfg.receiver.get("allowed_calling_aets") or []]
    if allowed:
        ae.require_calling_aet = allowed
    nets = [ipaddress.ip_network(n, strict=False) for n in cfg.receiver.get("allowed_ips") or []]

    def ip_ok(event) -> bool:
        if not nets:
            return True
        try:
            addr = ipaddress.ip_address(event.assoc.requestor.address)
        except ValueError:
            return False
        return any(addr in n for n in nets)

    def on_open(event):
        if not ip_ok(event):
            log.warning("Refused DICOM connection from %s (not in allowed_ips)", event.assoc.requestor.address)
            event.assoc.abort()

    def on_store(event):
        if not ip_ok(event):
            return 0xC001
        ds = event.dataset
        ds.file_meta = event.file_meta
        series = _safe(str(getattr(ds, "SeriesInstanceUID", "unknown")))
        sop = _safe(str(getattr(ds, "SOPInstanceUID", time.time_ns())))
        folder = cfg.incoming_dir / series
        folder.mkdir(parents=True, exist_ok=True)
        ds.save_as(folder / f"{sop}.dcm", enforce_file_format=True)
        assembler.touch(series)
        return 0x0000

    def on_echo(event):
        return 0x0000 if ip_ok(event) else 0xC001

    handlers = [(evt.EVT_CONN_OPEN, on_open), (evt.EVT_C_STORE, on_store), (evt.EVT_C_ECHO, on_echo)]
    return ae, handlers


class Receiver:
    def __init__(self, cfg: AppConfig, pipeline: Pipeline):
        self.cfg = cfg
        self.assembler = SeriesAssembler(cfg, pipeline)
        self.ae, self.handlers = make_ae(cfg, self.assembler)
        self.server = None
        self.thread = None

    def start(self) -> None:
        port = int(self.cfg.receiver.get("port", 11112))
        host = self.cfg.receiver.get("bind", "0.0.0.0")
        ctx = None
        tls = self.cfg.receiver.get("tls") or {}
        if tls.get("enabled"):
            ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(tls["cert"], tls["key"])
            if tls.get("ca"):  # require PACS to present a certificate signed by this CA
                ctx.load_verify_locations(tls["ca"])
                ctx.verify_mode = ssl.CERT_REQUIRED
        self.server = self.ae.start_server((host, port), block=False, evt_handlers=self.handlers, ssl_context=ctx)
        self.thread = threading.Thread(target=self.assembler.run, name="series-assembler", daemon=True)
        self.thread.start()
        log.info("DICOM receiver listening: AE=%s port=%s", self.ae.ae_title, port)

    def stop(self) -> None:
        self.assembler.stop()
        if self.server:
            self.server.shutdown()
