# SPDX-License-Identifier: GPL-2.0-or-later
"""
Secret redaction for logs, chat text and tool results (shared by the Q-Copilot plugins).
"""

from __future__ import annotations

import re
from typing import Any

_KEY_PATTERNS = (
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_-]{16,}\b"),
)
_SENSITIVE_NAME_WORDS = (r"password|passwd|pwd|passphrase|sslpassword|token|access_token|refresh_token|id_token|auth_token|"
                 r"apikey|api_key|key|secret|client_secret|secret_key|access_key")
# name=value and name: value, the value bare or in quotes (QGIS writes password='x')
_NAMED_SECRET_RE = re.compile(r"(?i)(?<![\w-])(" + _SENSITIVE_NAME_WORDS + r")(\s*[=:]\s*)('[^']*'|\"[^\"]*\"|[^\s&;'\",]+)")
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_URL_PASSWORD_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^/:@\s]+):([^@/\s]+)@")


def scrub_secrets(text: str) -> str:
    """Redacts API keys, Bearer tokens, and URI passwords from logs and tool payloads."""
    out = str(text or "")
    if not out:
        return ""
    for rx in _KEY_PATTERNS:
        out = rx.sub("[REDACTED_KEY]", out)
    out = _URL_PASSWORD_RE.sub(r"\1:***@", out)
    out = _BEARER_RE.sub(r"\1 ***", out)
    return _NAMED_SECRET_RE.sub(r"\1\2***", out)


_SECRET_KEYS = frozenset({"api_key", "apikey", "password", "passwd", "pwd", "token", "access_token", "refresh_token",
                          "secret", "client_secret", "authorization"})


def scrub_payload(value: Any) -> Any:
    """Recursively scrubs secrets from nested dicts/lists/strings."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, dict):
        return {
            k: ("***" if str(k).lower() in _SECRET_KEYS else scrub_payload(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub_payload(v) for v in value]
    return value
