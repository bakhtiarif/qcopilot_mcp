# SPDX-License-Identifier: GPL-2.0-or-later
"""
Plugin hub: discovers third-party plugin tools (pull hook, push, built-in adapters),
lists them only for plugins the user enabled at level ``tools``, and gates every call.

A plugin the user has not enabled is indistinguishable from one that does not exist.
This module needs no QGIS: everything environment-specific is injected.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Optional

from .plugin_access import PluginAccessStore
from .plugin_api import (
    BoundPluginApi,
    PluginToolRegistry,
    QCopilotMcpApi,
    validate_arguments,
)
from .redaction import scrub_payload
from .tool_registry import tool_error

HOOK_NAME = "qcopilot_mcp_tools"
UNKNOWN_SUGGESTION = (
    "Call list_plugin_tools; if the plugin is hidden, ask the user to enable it "
    "with the Plugins button in the Q-Copilot MCP panel."
)


def unknown_tool_error() -> dict:
    """The one error for a hidden, Off or non-existent plugin tool."""
    return tool_error("Unknown plugin tool.", "UNKNOWN_TOOL", UNKNOWN_SUGGESTION)


def plugin_call_approval_key(full_name: Any, danger: str) -> str:
    """Session-approval key of call_plugin_tool: per tool AND danger level.

    "Allow for this session" on a write call must not also approve a destructive call of
    the same tool. Built only from what the agent passed and the computed danger.
    """
    return f"call_plugin_tool:{full_name}:{danger}"


class PluginHub:
    def __init__(
        self,
        access: PluginAccessStore,
        plugins_provider: Callable[[], Mapping[str, object]],
        adapters: Mapping[str, Any],
        version_of: Callable[[str], str],
        eligible: Callable[[str], bool],
    ) -> None:
        self._access = access
        self._provider = plugins_provider
        self._adapters = dict(adapters)
        self._version_of = version_of
        self._eligible = eligible
        self._signature: Any = None
        self._seen: dict = {}  # keeps old plugin objects alive so id() values cannot be reused
        self.status: dict = {}
        self.registry = PluginToolRegistry()
        self.api = QCopilotMcpApi(self.registry, is_loaded=lambda p: p in self._provider())

    # ------------------------------------------------------------------ discovery
    def _loaded(self) -> dict:
        return {pid: obj for pid, obj in dict(self._provider()).items() if self._eligible(pid)}

    def sync(self, force: bool = False) -> None:
        current = dict(self._provider())
        signature = frozenset((k, id(v)) for k, v in current.items())
        if not force and signature == self._signature:
            return
        self._signature = None  # stays unset if the rebuild is interrupted
        self._seen = current
        loaded = {pid: obj for pid, obj in current.items() if self._eligible(pid)}
        reg = self.registry

        for pid in reg.plugins() - set(loaded):
            reg.unregister_plugin(pid)
        for pid in reg.plugins():
            reg.unregister_plugin(pid, {"hook", "adapter"})
        self.status = {}

        hooked = set()
        for pid, obj in loaded.items():
            try:
                hook = getattr(obj, HOOK_NAME, None)
                if not callable(hook):
                    continue
                hooked.add(pid)
                hook(BoundPluginApi(reg, pid, "hook"))
            except Exception as exc:  # a plugin must never break Q-Copilot
                reg.unregister_plugin(pid, {"hook"})
                self.status[pid] = f"{type(exc).__name__}: {exc}"

        for pid, module in self._adapters.items():
            obj = loaded.get(pid)
            if obj is None or pid in hooked:
                continue
            if any(t.origin in ("hook", "push") for t in reg.tools_for(pid)):
                continue
            package = type(obj).__module__.split(".")[0]
            try:
                module.register(BoundPluginApi(reg, pid, "adapter"), package)
            except Exception as exc:
                reg.unregister_plugin(pid, {"adapter"})
                self.status[pid] = f"built-in adapter incompatible: {exc}"
        self._signature = signature

    # ------------------------------------------------------------------ introspection
    def adapter_warning(self, plugin_id: str) -> str:
        module = self._adapters.get(plugin_id)
        if module is None or not any(t.origin == "adapter" for t in self.registry.tools_for(plugin_id)):
            return ""
        tested = tuple(module.TESTED_VERSIONS)
        version = self._version_of(plugin_id)
        if version in tested:
            return ""
        return f"Built-in adapter tested with {', '.join(tested)}; installed {version}."

    def tool_count(self, plugin_id: str) -> tuple:
        tools = self.registry.tools_for(plugin_id)
        if not tools:
            return (0, "")
        return (len(tools), tools[0].source)

    def list_tools(self, plugin_filter: str = "") -> dict:
        self.sync()
        loaded = self._loaded()
        plugins = []
        hidden = 0
        for pid in sorted(loaded):
            if not self._access.allows_tools(pid):
                hidden += 1
                continue
            if plugin_filter and pid != plugin_filter:
                continue
            tools = self.registry.tools_for(pid)
            if not tools:
                continue
            plugins.append({
                "plugin": pid,
                "name": pid,
                "version": self._version_of(pid),
                "source": tools[0].source,
                "tools": [{
                    "name": t.full_name,
                    "description": t.description,
                    "danger": t.danger,
                    "parameters": t.parameters,
                } for t in tools],
            })
        return {
            "plugins": plugins,
            "hidden_plugins": hidden,
            "suggestion": UNKNOWN_SUGGESTION if hidden else "",
        }

    # ------------------------------------------------------------------ gates
    def _visible(self, full_name: str):
        spec = self.registry.get(full_name) if isinstance(full_name, str) else None
        if spec is None:
            return None
        if spec.plugin not in self._loaded() or not self._access.allows_tools(spec.plugin):
            return None
        return spec

    def danger_for(self, full_name: str, arguments: Any) -> str:
        self.sync()
        spec = self._visible(full_name)
        if spec is None:
            return "read"
        return spec.effective_danger(arguments if isinstance(arguments, dict) else {})

    def _checked(self, full_name: Any, arguments: Any) -> tuple:
        """(spec, args, None) when the call may go on, else (None, None, error dict)."""
        self.sync()
        spec = self._visible(full_name)
        if spec is None:
            return None, None, unknown_tool_error()
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            errors = ["arguments: must be an object"]
        else:
            try:
                errors = validate_arguments(spec.parameters, args)
            except RecursionError:
                errors = ["arguments: nested too deeply"]
        if errors:
            return None, None, tool_error("Invalid arguments: " + "; ".join(errors), "BAD_ARGUMENT",
                                          "Fix the listed fields and call again.", errors=errors)
        return spec, args, None

    def check(self, full_name: Any, arguments: Any) -> Optional[dict]:
        """Error dict for a call that must not reach the approval dialog, or None to go on."""
        return self._checked(full_name, arguments)[2]

    def reset(self) -> None:
        """Forget every plugin tool and discovery state (on unload)."""
        self.registry.clear()
        self._seen = {}
        self._signature = None
        self.status = {}

    def approval_key(self, full_name: Any, arguments: Any) -> str:
        return plugin_call_approval_key(full_name, self.danger_for(full_name, arguments))

    def call(self, full_name: str, arguments: Any) -> dict:
        spec, args, err = self._checked(full_name, arguments)
        if err is not None:
            return err
        try:
            result = spec.handler(args)
        except Exception as exc:
            return tool_error(scrub_payload(f"{type(exc).__name__}: {exc}"), "PLUGIN_TOOL_ERROR")
        out = result if isinstance(result, dict) else {"result": result}
        warning = self.adapter_warning(spec.plugin)
        if warning:
            out = dict(out)
            out["_adapter_warning"] = warning
        return out
