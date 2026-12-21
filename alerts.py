"""Failure notifications by e-mail and/or webhook."""
from __future__ import annotations

import json
import logging
import smtplib
import urllib.request
from email.message import EmailMessage

from .config import AppConfig
from .db import QCSession

log = logging.getLogger("qcapp.alerts")


def build_message(cfg: AppConfig, sess: QCSession) -> tuple[str, str]:
    scanner = cfg.scanners.get(sess.scanner_id)
    protocol = cfg.protocols.get(sess.protocol_id)
    sname = scanner.name if scanner else sess.scanner_id
    pname = protocol.name if protocol else sess.protocol_id
    subject = f"[QC {sess.status.upper()}] {sname} - {pname}"
    lines = [f"{sname} - {pname}", f"Acquired: {sess.when:%Y-%m-%d %H:%M}", f"Result: {sess.status.upper()}", ""]
    if sess.error:
        lines += [f"Note: {sess.error}", ""]
    for m in sess.measurements:
        if m.status in ("warn", "fail"):
            label = protocol.metrics[m.metric_key].label if protocol and m.metric_key in protocol.metrics else m.metric_key
            val = "n/a" if m.value is None else f"{m.value:.3g}"
            lines.append(f"  {m.status.upper():4}  {label}: {val}  ({m.tolerance_text})")
    base = (cfg.alerts.get("base_url") or "").rstrip("/")
    if base:
        lines += ["", f"{base}/sessions/{sess.id}"]
    return subject, "\n".join(lines)


def notify_if_needed(cfg: AppConfig, Session, session_id: int) -> bool:
    a = cfg.alerts or {}
    with Session() as db:
        sess = db.get(QCSession, session_id)
        if sess is None or sess.alert_sent:
            return False
        trigger = {"fail", "error"} | ({"warn"} if a.get("on_warning") else set())
        if sess.status not in trigger:
            return False
        subject, body = build_message(cfg, sess)
        sent = False
        email = a.get("email") or {}
        if email.get("enabled"):
            try:
                msg = EmailMessage()
                msg["Subject"], msg["From"] = subject, email["from_addr"]
                msg["To"] = ", ".join(email["to_addrs"])
                msg.set_content(body)
                with smtplib.SMTP(email["smtp_host"], int(email.get("smtp_port", 587)), timeout=20) as s:
                    if email.get("use_tls", True):
                        s.starttls()
                    if email.get("username"):
                        s.login(email["username"], email.get("password", ""))
                    s.send_message(msg)
                sent = True
            except Exception:
                log.exception("E-mail alert failed")
        hook = a.get("webhook") or {}
        if hook.get("enabled") and hook.get("url"):
            try:
                data = json.dumps({"text": f"*{subject}*\n{body}", "session_id": sess.id,
                                   "status": sess.status}).encode()
                req = urllib.request.Request(hook["url"], data=data, headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=15).read()
                sent = True
            except Exception:
                log.exception("Webhook alert failed")
        if sent:
            sess.alert_sent = True
            db.commit()
        return sent
