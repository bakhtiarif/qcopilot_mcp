# SPDX-License-Identifier: GPL-2.0-or-later
"""
Checks the arguments of a tool call against the tool's JSON schema, before anything else looks at them.

AI models send "false" for false, "12" for 12, "delete " for delete, JSON text for a list, or a name that does
not exist. A value with only one possible meaning is put right. Everything else is refused with a message the
model can act on, so no tool has to guess. Pure Python: it also runs on threads that must not touch QGIS.
"""

from __future__ import annotations

import difflib
import json
import math
import re
from typing import Any, Callable

_NOT_GIVEN, _WRONG = object(), object()
_TRUE, _FALSE = ("true", "yes", "on", "1"), ("false", "no", "off", "0")
# Details of the call itself that some clients (Cursor, n8n, Antigravity) or the chat add to the arguments
_ABOUT_THE_CALL = frozenset({
    "step_label", "random_string", "sessionId", "toolCallId", "toolAction", "toolSummary", "waitForPreviousTools", "wait_for_previous",
})


def check_arguments(schema: Any, args: Any, *, internal: bool = False) -> tuple[dict[str, Any], list[str]]:
    """(arguments as the tool expects them, what is wrong with them). The tool must not run when something is wrong.

    `_...` arguments are set by the plugin itself: they are dropped unless `internal`.
    """
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return {}, ["the arguments must be a JSON object"]
    own = {k: v for k, v in args.items() if str(k).startswith("_")}
    problems: list[str] = []
    clean = _object_items(schema if isinstance(schema, dict) else {}, {k: v for k, v in args.items() if k not in own}, "", problems)
    return ({**clean, **own} if internal else clean), problems


def _object_items(schema: dict[str, Any], given: dict[str, Any], path: str, problems: list[str]) -> dict[str, Any]:
    props = schema.get("properties")
    if not isinstance(props, dict):
        return dict(given)  # free-form object, or a tool without a schema
    if not props:
        return {}
    clean: dict[str, Any] = {}
    wrong = set()
    for name, value in given.items():
        if name in props:
            value = _value(props[name], value, f"{path}{name}", problems)
            if value is _WRONG:
                wrong.add(name)
            elif value is not _NOT_GIVEN:
                clean[name] = value
        elif path or name not in _ABOUT_THE_CALL:
            closest = _closest(str(name), [p for p in props if p not in given])
            problems.append(f"unknown argument `{path}{str(name)[:40]}`" + (f" (did you mean `{path}{closest}`?)" if closest else ""))
    for name in schema.get("required") or []:
        if name not in clean and name not in wrong:
            choices = props.get(name, {}).get("enum")
            problems.append(f"`{path}{name}` is required" + (f": one of {_listed(choices)}" if choices else ""))
    return clean


def _value(schema: dict[str, Any], value: Any, path: str, problems: list[str]) -> Any:
    """The usable value, _NOT_GIVEN, or _WRONG after adding the reason to `problems`."""
    options = schema.get("anyOf") or schema.get("oneOf")
    kind, choices = schema.get("type"), schema.get("enum")
    if value is None or (isinstance(value, str) and not value.strip() and (options or choices or kind not in (None, "string"))):
        return _NOT_GIVEN
    if options:
        for option in options:
            reasons: list[str] = []
            found = _value(option, value, path, reasons)
            if found not in (_WRONG, _NOT_GIVEN):
                return found
            if reasons and f"`{path}`" not in reasons[0]:  # the right kind of value, with something wrong inside it
                problems.extend(reasons)
                return _WRONG
        return _refuse(problems, path, ", or ".join(_expected(o) for o in options), value)
    if choices:
        match = {_plain(c): c for c in choices}.get(_plain(value)) if isinstance(value, (str, int, float)) else None
        return match if match is not None else _refuse(problems, path, _expected(schema), value)
    if kind not in _CONVERT:
        return value
    try:
        value = _CONVERT[kind](value, schema)
    except (ValueError, OverflowError, RecursionError):
        return _refuse(problems, path, _expected(schema), value)
    before = len(problems)
    if kind in ("integer", "number"):
        low, high = schema.get("minimum"), schema.get("maximum")
        if (low is not None and value < low) or (high is not None and value > high):
            limits = f"between {low} and {high}" if None not in (low, high) else f"at least {low}" if high is None else f"at most {high}"
            return _refuse(problems, path, limits, value)
    elif kind == "object":
        value = _object_items(schema, value, f"{path}.", problems)
    elif kind == "array":
        low, high = schema.get("minItems"), schema.get("maxItems")
        if (low is not None and len(value) < low) or (high is not None and len(value) > high):
            count = str(low) if low == high else f"at least {low}" if high is None else f"at most {high}" if low is None else f"{low} to {high}"
            problems.append(f"`{path}` must have {count} items, not {len(value)}")
            return _WRONG
        value = _items(schema.get("items") or {}, value, path, problems)
    return value if len(problems) == before else _WRONG


def _items(schema: dict[str, Any], values: list[Any], path: str, problems: list[str]) -> list[Any]:
    out = []
    for i, item in enumerate(values):
        found = _value(schema, item, f"{path}[{i}]", problems)
        if found is _NOT_GIVEN and "type" in schema:
            _refuse(problems, f"{path}[{i}]", _expected(schema), item)
        out.append(item if found in (_NOT_GIVEN, _WRONG) else found)
    return out


# --------------------------------------------------------------------------------------------- one type each

def _to_text(value: Any, schema: dict[str, Any]) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)) and schema.get("accepts_json"):  # the text of a JSON file sent as an object
        return json.dumps(value, ensure_ascii=False, indent=2)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(value)
    return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)


def _to_number(value: Any, _schema: dict[str, Any]) -> int | float:
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            value = float(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(value)
    return value


def _to_integer(value: Any, schema: dict[str, Any]) -> int:
    number = _to_number(value, schema)
    if number != int(number):
        raise ValueError(value)
    return int(number)


def _to_boolean(value: Any, _schema: dict[str, Any]) -> bool:
    text = str(value).strip().lower()
    if text not in _TRUE + _FALSE:
        raise ValueError(value)
    return text in _TRUE


def _to_list(value: Any, schema: dict[str, Any]) -> list[Any]:
    if isinstance(value, str):
        if value.strip().startswith("["):
            value = json.loads(value)
        elif (schema.get("items") or {}).get("type") in ("number", "integer"):
            value = value.split(",")
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _to_object(value: Any, _schema: dict[str, Any]) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, dict):
        raise ValueError(value)
    return value


_CONVERT: dict[Any, Callable[[Any, dict[str, Any]], Any]] = {
    "string": _to_text, "number": _to_number, "integer": _to_integer, "boolean": _to_boolean, "array": _to_list, "object": _to_object,
}


# --------------------------------------------------------------------------------------------- messages

_KIND_NAMES = {"string": "text", "number": "a number", "integer": "a whole number", "boolean": "true or false",
               "array": "a list", "object": "an object"}


def _listed(choices: list[Any]) -> str:
    return ", ".join(str(c) for c in choices)


def _expected(schema: dict[str, Any]) -> str:
    return f"one of {_listed(schema['enum'])}" if schema.get("enum") else _KIND_NAMES.get(schema.get("type"), "another value")


def _refuse(problems: list[str], path: str, expected: str, value: Any) -> Any:
    shown = str(value)
    problems.append(f"`{path}` must be {expected}, not {shown[:40]}{'...' if len(shown) > 40 else ''}")
    return _WRONG


def _plain(text: Any) -> str:
    return re.sub(r"[\s_-]+", "_", str(text).strip().lower())


def _closest(name: str, names: list[str]) -> str:
    """The declared argument that was probably meant."""
    found = difflib.get_close_matches(name.lower(), names, n=1)
    low = name.lower()
    return found[0] if found else next((n for n in names if n in low or low in n), "")
