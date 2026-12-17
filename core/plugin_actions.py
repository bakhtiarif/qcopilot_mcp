# SPDX-License-Identifier: GPL-2.0-or-later
"""Attribute QGIS menu actions to plugins. Fails closed on any ambiguity."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

_TOP_MENU_GETTERS = (
    "pluginMenu", "vectorMenu", "rasterMenu", "databaseMenu", "webMenu", "meshMenu",
)
_MAX_DEPTH = 8


@dataclass
class MenuEntry:
    path: Tuple[str, ...]
    text: str
    tooltip: str
    enabled: bool
    action: Any


@dataclass
class PluginAction:
    id: str
    plugin: str
    menu_path: str
    tooltip: str
    enabled: bool
    action: Any


def clean_title(text: str) -> str:
    """Drop mnemonics (``&``; ``&&`` stays ``&``), whitespace and a trailing ellipsis."""
    out = []
    i = 0
    text = text or ""
    while i < len(text):
        ch = text[i]
        if ch == "&":
            if text[i + 1:i + 2] == "&":
                out.append("&")
                i += 1
        else:
            out.append(ch)
        i += 1
    res = "".join(out).strip()
    for suffix in ("…", "..."):
        if res.endswith(suffix):
            res = res[: -len(suffix)].rstrip()
            break
    return res


def match_plugin_actions(
    entries: List[MenuEntry],
    plugin_names: Dict[str, str],
    allowed: Optional[Iterable[str]] = None,
) -> List[PluginAction]:
    """Actions of the `allowed` plugins (default: all of `plugin_names`).

    `plugin_names` must hold EVERY loaded plugin (id -> display name), allowed or not: a menu
    title shared by two plugins is dropped before the allowed filter, so an Off plugin with the
    same name never has its entries attributed to an allowed one.
    """
    by_name: Dict[str, List[str]] = {}
    for pid, name in plugin_names.items():
        key = clean_title(str(name)).casefold()
        if key:
            by_name.setdefault(key, []).append(pid)
    unique = {k: v[0] for k, v in by_name.items() if len(v) == 1}
    if allowed is not None:
        allowed_ids = set(allowed)
        unique = {k: pid for k, pid in unique.items() if pid in allowed_ids}

    result: List[PluginAction] = []
    for e in entries:
        if len(e.path) < 2:
            continue
        pid = unique.get(clean_title(e.path[1]).casefold())
        if pid is None:
            continue
        text = clean_title(e.text)
        if not text:
            continue
        parts = [clean_title(p) for p in e.path] + [text]
        result.append(PluginAction(
            id=f"{pid}:{'/'.join(parts)}",
            plugin=pid,
            menu_path=" > ".join(parts),
            tooltip=e.tooltip,
            enabled=e.enabled,
            action=e.action,
        ))
    counts: Dict[str, int] = {}
    for a in result:
        counts[a.id] = counts.get(a.id, 0) + 1
    result = [a for a in result if counts[a.id] == 1]  # ambiguous ids: fail closed
    result.sort(key=lambda a: a.id)
    return result


def _walk(menu: Any, path: Tuple[str, ...], out: List[MenuEntry], depth: int) -> None:
    if depth > _MAX_DEPTH:
        return
    for action in menu.actions():
        if action.isSeparator():
            continue
        sub = action.menu()
        if sub is not None:
            _walk(sub, path + (sub.title(),), out, depth + 1)
            continue
        out.append(MenuEntry(path, action.text(), action.toolTip(), bool(action.isEnabled()), action))


def collect_menu_entries(iface: Any) -> List[MenuEntry]:
    """Walk the top-level QGIS menus. Only calls methods on the given objects."""
    out: List[MenuEntry] = []
    for name in _TOP_MENU_GETTERS:
        getter = getattr(iface, name, None)
        if getter is None:
            continue
        try:
            menu = getter()
            if menu is None:
                continue
            _walk(menu, (menu.title(),), out, 0)
        except Exception as exc:  # noqa: BLE001 - one broken menu must not hide the others
            logging.getLogger("q_copilot_mcp").debug("Menu %s skipped: %s", name, exc)
    return out


def find_action(entries_for_plugins: List[PluginAction], action_id: str) -> Optional[PluginAction]:
    for a in entries_for_plugins:
        if a.id == action_id:
            return a
    return None
