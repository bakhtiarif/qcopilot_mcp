# SPDX-License-Identifier: GPL-2.0-or-later
"""
Per-plugin agent access levels (off / ui / tools) and third-party plugin eligibility.

`off`   : agents cannot see or touch the plugin.
`ui`    : agents may ask Q-Copilot to open the plugin's interface.
`tools` : `ui` plus calling the tools the plugin registers.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from typing import Any

LEVELS = ("off", "ui", "tools")
ALWAYS_EXCLUDED = frozenset({"q_copilot_mcp", "q_copilot", "plugin_reloader"})
STORAGE_KEY = "plugin_access_json"


def own_plugin_key() -> str:
    return __name__.split(".")[0]


class PluginAccessStore:
    def __init__(self, settings: Any) -> None:
        self._settings = settings

    def all_levels(self) -> dict[str, str]:
        raw = str(self._settings.get(STORAGE_KEY, "") or "").strip()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in data.items() if v in LEVELS}

    def level(self, plugin_id: str) -> str:
        return self.all_levels().get(plugin_id, "off")

    def set_level(self, plugin_id: str, level: str) -> None:
        if level not in LEVELS:
            raise ValueError(f"Unknown access level: {level!r}")
        data = self.all_levels()
        data[plugin_id] = level
        self._settings.set(STORAGE_KEY, json.dumps(data, ensure_ascii=False))

    def allows_ui(self, plugin_id: str) -> bool:
        return self.level(plugin_id) in ("ui", "tools")

    def allows_tools(self, plugin_id: str) -> bool:
        return self.level(plugin_id) == "tools"


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _is_under(path: str, parent: str) -> bool:
    if not path or not parent:
        return False
    try:
        return os.path.commonpath([_norm(path), _norm(parent)]) == _norm(parent)
    except ValueError:
        return False


def is_eligible(plugin_id: str, plugin_dir: str, core_plugins_dir: str, self_id: str) -> bool:
    if plugin_id in ALWAYS_EXCLUDED or plugin_id == self_id:
        return False
    if not plugin_dir:  # location unknown: cannot prove it is not a core plugin, fail closed
        return False
    return not _is_under(plugin_dir, core_plugins_dir)


@dataclass
class PluginInfo:
    id: str
    name: str
    version: str
    path: str


def loaded_plugin_names() -> dict[str, str]:
    """Id -> display name of EVERY loaded plugin, eligible or not (QGIS only)."""
    import qgis.utils as qutils

    out: dict[str, str] = {}
    for pid in list(qutils.plugins):
        try:
            name = str(qutils.pluginMetadata(pid, "name") or pid)
        except Exception:
            name = pid
        out[str(pid)] = name
    return out


def eligible_plugins() -> list[PluginInfo]:
    """Loaded third-party plugins an agent may be granted access to (QGIS only)."""
    import qgis.utils as qutils
    from qgis.core import QgsApplication

    core_dir = os.path.join(QgsApplication.pkgDataPath(), "python", "plugins")
    self_id = own_plugin_key()
    out: list[PluginInfo] = []
    for pid, inst in list(qutils.plugins.items()):
        mod = sys.modules.get(type(inst).__module__)
        path = os.path.dirname(getattr(mod, "__file__", "") or "")
        if not is_eligible(pid, path, core_dir, self_id):
            continue
        try:
            name = str(qutils.pluginMetadata(pid, "name") or pid)
            version = str(qutils.pluginMetadata(pid, "version") or "")
        except Exception:
            name, version = pid, ""
        out.append(PluginInfo(id=pid, name=name, version=version, path=path))
    out.sort(key=lambda p: p.name.casefold())
    return out
