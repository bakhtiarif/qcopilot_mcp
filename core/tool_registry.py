# SPDX-License-Identifier: GPL-2.0-or-later
"""
Clean-Room Typed Tool Registry, Self-Documented JSON Schema Compiler,
ACI-Compressed Core Toolset (19 Core Tools), and Intent-Based Pre-Router.

100% of tool schemas and parameter descriptions come directly from Q-Copilot MCP's
own Python `ToolSpec` declarations — zero external server JSON dumps.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .approval import Notice
from .arguments import check_arguments


DANGER_LEVELS = ("read", "write", "destructive")

# "Core tools" in the Q-Copilot MCP panel: the tools most map work needs, for agents that load every tool's schema up
# front (the full list costs about 14,000 tokens). Other tools still run when an agent names them.
CORE_MCP_TOOLS: tuple[str, ...] = (
    "get_project_context", "get_user_context", "list_layers", "get_layer_info", "get_features", "get_field_statistics",
    "evaluate_expression", "select_features", "identify_at_point", "measure",
    "add_data", "manage_layer_tree", "set_layer_visibility", "zoom_to_layer", "set_map_view",
    "set_layer_style", "set_layer_labels", "render_map",
    "list_algorithms", "get_algorithm_help", "run_processing",
    "edit_features", "calculate_field", "manage_layer_editing",
    "export_layer", "save_project",
    "workspace_list_folder", "workspace_load_to_canvas",
    "open_data_catalog", "load_open_dataset",
)
TOOL_SETS = ("all", "core")

_ALLOWED_SCHEMA_KEYS = frozenset({
    "type", "properties", "required", "items", "enum", "description",
    "minimum", "maximum", "minItems", "maxItems", "minLength", "maxLength",
    "default", "anyOf", "oneOf", "additionalProperties",
})


def tool_error(message: str, code: str = "TOOL_ERROR", suggestion: str = "", **facts: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"_error": str(message), "code": str(code)}
    if suggestion:
        out["suggestion"] = str(suggestion)
    if facts:
        out["facts"] = facts
    return out


class AmbiguousLayerError(LookupError):
    """A layer was named, but several layers in the project have that name: only one of them is meant."""

    def __init__(self, ref: str, layers: list[dict[str, Any]]) -> None:
        self.ref = ref
        self.layers = layers
        super().__init__(f"{len(layers)} layers are called '{ref}', so it is not clear which one is meant. Nothing was done.")

    def as_error(self) -> dict[str, Any]:
        return tool_error(str(self), code="AMBIGUOUS_LAYER", layers=self.layers[:20],
                          suggestion="Find out which one is meant and call again with its layer ID.")


def arg_flag(args: dict[str, Any], name: str, default: bool = False) -> bool:
    """Yes/no argument of a tool call; some models send the text "false", which Python would take as true."""
    value = (args or {}).get(name)
    if isinstance(value, str):
        value = value.strip().lower()
        return default if value in ("", "none", "null") else value not in ("false", "0", "no", "off")
    return default if value is None else bool(value)


def overwrite_danger(args: dict[str, Any]) -> str:
    """Danger level of a tool that replaces existing work only when asked to, with overwrite=true or replace=true."""
    return "destructive" if arg_flag(args, "overwrite") or arg_flag(args, "replace") else "write"


def sanitize_schema(schema: dict[str, Any], provider_kind: str = "custom") -> dict[str, Any]:
    """Produces a clean, strict OpenAI/Gemini/Ollama compatible JSON Schema."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    cleaned: dict[str, Any] = {}
    for k, v in schema.items():
        if k not in _ALLOWED_SCHEMA_KEYS:
            continue
        if provider_kind in ("gemini", "custom", "local") and k in ("additionalProperties", "default"):
            continue
        if k == "properties" and isinstance(v, dict):
            cleaned[k] = {pk: sanitize_schema(pv, provider_kind) for pk, pv in v.items() if isinstance(pv, dict)}
        elif k == "items" and isinstance(v, dict):
            cleaned[k] = sanitize_schema(v, provider_kind)
        elif k in ("anyOf", "oneOf") and isinstance(v, list):
            cleaned[k] = [sanitize_schema(item, provider_kind) for item in v if isinstance(item, dict)]
        else:
            cleaned[k] = v
    if "type" not in cleaned and "properties" in cleaned:
        cleaned["type"] = "object"
    return cleaned


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    category: str = "general"
    danger: str = "read"  # read | write | destructive
    dynamic_danger: Callable[[dict[str, Any]], str] | None = None
    always_confirm: bool = False
    approval_key: Callable[[dict[str, Any]], str] | None = None
    precheck: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    notices: Callable[[dict[str, Any]], list[Notice]] | None = None

    def check(self, args: Any, *, internal: bool = False) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """(arguments that match the schema, error dict to return instead of running the tool or None)."""
        clean, problems = check_arguments(self.parameters, args, internal=internal)
        if not problems:
            return clean, None
        names = ", ".join((self.parameters or {}).get("properties") or {})
        return clean, tool_error(f"Invalid arguments for `{self.name}`: {'; '.join(problems[:8])}. Nothing was run.", code="BAD_ARGUMENT",
                                 suggestion=f"Correct these arguments and call the tool again. It accepts: {names}.")

    def run_precheck(self, args: dict[str, Any]) -> dict[str, Any] | None:
        """Error dict to return BEFORE any approval dialog, or None to go on (fails closed)."""
        if self.precheck is None:
            return None
        try:
            res = self.precheck(args or {})
        except AmbiguousLayerError as exc:
            return exc.as_error()
        except Exception:
            return tool_error("Tool precheck failed.", code="PRECHECK_FAILED")
        if isinstance(res, dict) and "_error" in res:
            return res
        return None

    def collect_notices(self, args: dict[str, Any]) -> list[Notice]:
        """What the user must know before this call, such as unsaved work that it throws away. Main thread only."""
        if self.notices is None:
            return []
        try:
            return list(self.notices(args))
        except Exception:
            return [Notice("This call could not be checked. It may throw away unsaved work or run code.")]

    def approval_name(self, args: dict[str, Any]) -> str | None:
        """Key under which "Allow for this session" is remembered: this tool, its action and the danger level.

        None when a custom ``approval_key`` raises or returns no usable key: the call then
        fails closed (it can never be session-approved, so the user is asked every time).
        """
        if self.approval_key is None:
            action = [str(args[name]).strip().lower() for name in ("action", "mode", "algorithm") if args.get(name)]
            return ":".join([self.name, *action, self.effective_danger(args)])
        try:
            key = self.approval_key(args or {})
        except Exception:
            return None
        return key if isinstance(key, str) and key else None

    def effective_danger(self, args: dict[str, Any]) -> str:
        """Danger level of this call. `args` are checked arguments; when the level is unclear, the call counts as destructive."""
        if self.dynamic_danger is None:
            return self.danger
        try:
            level = self.dynamic_danger(args or {})
        except Exception:
            level = ""
        return level if level in DANGER_LEVELS else "destructive"


class ToolRegistry:
    """Central registry of clean-room Q-Copilot MCP tools."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    @property
    def tool_count(self) -> int:
        return len(self._tools)

    @property
    def tool_names(self) -> list[str]:
        return sorted(self._tools.keys())

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    def get_tool(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def execute(self, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        spec = self._tools.get(name)
        if spec is None:
            return tool_error(f"Unknown tool '{name}'. Call tools/list for valid tool names.", code="UNKNOWN_TOOL")
        call_args, error = spec.check(args, internal=True)
        if error is not None:
            return error
        try:
            res = spec.handler(call_args)
        except AmbiguousLayerError as exc:
            return exc.as_error()
        return res if isinstance(res, dict) else {"result": res}
