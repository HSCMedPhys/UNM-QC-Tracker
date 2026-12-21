"""Password hashing and role checks."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os

ROLES = ["viewer", "tech", "physician", "physicist", "admin"]
ROLE_LABELS = {"viewer": "Viewer", "tech": "Technologist", "physician": "Physician / radiologist",
               "physicist": "Medical physicist", "admin": "Administrator"}

# What each role may do. Admin can do everything.
PERMISSIONS = {
    "view":            {"viewer", "tech", "physician", "physicist", "admin"},
    "upload":          {"tech", "physicist", "admin"},
    "manual_entry":    {"tech", "physicist", "admin"},
    "service_log":     {"tech", "physician", "physicist", "admin"},
    "review_session":  {"physician", "physicist", "admin"},
    "sign_period":     {"tech", "physician", "physicist", "admin"},
    "physics":         {"physicist", "admin"},   # baselines, re-analysis, inbox, unlock, void
    "documents":       {"tech", "physician", "physicist", "admin"},   # upload documents / attachments
    "ce_entry":        {"tech", "physician", "physicist", "admin"},   # add CE (own; physicist/admin: anyone)
    "staff_view":      {"physician", "physicist", "admin"},           # see credentials of all staff
    "staff":           {"physicist", "admin"},                        # manage staff, credentials, requirements
    "admin":           {"admin"},
}

# Which signature line a role signs on a period review.
SIGNER_ROLE = {"tech": "tech", "physician": "physician", "physicist": "physicist"}
ITERATIONS = 260_000


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iters, salt, digest = encoded.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(iters))
        return hmac.compare_digest(dk, base64.b64decode(digest))
    except Exception:
        return False


def can(role: str | None, permission: str) -> bool:
    return (role or "viewer") in PERMISSIONS[permission]


def password_problems(pw: str) -> str | None:
    if len(pw) < 10:
        return "Password must be at least 10 characters"
    if pw.isalpha() or pw.isdigit():
        return "Password must mix letters with numbers or symbols"
    return None
