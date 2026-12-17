# SPDX-License-Identifier: GPL-2.0-or-later
"""Plugin tool registry, public API v1 and a dependency-free argument validator."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .tool_registry import sanitize_schema

API_VERSION = "1.0"
DANGER_LEVELS = ("read", "write", "destructive")
ORIGINS = ("hook", "push", "adapter")

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass
class PluginToolSpec:
    plugin: str
    name: str
    description: str
    parameters: dict
    handler: Callable[[dict], Any]
    danger: str = "read"
    dynamic_danger: Optional[Callable[[dict], str]] = None
    origin: str = "push"

    @property
    def full_name(self) -> str:
        return f"{self.plugin}.{self.name}"

    @property
    def source(self) -> str:
        return "built-in" if self.origin == "adapter" else "plugin"

    def effective_danger(self, args: dict) -> str:
        if self.dynamic_danger is not None:
            try:
                value = self.dynamic_danger(args or {})
            except Exception:
                return self.danger
            if value in DANGER_LEVELS:
                return value
        return self.danger


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _in_enum(value: Any, enum: list) -> bool:
    """Membership that keeps True/1 and False/0 apart (Python treats them as equal)."""
    for option in enum:
        if isinstance(option, bool) != isinstance(value, bool):
            continue
        if option == value:
            return True
    return False


_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": _is_number,
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
    "object": lambda v: isinstance(v, dict),
    "null": lambda v: v is None,
}


def validate_arguments(schema: dict, args: Any, path: str = "arguments") -> list:
    """Return human-readable errors; an empty list means valid."""
    errors: list = []
    if not isinstance(schema, dict):
        return errors
    expected = schema.get("type")
    if isinstance(expected, str) and expected in _TYPE_CHECKS:
        if not _TYPE_CHECKS[expected](args):
            article = "an object" if expected == "object" else expected
            errors.append(f"{path}: must be {article}")
            return errors
    enum = schema.get("enum")
    if isinstance(enum, list) and not _in_enum(args, enum):
        errors.append(f"{path}: must be one of {', '.join(str(e) for e in enum)}")
    if _is_number(args):
        minimum, maximum = schema.get("minimum"), schema.get("maximum")
        if _is_number(minimum) and args < minimum:
            errors.append(f"{path}: must be >= {minimum}")
        if _is_number(maximum) and args > maximum:
            errors.append(f"{path}: must be <= {maximum}")
    if isinstance(args, dict):
        props = schema.get("properties")
        props = props if isinstance(props, dict) else {}
        required = schema.get("required")
        for key in required if isinstance(required, list) else []:
            if key not in args:
                errors.append(f"{path}.{key}: required")
        for key, sub in props.items():
            if key in args:
                errors.extend(validate_arguments(sub, args[key], f"{path}.{key}"))
    elif isinstance(args, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for i, element in enumerate(args):
                errors.extend(validate_arguments(items, element, f"{path}[{i}]"))
    return errors


class PluginToolRegistry:
    def __init__(self) -> None:
        self._tools: dict = {}

    def register(self, *, plugin, name, description, parameters, handler,
                 danger="read", dynamic_danger=None, origin="push") -> str:
        if not isinstance(plugin, str) or not plugin:
            raise ValueError("plugin must be a non-empty string")
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise ValueError(f"invalid tool name {name!r}: must match {_NAME_RE.pattern}")
        if not isinstance(description, str):
            raise ValueError("description must be a string")
        description = _CONTROL_RE.sub("", description)
        if not 1 <= len(description) <= 1024:
            raise ValueError("description must be 1-1024 characters")
        if not isinstance(parameters, dict) or parameters.get("type", "object") != "object":
            raise ValueError("parameters must be an object JSON schema")
        if danger not in DANGER_LEVELS:
            raise ValueError(f"danger must be one of {', '.join(DANGER_LEVELS)}")
        if not callable(handler):
            raise ValueError("handler must be callable")
        if dynamic_danger is not None and not callable(dynamic_danger):
            raise ValueError("dynamic_danger must be callable")
        if origin not in ORIGINS:
            raise ValueError(f"origin must be one of {', '.join(ORIGINS)}")
        schema = sanitize_schema(parameters, "openai")
        schema["type"] = "object"
        schema.setdefault("properties", {})
        spec = PluginToolSpec(plugin, name, description, schema, handler,
                              danger, dynamic_danger, origin)
        self._tools[spec.full_name] = spec
        return spec.full_name

    def unregister_plugin(self, plugin: str, origins: Optional[set] = None) -> int:
        doomed = [k for k, t in self._tools.items()
                  if t.plugin == plugin and (origins is None or t.origin in origins)]
        for key in doomed:
            del self._tools[key]
        return len(doomed)

    def get(self, full_name: str) -> Optional[PluginToolSpec]:
        return self._tools.get(full_name)

    def tools_for(self, plugin: str) -> list:
        return sorted((t for t in self._tools.values() if t.plugin == plugin),
                      key=lambda t: t.name)

    def plugins(self) -> set:
        return {t.plugin for t in self._tools.values()}

    def clear(self) -> None:
        self._tools.clear()


class QCopilotMcpApi:
    """Public object other plugins use to push tools (becomes ``plugin.api``)."""

    API_VERSION = API_VERSION

    def __init__(self, registry: PluginToolRegistry, is_loaded: Callable[[str], bool]) -> None:
        self._registry = registry
        self._is_loaded = is_loaded

    def register_tool(self, *, plugin, name, description, parameters, handler,
                      danger="read", dynamic_danger=None) -> str:
        if not self._is_loaded(plugin):
            raise ValueError(f"plugin {plugin!r} is not loaded")
        return self._registry.register(
            plugin=plugin, name=name, description=description, parameters=parameters,
            handler=handler, danger=danger, dynamic_danger=dynamic_danger, origin="push")

    def unregister_plugin(self, plugin: str) -> None:
        """Remove the tools this plugin pushed; hook and built-in adapter tools stay."""
        self._registry.unregister_plugin(plugin, {"push"})


class BoundPluginApi:
    """API handed to a plugin's hook or built-in adapter, bound to one plugin."""

    API_VERSION = API_VERSION

    def __init__(self, registry: PluginToolRegistry, plugin: str, origin: str) -> None:
        self._registry = registry
        self._plugin = plugin
        self._origin = origin

    def register_tool(self, *, name, description, parameters, handler,
                      danger="read", dynamic_danger=None) -> str:
        return self._registry.register(
            plugin=self._plugin, name=name, description=description, parameters=parameters,
            handler=handler, danger=danger, dynamic_danger=dynamic_danger, origin=self._origin)
