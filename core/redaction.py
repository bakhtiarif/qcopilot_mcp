# SPDX-License-Identifier: GPL-2.0-or-later
"""
Secret Redaction for tool payloads returned to MCP clients (Q-Copilot MCP).
"""

from __future__ import annotations

import re
from typing import Any

_SECRET_PATTERNS = (
    re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"(?i)\b(password|passwd|pwd|token|apikey|api_key|secret|bearer)\s*([=:])\s*([^\s&;'\",]+)"),
)


def scrub_secrets(text: str) -> str:
    """Redacts API keys, Bearer tokens, and URI passwords from logs and tool payloads."""
    out = str(text or "")
    if not out:
        return ""
    for idx, rx in enumerate(_SECRET_PATTERNS):
        if idx == len(_SECRET_PATTERNS) - 1:
            out = rx.sub(r"\1\2***", out)
        else:
            out = rx.sub("[REDACTED_KEY]", out)
    return out


def scrub_payload(value: Any) -> Any:
    """Recursively scrubs secrets from nested dicts/lists/strings."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, dict):
        return {
            k: ("***" if str(k).lower() in ("api_key", "password", "token", "secret") else scrub_payload(v))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub_payload(v) for v in value]
    return value
