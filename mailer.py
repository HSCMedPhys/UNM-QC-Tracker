"""Outgoing e-mail through the hospital's internal SMTP relay only (alerts.email in the config)."""
from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

log = logging.getLogger("qcapp.mail")
SENT: list[EmailMessage] = []   # last messages (used by tests and the notices preview)


def enabled(cfg) -> bool:
    return bool(((cfg.alerts or {}).get("email") or {}).get("enabled"))


def send(cfg, to: list[str] | str, subject: str, body: str, attachments: list[tuple[str, bytes, str]] | None = None,
         html: str | None = None) -> bool:
    email = (cfg.alerts or {}).get("email") or {}
    to = [to] if isinstance(to, str) else [t for t in (to or []) if t]
    if not to:
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, email.get("from_addr", "qc-tracker@localhost"), ", ".join(to)
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    for name, data, mime in attachments or []:
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    SENT.append(msg)
    del SENT[:-50]
    if not email.get("enabled"):
        log.info("E-mail disabled; would send '%s' to %s", subject, to)
        return False
    try:
        with smtplib.SMTP(email["smtp_host"], int(email.get("smtp_port", 587)), timeout=20) as s:
            if email.get("use_tls", True):
                s.starttls()
            if email.get("username"):
                s.login(email["username"], email.get("password", ""))
            s.send_message(msg)
        return True
    except Exception:
        log.exception("E-mail to %s failed", to)
        return False
