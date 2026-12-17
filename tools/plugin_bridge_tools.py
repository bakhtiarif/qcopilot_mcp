# SPDX-License-Identifier: GPL-2.0-or-later
"""
Four fixed MCP tools that bridge external agents to third-party QGIS plugins:

* `list_plugin_tools`      - tools that enabled plugins registered (access level "Tools")
* `call_plugin_tool`       - call one of those tools (validated and gated by the PluginHub)
* `list_plugin_actions`    - menu entries of plugins the user allowed to "Open UI" or more
* `trigger_plugin_action`  - open such a menu entry or dialog for the user (always asks approval)

Plugins the user has not enabled stay invisible: every miss returns the same error.
"""

from __future__ import annotations

from typing import Any

from ..core.plugin_access import PluginAccessStore, eligible_plugins, loaded_plugin_names
from ..core.plugin_actions import collect_menu_entries, find_action, match_plugin_actions
from ..core.plugin_hub import PluginHub
from ..core.tool_registry import ToolRegistry, ToolSpec, tool_error
from .editing_tools import _iface

_UNKNOWN_ACTION_SUGGESTION = (
    "Call list_plugin_actions; if the plugin is hidden, ask the user to enable it "
    "with the Plugins button in the Q-Copilot MCP panel."
)


def _visible_actions(access: PluginAccessStore) -> tuple[list, int]:
    """Fresh (actions of plugins that allow UI, number of eligible plugins that do not)."""
    plugins = eligible_plugins()
    allowed = {p.id for p in plugins if access.allows_ui(p.id)}
    hidden = len(plugins) - len(allowed)
    iface = _iface()
    if iface is None or not allowed:
        return [], hidden
    # Titles are matched against ALL loaded plugins first: a title shared with any other plugin
    # (Off, ineligible or core) is ambiguous and dropped before the allowed filter.
    names = loaded_plugin_names()
    names.update({p.id: p.name for p in plugins})
    return match_plugin_actions(collect_menu_entries(iface), names, allowed), hidden


def register_plugin_bridge_tools(registry: ToolRegistry, hub: PluginHub) -> None:
    access = hub._access

    def _list_tools(args: dict[str, Any]) -> dict[str, Any]:
        return hub.list_tools(str(args.get("plugin") or ""))

    def _call_tool(args: dict[str, Any]) -> dict[str, Any]:
        return hub.call(args.get("tool"), args.get("arguments"))  # None -> {}, non-dict -> BAD_ARGUMENT

    def _list_actions(args: dict[str, Any]) -> dict[str, Any]:
        actions, hidden = _visible_actions(access)
        return {
            "actions": [
                {"id": a.id, "plugin": a.plugin, "menu_path": a.menu_path, "tooltip": a.tooltip, "enabled": a.enabled}
                for a in actions
            ],
            "hidden_plugins": hidden,
        }

    def _resolve_action(args: dict[str, Any]) -> Any:
        actions, _hidden = _visible_actions(access)
        found = find_action(actions, str(args.get("id") or ""))
        return found if found is not None and found.enabled else None

    def _unknown_action() -> dict[str, Any]:
        return tool_error("Unknown plugin action.", code="UNKNOWN_ACTION", suggestion=_UNKNOWN_ACTION_SUGGESTION)

    def _precheck_action(args: dict[str, Any]) -> dict[str, Any] | None:
        return None if _resolve_action(args) is not None else _unknown_action()

    def _trigger_action(args: dict[str, Any]) -> dict[str, Any]:
        found = _resolve_action(args)  # again: the plugin may be gone since approval
        if found is None:
            return _unknown_action()
        from qgis.PyQt.QtCore import QTimer

        QTimer.singleShot(0, found.action.trigger)
        return {
            "status": "opened",
            "plugin": found.plugin,
            "menu_path": found.menu_path,
            "instruction": (
                "The plugin UI is open for the user. Q-Copilot cannot see or fill it; ask the user to "
                "continue there, then verify the result with the other tools."
            ),
        }

    registry.register(ToolSpec(
        name="list_plugin_tools",
        category="plugins",
        danger="read",
        description=("List the tools that third-party QGIS plugins the user enabled (level Tools) offer to agents, "
                     "with their parameters. Optionally filter by plugin id."),
        parameters={"type": "object", "properties": {
            "plugin": {"type": "string", "description": "Only this plugin id (optional)."},
        }},
        handler=_list_tools,
    ))
    registry.register(ToolSpec(
        name="call_plugin_tool",
        category="plugins",
        danger="write",
        description=("Call a tool of a third-party QGIS plugin by its full name '<plugin>.<tool>' "
                     "(see list_plugin_tools). Arguments are validated against the tool's schema."),
        parameters={"type": "object", "properties": {
            "tool": {"type": "string", "description": "Full tool name, e.g. 'myplugin.do_something'."},
            "arguments": {"type": "object", "description": "Arguments of the plugin tool."},
        }, "required": ["tool"]},
        handler=_call_tool,
        dynamic_danger=lambda a: hub.danger_for(a.get("tool"), a.get("arguments")),
        approval_key=lambda a: hub.approval_key(a.get("tool"), a.get("arguments")),
        precheck=lambda a: hub.check(a.get("tool"), a.get("arguments")),
    ))
    registry.register(ToolSpec(
        name="list_plugin_actions",
        category="plugins",
        danger="read",
        description=("List menu entries and dialogs of third-party QGIS plugins the user allowed (level Open UI or "
                     "Tools). `hidden_plugins` counts plugins the user has not enabled."),
        parameters={"type": "object", "properties": {}},
        handler=_list_actions,
    ))
    registry.register(ToolSpec(
        name="trigger_plugin_action",
        category="plugins",
        danger="read",
        always_confirm=True,
        precheck=_precheck_action,
        description=("Open a plugin menu entry or dialog (id from list_plugin_actions) for the user. Q-Copilot cannot "
                     "see or fill it; the user continues there. Always asks the user for approval."),
        parameters={"type": "object", "properties": {
            "id": {"type": "string", "description": "Action id from list_plugin_actions."},
        }, "required": ["id"]},
        handler=_trigger_action,
    ))
