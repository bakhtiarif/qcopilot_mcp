# SPDX-License-Identifier: GPL-2.0-or-later
"""
Thread-Safe Isolated QgsSettings Persistence Store for Q-Copilot MCP (`QCopilotMCP/Agent`).

Thread-Safety Guarantee:
- Pre-warms an in-memory Python dictionary (`self._cache`) on the Main Qt Thread during initialization.
- Background Python threads read/write strictly through `self._cache` protected by `threading.RLock()`
  and NEVER invoke C++ `QgsSettings` (`QSettings` / `QConfFileSettingsPrivate::sync()`) off the Main Qt Thread.
"""

from __future__ import annotations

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
    MIGRATED_KEYS = (
        "connected_folders_json",
        "connected_browser_sources_json",
        "spatial_reflexion_memory_json",
        "permission_mode",
        "effort_level",
    )
    OBSOLETE_KEYS = ("provider_profiles_json", "active_profile_id", "custom_instructions", "_migrated_v1")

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
        flag_key = f"{self.GROUP}/_migrated_v2"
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
        return str(self.get("mcp_enabled", "false") or "false").strip().lower() in ("1", "true", "yes", "on")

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
    def mcp_token(self) -> str:
        tok = str(self.get("mcp_token", "") or "").strip()
        if not tok:
            tok = self.regenerate_mcp_token()
        return tok

    def regenerate_mcp_token(self) -> str:
        import secrets

        tok = secrets.token_urlsafe(32)
        self.set("mcp_token", tok)
        return tok
