# SPDX-License-Identifier: GPL-2.0-or-later
"""
Thread-Safe Isolated QgsSettings Persistence Store for Q-Copilot MCP (`QCopilotMCP/Agent`).

Thread-Safety Guarantee:
- Pre-warms an in-memory Python dictionary (`self._cache`) on the Main Qt Thread during initialization.
- Background Python threads read/write strictly through `self._cache` protected by `threading.RLock()`
  and NEVER invoke C++ `QgsSettings` (`QSettings` / `QConfFileSettingsPrivate::sync()`) off the Main Qt Thread.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import Any

from .compat import is_main_qt_thread

_MEM_FALLBACK: dict[str, Any] = {}
_SETTINGS_LOCK = threading.RLock()


class SettingsStore:
    GROUP = "QCopilotMCP/Agent"
    # Earlier namespaces whose values are copied once (missing keys only) on first launch:
    # the original Q-Copilot plugin, then its predecessor.
    LEGACY_GROUPS = ("QCopilot/Agent", "MCPQiu/Agent")
    # Copied without a question. The permission mode is never copied: Autopilot of the chat is not a choice for agents.
    MIGRATED_KEYS = (
        "spatial_reflexion_memory_json",
        "effort_level",
    )
    # Folders and connections give agents access to data: copied only after the user said yes (see legacy_settings_offer)
    OFFERED_KEYS = (
        "connected_folders_json",
        "connected_browser_sources_json",
    )
    OBSOLETE_KEYS = ("provider_profiles_json", "active_profile_id", "custom_instructions", "mcp_token", "_migrated_v1", "_migrated_v2")

    def __init__(self) -> None:
        self._qgs = None
        if is_main_qt_thread():
            try:
                from qgis.core import QgsSettings
                self._qgs = QgsSettings()
                self._migrate_legacy_once()
                self._warm_cache_from_qgs()
            except Exception:
                self._qgs = None

    def _migrate_legacy_once(self) -> None:
        if self._qgs is None or not is_main_qt_thread():
            return
        flag_key = f"{self.GROUP}/_migrated_v3"
        if str(self._qgs.value(flag_key, "") or "") == "1":
            return
        # Chat-only keys (LLM provider profiles hold API keys) never belong in the MCP plugin.
        for k in self.OBSOLETE_KEYS:
            self._qgs.remove(f"{self.GROUP}/{k}")
        for legacy in self.LEGACY_GROUPS:
            for k in self.MIGRATED_KEYS:
                src, dst = f"{legacy}/{k}", f"{self.GROUP}/{k}"
                if self._qgs.contains(src) and not self._qgs.contains(dst):
                    self._qgs.setValue(dst, self._qgs.value(src))
        self._qgs.setValue(flag_key, "1")

    def legacy_settings_offer(self) -> dict[str, str]:
        """{key: value} of the Connected Folders and data connections of an installed Q-Copilot that this plugin does
        not have yet; empty once the user answered. Main thread only."""
        if self._qgs is None or str(self.get("legacy_offer_answered", "") or "") == "1":
            return {}
        offer: dict[str, str] = {}
        for legacy in self.LEGACY_GROUPS:
            for k in self.OFFERED_KEYS:
                value = str(self._qgs.value(f"{legacy}/{k}", "") or "").strip()
                if k not in offer and value and value not in ("[]", "{}") and not str(self.get(k, "") or "").strip():
                    offer[k] = value
        return offer

    def answer_legacy_offer(self, offer: dict[str, str], *, copy: bool) -> None:
        if copy:
            for k, value in offer.items():
                if k in self.OFFERED_KEYS:
                    self.set(k, value)
        self.set("legacy_offer_answered", "1")

    def _warm_cache_from_qgs(self) -> None:
        if self._qgs is None or not is_main_qt_thread():
            return
        with _SETTINGS_LOCK:
            self._qgs.beginGroup(self.GROUP)
            try:
                keys = list(self._qgs.allKeys())
            finally:
                self._qgs.endGroup()
            for k in keys:
                full_k = f"{self.GROUP}/{k}"
                val = self._qgs.value(full_k, None)
                if val is not None:
                    _MEM_FALLBACK[full_k] = val

    def get(self, key: str, default: Any = "") -> Any:
        full_k = f"{self.GROUP}/{key}"
        with _SETTINGS_LOCK:
            if full_k in _MEM_FALLBACK:
                val = _MEM_FALLBACK[full_k]
                return default if val is None else val
            if self._qgs is not None and is_main_qt_thread():
                try:
                    val = self._qgs.value(full_k, default)
                    if val is not None:
                        _MEM_FALLBACK[full_k] = val
                        return val
                except Exception:
                    logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 84)
            return default

    def set(self, key: str, value: Any) -> None:
        full_k = f"{self.GROUP}/{key}"
        with _SETTINGS_LOCK:
            _MEM_FALLBACK[full_k] = value
            if self._qgs is not None and is_main_qt_thread():
                try:
                    self._qgs.setValue(full_k, value)
                except Exception:
                    logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 95)

    @property
    def permission_mode(self) -> str:
        val = str(self.get("permission_mode", "careful") or "careful").strip().lower()
        return val if val in ("ask", "careful", "autopilot") else "careful"

    @permission_mode.setter
    def permission_mode(self, mode: str) -> None:
        m = str(mode or "careful").strip().lower()
        self.set("permission_mode", m if m in ("ask", "careful", "autopilot") else "careful")

    @property
    def tool_set(self) -> str:
        """'all' tools in tools/list, or only the 'core' tools (CORE_MCP_TOOLS)."""
        val = str(self.get("tool_set", "all") or "all").strip().lower()
        return val if val in ("all", "core") else "all"

    @tool_set.setter
    def tool_set(self, value: str) -> None:
        v = str(value or "all").strip().lower()
        self.set("tool_set", v if v in ("all", "core") else "all")

    @property
    def effort_level(self) -> str:
        val = str(self.get("effort_level", "medium") or "medium").strip().lower()
        return val if val in ("low", "medium", "high", "max") else "medium"

    @effort_level.setter
    def effort_level(self, level: str) -> None:
        lv = str(level or "medium").strip().lower()
        self.set("effort_level", lv if lv in ("low", "medium", "high", "max") else "medium")

    # ---- Local MCP server -------------------------------------------------------
    @property
    def mcp_enabled(self) -> bool:
        return str(self.get("mcp_enabled", "true") or "true").strip().lower() in ("1", "true", "yes", "on")

    @mcp_enabled.setter
    def mcp_enabled(self, enabled: bool) -> None:
        self.set("mcp_enabled", "true" if enabled else "false")

    @property
    def mcp_port(self) -> int:
        try:
            port = int(str(self.get("mcp_port", "8765") or "8765").strip())
        except ValueError:
            return 8765
        return port if 1024 <= port <= 65535 else 8765

    @mcp_port.setter
    def mcp_port(self, port: int) -> None:
        self.set("mcp_port", str(int(port)))

    @property
    def mcp_onboarded(self) -> bool:
        return str(self.get("mcp_onboarded", "false") or "false").strip().lower() in ("1", "true", "yes", "on")

    @mcp_onboarded.setter
    def mcp_onboarded(self, done: bool) -> None:
        self.set("mcp_onboarded", "true" if done else "false")


def describe_legacy_offer(offer: dict[str, str]) -> str:
    """'2 Connected Folders and 1 data connection': what the copy would give agents access to."""
    def count(key: str) -> int:
        try:
            data = json.loads(offer.get(key) or "null")
        except ValueError:
            return 0
        if isinstance(data, dict):
            return sum(1 for v in data.values() if isinstance(v, dict) and v.get("enabled"))
        return len(data) if isinstance(data, list) else 0

    parts = []
    for key, word in (("connected_folders_json", "Connected Folder"), ("connected_browser_sources_json", "data connection")):
        n = count(key)
        if n:
            parts.append(f"{n} {word}{'' if n == 1 else 's'}")
    return " and ".join(parts)
