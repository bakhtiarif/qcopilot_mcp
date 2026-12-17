# Plugin Tool Registry + Plugin Access Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Also load the `qgis-plugin` skill before touching plugin code (Qt5/Qt6 compatibility, plugins.qgis.org scanner rules).

**Goal:** Let external MCP agents reach third-party QGIS plugins through registered tools (API v1, KUGI adapter as the first user) and a UI-opening fallback, gated by a per-plugin Off / Open UI / Tools level that the user sets in a new Plugins dialog.

**Architecture:** A QGIS-free core (`core/plugin_access.py`, `core/plugin_api.py`, `core/plugin_hub.py`, `core/plugin_actions.py`) holds access levels, the plugin tool registry, argument validation, discovery (pull hook, push, built-in adapters) and the call gates. Thin QGIS glue (`tools/plugin_bridge_tools.py`, `adapters/kugi.py`, `ui/plugins_dialog.py`, `plugin.py`) exposes four fixed MCP tools and wires the hub into the plugin lifecycle. The MCP tool list stays static (`listChanged: False`).

**Tech Stack:** Python 3 (QGIS 3.28–4.x bundled Python), PyQGIS, `qgis.PyQt` (Qt5 & Qt6), stdlib `unittest` (no pytest, no new pip dependencies).

**Spec:** `docs/superpowers/specs/2026-12-17-plugin-tool-registry-design.md`

## Global Constraints

- QGIS 3.28 – 4.99, Qt5 and Qt6. Use `qt_enum(...)` from `core/compat.py` for every Qt enum, and `exec_dialog` for dialogs.
- Zero external pip dependencies. No `exec`/`eval`. Third-party plugin modules are imported only with `importlib.import_module`. Must pass the plugins.qgis.org scanner (Bandit, Flake8, detect-secrets).
- Every QGIS/Qt access runs on the main thread. Tool handlers already run there via `McpBridge.run_on_main`.
- Modules under `core/` that the tests import must not import `qgis` at module top level. Import it inside functions.
- The plugin's runtime key in `qgis.utils.plugins` is `q_copilot_mcp`, but the repo folder is `mcp_q_copilot`. Never hardcode the plugin's own key. Derive it from `__name__.split(".")[0]`.
- Access level values: `off`, `ui`, `tools`. Settings key: `plugin_access_json`. A missing key means `off`.
- Always excluded: own key, `q_copilot_mcp`, `q_copilot`, `plugin_reloader`, and every plugin whose folder is under `QgsApplication.pkgDataPath()/python/plugins`.
- Tool name rule: `^[a-z][a-z0-9_]{1,47}$`. Full name `<plugin>.<name>`. Description 1–1024 chars. `API_VERSION = "1.0"`.
- UI text in English. Version 2.6.0. In `metadata.txt` changelog, no bare `%` sign.
- `tests/` and `docs/` must never go into the release ZIP. ZIPs are built outside the repo.
- Run all tests from the repo root with `python -m unittest discover -s tests -t . -v`.

## Review Focus

1. **A plugin hook that raises, or that registers a bad tool.** Q-Copilot must keep running, the other plugins' tools must stay, and the Plugins dialog must show that plugin with 0 tools. Covered in Task 3 (`test_hook_exception_is_isolated`).
2. **A plugin unloaded or reloaded mid-session (Plugin Reloader).** Its tools disappear on the next call, and after a reload its tools return without duplicates. Covered in Task 3 (`test_sync_removes_unloaded_plugin`, `test_reload_replaces_not_duplicates`).
3. **An agent probing a plugin that is Off.** Calling its tool, asking its danger, or triggering its action must look exactly like a non-existent name: no approval dialog, same `UNKNOWN_TOOL`. Covered in Task 3 (`test_off_plugin_indistinguishable`, `test_danger_for_hidden_is_read`).
4. **Wrong argument types from the agent** (a string where an integer is expected, a missing required field, `bool` passed as integer). The result is `BAD_ARGUMENT` with the field path, and the handler is never called. Covered in Task 2 (`test_validate_bool_is_not_integer`, `test_validate_reports_path`).
5. **An export target that partly exists** (the `.qml` exists but the `.shp` does not). It still counts as existing and needs `overwrite=true`. Covered in Task 7 (`test_existing_outputs_partial`).

---

### Task 1: Access levels store and plugin eligibility

**Files:**
- Create: `core/plugin_access.py`
- Create: `tests/__init__.py` (empty), `tests/_support.py`, `tests/test_plugin_access.py`

**Interfaces:**
- Produces:
  - `LEVELS: tuple[str, ...] = ("off", "ui", "tools")`
  - `ALWAYS_EXCLUDED: frozenset[str] = frozenset({"q_copilot_mcp", "q_copilot", "plugin_reloader"})`
  - `own_plugin_key() -> str`: `__name__.split(".")[0]`
  - `class PluginAccessStore(settings)`, where `settings` is any object with `get(key, default)` / `set(key, value)`:
    `level(plugin_id: str) -> str`, `set_level(plugin_id: str, level: str) -> None` (raises `ValueError` for an unknown level), `all_levels() -> dict[str, str]`, `allows_ui(plugin_id) -> bool` (`ui` or `tools`), `allows_tools(plugin_id) -> bool` (`tools`).
  - `is_eligible(plugin_id: str, plugin_dir: str, core_plugins_dir: str, self_id: str) -> bool`
  - `@dataclass PluginInfo: id: str, name: str, version: str, path: str`
  - `eligible_plugins() -> list[PluginInfo]`: QGIS-only. Reads `qgis.utils.plugins`, `qgis.utils.pluginMetadata(id, "name"/"version")`, and the module file path of each plugin instance. Sorted by `name.casefold()`.

- [ ] **Step 1: Write `tests/_support.py`.** It makes the package importable without QGIS:

```python
import importlib, sys
from pathlib import Path
REPO = Path(__file__).resolve().parents[1]
if str(REPO.parent) not in sys.path:
    sys.path.insert(0, str(REPO.parent))
def load(module: str):
    return importlib.import_module(f"{REPO.name}.{module}")
class FakeSettings:
    def __init__(self): self.data = {}
    def get(self, key, default=""): return self.data.get(key, default)
    def set(self, key, value): self.data[key] = value
```

- [ ] **Step 2: Write failing tests in `tests/test_plugin_access.py`.**
  - `test_default_is_off`: `PluginAccessStore(FakeSettings()).level("kugi") == "off"`
  - `test_roundtrip`: after `set_level("kugi", "tools")`, `level("kugi") == "tools"`, `allows_tools("kugi")` and `allows_ui("kugi")` are True, and `json.loads(settings.data["plugin_access_json"]) == {"kugi": "tools"}`
  - `test_ui_level`: `set_level("x", "ui")` gives `allows_ui` True and `allows_tools` False
  - `test_unknown_level_raises`: `set_level("x", "all")` raises `ValueError`
  - `test_corrupt_json_means_off`: with `settings.data["plugin_access_json"] = "{not json"`, `level("kugi") == "off"` and `all_levels() == {}`
  - `test_stored_bad_value_means_off`: with stored `'{"kugi": "admin"}'`, `level("kugi") == "off"`
  - `test_excluded_ids`: `is_eligible(x, "D:/p/x", "C:/QGIS/python/plugins", "q_copilot_mcp")` is False for `x` in `q_copilot_mcp`, `q_copilot`, `plugin_reloader`, and True for `kugi`
  - `test_self_id_excluded`: `is_eligible("mcp_q_copilot", "D:/x", "C:/core", "mcp_q_copilot")` is False
  - `test_core_plugin_excluded`: `is_eligible("processing", "C:/QGIS/apps/qgis/python/plugins/processing", "C:/QGIS/apps/qgis/python/plugins", "q")` is False. The same with different letter case is also False on Windows (`os.path.normcase`).

- [ ] **Step 3: Run and confirm failure.** Run `python -m unittest tests.test_plugin_access -v`. Expected: ImportError / FAIL.

- [ ] **Step 4: Implement `core/plugin_access.py`.** The path check uses `os.path.normcase(os.path.abspath(...))` and `os.path.commonpath`, and treats a `ValueError` from `commonpath` (different drives) as "not under".

- [ ] **Step 5: Run and confirm pass.** Run `python -m unittest tests.test_plugin_access -v`. Expected: all OK.

- [ ] **Step 6: Commit.** `git add core/plugin_access.py tests/ && git commit -m "feat: per-plugin agent access levels (off/ui/tools)"`

---

### Task 2: Plugin tool registry, public API v1, argument validator

**Files:**
- Create: `core/plugin_api.py`
- Test: `tests/test_plugin_api.py`

**Interfaces:**
- Consumes: `sanitize_schema(schema, provider_kind)` from `core/tool_registry.py`
- Produces:
  - `API_VERSION = "1.0"`, `DANGER_LEVELS = ("read", "write", "destructive")`
  - `@dataclass PluginToolSpec: plugin: str, name: str, description: str, parameters: dict, handler: Callable[[dict], Any], danger: str = "read", dynamic_danger: Callable[[dict], str] | None = None, origin: str = "push"`. `origin` is one of `hook | push | adapter`.
    - `full_name` property gives `f"{plugin}.{name}"`
    - `source` property gives `"built-in"` when `origin == "adapter"`, else `"plugin"`
    - `effective_danger(args) -> str` returns `dynamic_danger(args)` if it returns a value in `DANGER_LEVELS`, else `danger`. Exceptions fall back to `danger`.
  - `validate_arguments(schema: dict, args: Any, path: str = "arguments") -> list[str]`
  - `class PluginToolRegistry`:
    - `register(*, plugin, name, description, parameters, handler, danger="read", dynamic_danger=None, origin="push") -> str` (returns the full name; raises `ValueError`)
    - `unregister_plugin(plugin: str, origins: set[str] | None = None) -> int`
    - `get(full_name) -> PluginToolSpec | None`
    - `tools_for(plugin) -> list[PluginToolSpec]` (sorted by name)
    - `plugins() -> set[str]`
    - `clear() -> None` (removes every tool; used in `plugin.py unload()`)
  - `class QCopilotMcpApi` (public object, becomes `plugin.api`): `API_VERSION`, `register_tool(*, plugin, name, description, parameters, handler, danger="read", dynamic_danger=None) -> str` (origin `push`; raises `ValueError` if `is_loaded(plugin)` is False), `unregister_plugin(plugin) -> None`. Constructor: `QCopilotMcpApi(registry: PluginToolRegistry, is_loaded: Callable[[str], bool])`.
  - `class BoundPluginApi` (passed to hooks and adapters): `API_VERSION`, `register_tool(*, name, description, parameters, handler, danger="read", dynamic_danger=None) -> str`. Constructor: `BoundPluginApi(registry, plugin: str, origin: str)`.

- [ ] **Step 1: Write failing tests.**
  - `test_register_full_name`: `register(plugin="kugi", name="validate_layer", description="d", parameters={"type":"object","properties":{}}, handler=lambda a: {})` returns `"kugi.validate_layer"`, and `get("kugi.validate_layer").source == "plugin"`
  - `test_bad_names`: `ValueError` for names `"Validate"`, `"v"`, `"1abc"`, `"a-b"`, and `"a"*49`. `"ab"` and `"a"*48` are accepted.
  - `test_description_bounds`: `""` and `"x"*1025` raise. `"bad\x00desc"` is stored without the control char.
  - `test_parameters_must_be_object_schema`: `parameters={"type":"array"}` raises. `{"properties":{}}` is accepted, and the stored schema has `"type": "object"`.
  - `test_schema_sanitized`: a property with key `"$ref"` or `"format"` is dropped, `"enum"` is kept
  - `test_bad_danger_and_handler`: `danger="admin"` raises, `handler=None` raises
  - `test_reregister_replaces`: registering the same name twice leaves exactly one tool, with the second description
  - `test_unregister_by_origin`: with one tool of origin `hook` and one of origin `push` for plugin p, `unregister_plugin("p", {"hook"})` returns 1 and the push tool remains
  - `test_effective_danger`: with `dynamic_danger=lambda a: "destructive" if a.get("overwrite") else "write"` and `danger="write"`, the result is `"destructive"` for `{"overwrite": True}` and `"write"` for `{}`. A raising lambda gives `"write"`. A lambda returning `"admin"` gives `"write"`.
  - `test_validate_ok`: schema `{"type":"object","properties":{"layer":{"type":"string"},"n":{"type":"integer","minimum":1,"maximum":5},"fmt":{"type":"array","items":{"type":"string","enum":["shp","gpkg"]}}},"required":["layer"]}` with `{"layer":"a","n":3,"fmt":["shp"]}` gives `[]`
  - `test_validate_reports_path`: the same schema with `{"n":9,"fmt":["kml"]}` gives a list containing `"arguments.layer: required"`, `"arguments.n: must be <= 5"`, `"arguments.fmt[0]: must be one of shp, gpkg"`
  - `test_validate_bool_is_not_integer`: `{"layer":"a","n":True}` gives an error at `arguments.n`. `number` accepts `1` and `1.5`.
  - `test_validate_non_object_args`: `validate_arguments(schema, "x") == ["arguments: must be an object"]`
  - `test_api_push_requires_loaded`: with `QCopilotMcpApi(reg, is_loaded=lambda p: p == "kugi")`, `register_tool(plugin="ghost", ...)` raises `ValueError`, and `plugin="kugi"` works with origin `push`
  - `test_bound_api_sets_plugin_and_origin`: `BoundPluginApi(reg, "kugi", "adapter").register_tool(name="x1", ...)` gives `get("kugi.x1").source == "built-in"`

- [ ] **Step 2: Run and confirm failure.** Run `python -m unittest tests.test_plugin_api -v`. Expected: ImportError / FAIL.

- [ ] **Step 3: Implement `core/plugin_api.py`.** Error message format for `validate_arguments`: `"<path>: required"`, `"<path>: must be <type>"`, `"<path>: must be one of a, b"`, `"<path>: must be >= N"` / `"<= N"`. Unknown properties are allowed. Arrays check `items` for every element (`path[i]`). Nested objects are checked recursively.

- [ ] **Step 4: Run and confirm pass.** Run `python -m unittest tests.test_plugin_api -v`. Expected: all OK.

- [ ] **Step 5: Commit.** `git add core/plugin_api.py tests/test_plugin_api.py && git commit -m "feat: plugin tool registry and public API v1"`

---

### Task 3: Plugin hub: discovery, adapters, call gates

**Files:**
- Create: `core/plugin_hub.py`
- Test: `tests/test_plugin_hub.py`

**Interfaces:**
- Consumes: Task 1 (`PluginAccessStore`), Task 2 (`PluginToolRegistry`, `QCopilotMcpApi`, `BoundPluginApi`, `validate_arguments`, `PluginToolSpec`)
- Produces `class PluginHub`:
  - `__init__(self, access: PluginAccessStore, plugins_provider: Callable[[], Mapping[str, object]], adapters: Mapping[str, AdapterModule], version_of: Callable[[str], str], eligible: Callable[[str], bool])`. An `AdapterModule` is any object with `PLUGIN_ID: str`, `TESTED_VERSIONS: tuple[str, ...]`, and `register(api: BoundPluginApi, package_name: str) -> None`.
  - `registry: PluginToolRegistry` and `api: QCopilotMcpApi` (attributes)
  - `sync(force: bool = False) -> None`. This is a no-op when the key set of `plugins_provider()` is unchanged and `force` is False. Otherwise it:
    1. removes tools of plugins no longer loaded
    2. removes all `hook` and `adapter` tools
    3. calls `qcopilot_mcp_tools(BoundPluginApi(reg, pid, "hook"))` on every loaded eligible plugin that has it, catching every `Exception` into `status[pid]`
    4. for each adapter whose `PLUGIN_ID` is loaded and has no `hook`/`push` tools, calls `register(BoundPluginApi(reg, pid, "adapter"), package_name)` with `package_name = type(plugin_obj).__module__.split(".")[0]`, catching `Exception` into `status[pid] = "built-in adapter incompatible: <msg>"` and removing that plugin's adapter tools
  - `status: dict[str, str]`
  - `adapter_warning(plugin_id) -> str`: `""`, or `"Built-in adapter tested with <TESTED_VERSIONS>; installed <version>."`
  - `tool_count(plugin_id) -> tuple[int, str]`: returns (count, `"plugin"` | `"built-in"` | `""`)
  - `list_tools(plugin_filter: str = "") -> dict`: calls `sync()`. Returns `{"plugins": [{"plugin", "name", "version", "source", "tools": [{"name", "description", "danger", "parameters"}]}], "hidden_plugins": N, "suggestion": ...}`. Only plugins with level `tools` and at least one tool are included. `hidden_plugins` counts eligible loaded plugins whose level is not `tools`.
  - `danger_for(full_name: str, arguments: Any) -> str`: the target's `effective_danger` only when the tool is visible (it exists, its plugin is loaded, and its level is `tools`). Otherwise `"read"`.
  - `call(full_name: str, arguments: Any) -> dict`: calls `sync()`, then gates in this order: exists, plugin loaded, level `tools` (any failure → `UNKNOWN_TOOL`, identical payload); then `validate_arguments` (→ `BAD_ARGUMENT`, `facts={"errors": [...]}`); then the handler. Any handler exception gives `PLUGIN_TOOL_ERROR` with `f"{type(exc).__name__}: {exc}"` passed through `scrub_payload`. A non-dict result is wrapped as `{"result": value}`. A non-empty `adapter_warning` is added as `_adapter_warning`.
  - Constants: `UNKNOWN_SUGGESTION = "Call list_plugin_tools; if the plugin is hidden, ask the user to enable it with the Plugins button in the Q-Copilot MCP panel."`

- [ ] **Step 1: Write failing tests with fakes.** Use fake plugin objects (plain classes, optional `qcopilot_mcp_tools` method), a fake adapter module (`types.SimpleNamespace`), and `FakeSettings`.
  - `test_hook_registers_on_sync`: a plugin `p` with a hook registering `t1`, at level `tools`, gives `list_tools()["plugins"][0]["tools"][0]["name"] == "p.t1"` and source `"plugin"`
  - `test_hidden_plugin_counted_not_listed`: `p` at level `off` gives `plugins == []` and `hidden_plugins == 1`
  - `test_hook_exception_is_isolated`: plugin `a` hook raises `RuntimeError("boom")` and plugin `b` hook registers fine. `b`'s tool is listed, `"boom"` is in `status["a"]`, and `tool_count("a") == (0, "")`.
  - `test_adapter_used_when_no_own_tools`: plugin `kugi` without a hook, plus a fake adapter registering `search_catalog`, gives `tool_count("kugi") == (1, "built-in")`, and the adapter received `package_name` equal to the plugin object's module root
  - `test_own_tools_beat_adapter`: plugin `kugi` with a hook and an adapter present: the adapter's `register` is not called
  - `test_adapter_failure_marks_incompatible`: an adapter raising `ImportError("x")` gives `status["kugi"].startswith("built-in adapter incompatible")` and 0 tools
  - `test_adapter_warning_version`: `TESTED_VERSIONS=("1.1.1",)` with `version_of` returning `"1.2.0"` puts `"_adapter_warning"` in the `call()` result. With `"1.1.1"` it is absent.
  - `test_sync_removes_unloaded_plugin`: after the provider drops `p`, `call("p.t1", {})["code"] == "UNKNOWN_TOOL"`
  - `test_reload_replaces_not_duplicates`: the provider returns a new instance of `p` under the same key, and `sync(force=True)` leaves `len(registry.tools_for("p")) == 1`
  - `test_off_plugin_indistinguishable`: `call("p.t1", {})` with `p` at `off` equals `call("nope.x", {})` (same dict)
  - `test_danger_for_hidden_is_read`: a `write` tool of an `off` plugin gives `danger_for(...) == "read"`. At `tools`, the same gives `"write"`.
  - `test_call_validates_before_handler`: a handler that records calls, given missing required args, returns `code == "BAD_ARGUMENT"` and the handler was never called
  - `test_handler_exception_wrapped`: a handler raising `ValueError("bad")` gives `code == "PLUGIN_TOOL_ERROR"` and `"ValueError: bad"` in `_error`
  - `test_non_dict_result_wrapped`: a handler returning `5` gives `{"result": 5}`
  - `test_sync_noop_when_unchanged`: the hook is called once across two `list_tools()` calls with an unchanged provider

- [ ] **Step 2: Run and confirm failure.** Run `python -m unittest tests.test_plugin_hub -v`. Expected: ImportError / FAIL.

- [ ] **Step 3: Implement `core/plugin_hub.py`.** Use `tool_error` from `core/tool_registry.py` and `scrub_payload` from `core/redaction.py`.

- [ ] **Step 4: Run and confirm pass.** Run `python -m unittest tests.test_plugin_hub -v`. Expected: all OK.

- [ ] **Step 5: Commit.** `git add core/plugin_hub.py tests/test_plugin_hub.py && git commit -m "feat: plugin hub with discovery, adapters and fail-closed call gates"`

---

### Task 4: Per-tool approval key in the bridge

**Files:**
- Modify: `core/tool_registry.py` (`ToolSpec`)
- Modify: `core/mcp_bridge.py` (`McpBridge._prepare_on_main`)
- Modify: `core/output_guard.py` (`humanize_tool_call`)
- Test: `tests/test_tool_registry_approval.py`

**Interfaces:**
- Produces: `ToolSpec.approval_key: Callable[[dict], str] | None = None` (a new last dataclass field) and `ToolSpec.approval_name(args: dict) -> str`. It returns `approval_key(args)` when set and the result is a non-empty str; otherwise, or on an exception, it returns `self.name`.

- [ ] **Step 1: Write failing tests.**
  - `test_approval_name_default`: a `ToolSpec` without a key returns its `name`
  - `test_approval_name_custom`: with `approval_key=lambda a: f"call_plugin_tool:{a.get('tool')}"`, args `{"tool":"kugi.export"}` give `"call_plugin_tool:kugi.export"`
  - `test_approval_name_raising_falls_back`: a raising key returns `name`
  - `test_humanize_plugin_tools`: `humanize_tool_call("call_plugin_tool", {"tool":"kugi.export"}, lang="en")` contains `"kugi.export"`. `humanize_tool_call("trigger_plugin_action", {"id":"kugi:Vector/KUGI/KUGI"}, lang="en")` contains `"Vector/KUGI/KUGI"`.

- [ ] **Step 2: Run and confirm failure.** Run `python -m unittest tests.test_tool_registry_approval -v`. Expected: FAIL.

- [ ] **Step 3: Implement.**
  - Add the `ToolSpec` field and method.
  - In `_prepare_on_main`, compute `key = spec.approval_name(args)` and use `key` instead of `name` in `needs_user_approval(...)` and in `approved.add(...)`.
  - Add two `humanize_tool_call` branches. In English: `"Call plugin tool <tool>"` and `"Open plugin menu <path after ':'>"`. In Indonesian: `"Panggil tool plugin <tool>"` and `"Buka menu plugin <path>"`.

- [ ] **Step 4: Run and confirm pass.** Run `python -m unittest discover -s tests -t . -v`. Expected: all OK.

- [ ] **Step 5: Commit.** `git commit -am "feat: per-call approval key so plugin tools are approved one by one"` (check `git status` first, so that only these files are included)

---

### Task 5: Menu action discovery

**Files:**
- Create: `core/plugin_actions.py`
- Test: `tests/test_plugin_actions.py`

**Interfaces:**
- Produces:
  - `@dataclass MenuEntry: path: tuple[str, ...], text: str, tooltip: str, enabled: bool, action: Any`. `path` is the menu titles from the top menu down to the action's parent menu, e.g. `("Vector", "KUGI")`. `text` is the action text.
  - `@dataclass PluginAction: id: str, plugin: str, menu_path: str, tooltip: str, enabled: bool, action: Any`. `menu_path` looks like `"Vector > KUGI > KUGI"`. `id` looks like `"kugi:Vector/KUGI/KUGI"`.
  - `clean_title(text: str) -> str`: drops `&` (keeps a literal `&&` as `&`), strips whitespace, and drops a trailing `…`/`...`
  - `match_plugin_actions(entries: list[MenuEntry], plugin_names: dict[str, str]) -> list[PluginAction]`: `plugin_names` maps plugin id to metadata name. An entry belongs to plugin `p` when `path` has at least 2 items and `clean_title(path[1]).casefold() == plugin_names[p].casefold()`. Entries matching no plugin are dropped. If two plugins share a name, both are dropped (fail closed). The result is sorted by `id`.
  - `collect_menu_entries(iface) -> list[MenuEntry]`: QGIS-only. Walks `iface.pluginMenu()`, `vectorMenu()`, `rasterMenu()`, `databaseMenu()`, `webMenu()`, and `getattr(iface, "meshMenu", None)` recursively. Skips separators and actions that own a submenu. Top-level titles come from `menu.title()`.
  - `find_action(entries_for_plugins: list[PluginAction], action_id: str) -> PluginAction | None`

- [ ] **Step 1: Write failing tests.**
  - `test_kugi_matched`: entry `path=("&Vector","KUGI")`, `text="KUGI"` with names `{"kugi":"KUGI"}` gives id `"kugi:Vector/KUGI/KUGI"` and `menu_path == "Vector > KUGI > KUGI"`
  - `test_plugins_menu_and_nested`: entry `path=("&Plugins","&GeoCoding","Tools")`, `text="Reverse…"` with names `{"GeoCoding":"GeoCoding"}` gives id `"GeoCoding:Plugins/GeoCoding/Tools/Reverse"`
  - `test_unattributed_dropped`: entry `path=("Vector",)` (a top-level action) gives `[]`, and a submenu name that matches no plugin gives `[]`
  - `test_duplicate_plugin_names_fail_closed`: names `{"a":"Tools","b":"tools"}` with entry `path=("Vector","Tools")` gives `[]`
  - `test_clean_title`: `clean_title("&Save && Close...") == "Save & Close"`

- [ ] **Step 2: Run and confirm failure.** Run `python -m unittest tests.test_plugin_actions -v`. Expected: FAIL.

- [ ] **Step 3: Implement `core/plugin_actions.py`.** `collect_menu_entries` imports nothing from `qgis` at module top; it only calls methods on the objects it is given.

- [ ] **Step 4: Run and confirm pass.** Run `python -m unittest tests.test_plugin_actions -v`. Expected: all OK.

- [ ] **Step 5: Commit.** `git add core/plugin_actions.py tests/test_plugin_actions.py && git commit -m "feat: attribute plugin menu actions to plugins (fail closed)"`

---

### Task 6: Four MCP tools and lifecycle wiring

**Files:**
- Create: `tools/plugin_bridge_tools.py`
- Modify: `tools/__init__.py` (`build_default_registry(settings=None, plugin_hub=None)`, which calls `register_plugin_bridge_tools(reg, plugin_hub)` only when `plugin_hub` is not None)
- Modify: `plugin.py` (create the hub before the registry, set `self.api`, clean up in `unload`)
- Modify: `core/mcp_bridge.py` (`MCP_INSTRUCTIONS`, item 4 sentence and new item 10)

**Interfaces:**
- Consumes: `PluginHub` (Task 3), `PluginAccessStore`, `eligible_plugins`, `is_eligible`, `own_plugin_key` (Task 1), `collect_menu_entries`, `match_plugin_actions`, `find_action` (Task 5), `ToolSpec.approval_key` (Task 4), `BUILTIN_ADAPTERS` (Task 7. Until Task 7 lands, pass `{}`.)
- Produces: `register_plugin_bridge_tools(registry: ToolRegistry, hub: PluginHub) -> None`, and `QCopilotMcpPlugin.api` / `QCopilotMcpPlugin.plugin_hub`

Tool registration (all with `category="plugins"`):

| name | danger | extra | handler |
|---|---|---|---|
| `list_plugin_tools` | read | parameter `plugin` (string, optional) | `hub.list_tools(plugin)` |
| `call_plugin_tool` | write | `dynamic_danger=lambda a: hub.danger_for(a.get("tool"), a.get("arguments"))`, `approval_key=lambda a: f"call_plugin_tool:{a.get('tool')}"`; parameters `tool` (string, required), `arguments` (object) | `hub.call(tool, arguments or {})` |
| `list_plugin_actions` | read | none | actions of plugins where `access.allows_ui` holds, as `{"actions":[{"id","plugin","menu_path","tooltip","enabled"}], "hidden_plugins": N}` |
| `trigger_plugin_action` | read | `always_confirm=True`; parameter `id` (string, required) | re-resolve the action. If it is missing, disabled, or the plugin is not `allows_ui` → `UNKNOWN_TOOL`-style error with code `UNKNOWN_ACTION` and the same message for every case. Else `QTimer.singleShot(0, action.trigger)` and return `{"status":"opened","plugin":..., "menu_path":..., "instruction":"The plugin UI is open for the user. Q-Copilot cannot see or fill it; ask the user to continue there, then verify the result with the other tools."}` |

Wiring in `plugin.py.__init__`, before `build_default_registry`:
`self.plugin_access = PluginAccessStore(self.settings)`, then `self.plugin_hub = PluginHub(self.plugin_access, plugins_provider=lambda: dict(qgis.utils.plugins), adapters=BUILTIN_ADAPTERS, version_of=lambda p: str(qgis.utils.pluginMetadata(p, "version") or ""), eligible=<closure over is_eligible with the plugin's own dir, core dir, own_plugin_key()>)`, then `self.api = self.plugin_hub.api`, then `self.registry = build_default_registry(self.settings, plugin_hub=self.plugin_hub)`. In `unload()`: `self.plugin_hub.registry.clear()`.

`MCP_INSTRUCTIONS` item 10 (exact text): `10. Third-party QGIS plugins: call list_plugin_tools and use call_plugin_tool(tool, arguments). If a plugin has no tools, list_plugin_actions and trigger_plugin_action open its menu or dialog for the user, who continues there (always asks for approval, even in Ask mode). Plugins the user has not enabled are hidden: ask the user to enable them with the Plugins button in the Q-Copilot MCP panel.`

- [ ] **Step 1: Implement `tools/plugin_bridge_tools.py`, the `tools/__init__.py` change, and the `plugin.py` wiring as specified above.**
- [ ] **Step 2: Run the whole unit suite.** Run `python -m unittest discover -s tests -t . -v`. Expected: all OK. Then run `python -c "import ast,sys; [ast.parse(open(f,encoding='utf-8').read()) for f in sys.argv[1:]]" plugin.py tools/plugin_bridge_tools.py tools/__init__.py`. Expected: no output.
- [ ] **Step 3: Manual check in QGIS 3.44.** Reload Q-Copilot MCP with Plugin Reloader. Then, from Claude Code:
  - `list_plugin_tools` returns `plugins: []` and `hidden_plugins >= 1`
  - `call_plugin_tool(tool="kugi.search_catalog")` returns `UNKNOWN_TOOL`
  - `list_plugin_actions` returns `actions: []`
  - set KUGI to "ui" in a Python Console one-liner: `qgis.utils.plugins['q_copilot_mcp'].plugin_access.set_level('kugi','ui')`. Then `list_plugin_actions` lists `kugi:Vector/KUGI/KUGI`.
  - `trigger_plugin_action` shows the approval dialog even with Permission = Ask, and the KUGI dialog opens after Allow
- [ ] **Step 4: Commit.** `git add tools/plugin_bridge_tools.py tools/__init__.py plugin.py core/mcp_bridge.py && git commit -m "feat: list/call plugin tools and open plugin menus over MCP"`

---

### Task 7: Built-in KUGI adapter

**Files:**
- Create: `adapters/__init__.py` (`BUILTIN_ADAPTERS = {kugi.PLUGIN_ID: kugi}`)
- Create: `adapters/kugi.py`
- Modify: `plugin.py` (pass `BUILTIN_ADAPTERS` instead of `{}`)
- Test: `tests/test_kugi_adapter.py`

**Interfaces:**
- Consumes: `BoundPluginApi.register_tool` (Task 2), `resolve_qgis_layer` (`core/spatial_harness.py`), `resolve_in_connected_folders(path, require_write=True, settings=...)` (`core/connected_folders.py`)
- Produces:
  - `PLUGIN_ID = "kugi"`, `TESTED_VERSIONS = ("1.1.1",)`
  - `register(api: BoundPluginApi, package_name: str) -> None`. It imports `<pkg>.kugi_api`, `<pkg>.mapping`, `<pkg>.builder` and `<pkg>.validator` with `importlib.import_module`, checks that the attributes it uses exist (raising `ImportError` naming the missing one), then registers the six tools.
  - `set_settings(settings) -> None`: the module-level settings used by `export`. Set from `plugin.py`.
  - pure: `planned_output_files(folder: str, basename: str, formats: list[str], write_qml: bool) -> list[str]`
  - pure: `existing_outputs(paths: list[str], exists: Callable[[str], bool] = os.path.exists) -> list[str]`
  - pure: `export_danger(args: dict) -> str`: `"destructive"` if `args.get("overwrite") is True`, else `"write"`

Six tools (names, danger, and the KUGI calls follow spec §8.2):
- `search_catalog`: params `query` (string, required), `limit` (integer, 1–100, default 20). Matches `query` casefolded against code, type name, aliases and category from `kugi_api.index_features()`. If the index is empty, it falls back to `fetch_categories()` + `fetch_feature_types(cat.id)` for categories whose name contains the query. Returns `[{code, type_name, category, definition (≤200 chars)}]`.
- `get_schema`: `code` (string, required). Returns `{code, type_name, geometry, scale, attributes:[{name, value_type, definition, domain (first 30 pairs, plus domain_total)}]}`.
- `validate_layer`: `layer` (required), `code` (required), `shapefile_target` (boolean, default true). Uses `summarize(issues)` and groups issues by level, giving `{level, field, message, affected, sample_ids (≤20)}`.
- `standardize_layer` (write): `layer`, `code` (both required), `mapping` (object: `{field: {mode: source|constant|empty, source, constant}}`), `extras` (array of source column names), `shapefile_target` (boolean), `dry_run` (boolean, default false). Flow: `MappingState(schema, layer.fields())`, then `compute_fill_counts(layer)`, `auto_match()`, apply the `mapping` arg (`assign` / `set_constant` / `clear`), `add_extra` for each extra, `state.validate()`. For `dry_run`, return the mapping (per field: mode, source/constant, auto_matched flag) and the mapping issues. Otherwise `build_memory_layer(state, layer)`, then `QgsProject.instance().addMapLayer(result.layer)`, then QC with `validator.validate`. Return `{output_layer (name and id), messages, mapping_issues, qc_summary}`.
- `export` (`dynamic_danger=export_danger`): `layer`, `folder`, `basename` (all required), `formats` (array, enum `shp`/`gpkg`, default `["gpkg"]`), `write_qml` (default true), `overwrite` (default false). Resolve `folder` with `require_write=True` (→ `PATH_NOT_ALLOWED`). If `existing_outputs(planned_output_files(...))` is non-empty and `overwrite` is not True → `FILE_EXISTS` with `facts={"files": [...]}` and the suggestion `"Ask the user, then call again with overwrite=true, or choose another basename"`. Otherwise `write_outputs(...)`.
- `create_template` (write): `code` (required), `crs` (string, default the project CRS). Uses `build_empty_layer(MappingState(schema, QgsFields()), crs)`, then adds the layer to the project.

Every tool description for a tool that may fetch (`search_catalog`, `get_schema`, `validate_layer`, `standardize_layer`, `create_template`) ends with: `"First use of a feature code downloads it from the KUGI service; QGIS may pause for a few seconds."`

- [ ] **Step 1: Write failing tests (pure helpers only).**
  - `test_planned_files_shp_gpkg`: `planned_output_files("D:/o", "jalan", ["shp","gpkg"], True)` equals, in this order, the `.shp .shx .dbf .prj .cpg .qml .gpkg` files under `D:/o` (paths built with `os.path.join`)
  - `test_planned_files_no_qml`: `["gpkg"]` with `write_qml=False` gives only `.gpkg`
  - `test_existing_outputs_partial`: with `exists` true only for the `.qml`, the result is `[".../jalan.qml"]`
  - `test_export_danger`: `{"overwrite": True}` gives `"destructive"`. `{"overwrite": "true"}` and `{}` give `"write"`.
  - `test_register_fails_cleanly_without_package`: `register(fake_api, "no_such_pkg_xyz")` raises `ImportError`, and `fake_api` received no tools

- [ ] **Step 2: Run and confirm failure.** Run `python -m unittest tests.test_kugi_adapter -v`. Expected: FAIL.

- [ ] **Step 3: Implement `adapters/__init__.py` and `adapters/kugi.py`.** Wire them in `plugin.py`, and call `kugi.set_settings(self.settings)`.

- [ ] **Step 4: Run and confirm pass.** Run `python -m unittest discover -s tests -t . -v`. Expected: all OK.

- [ ] **Step 5: Manual check in QGIS 3.44 with KUGI 1.1.1.** Set KUGI to `tools` (the console one-liner from Task 6), reload Q-Copilot MCP, and load any line layer. Then, from Claude Code:
  - `list_plugin_tools` shows six `kugi.*` tools with source `built-in`
  - `kugi.search_catalog(query="jalan")` returns codes that include a `JALAN_LN` entry
  - `kugi.get_schema` for that code
  - `kugi.standardize_layer(dry_run=true)`, then for real: a new memory layer appears in the project
  - `kugi.validate_layer` on that layer
  - `kugi.export` to a Read & Write Connected Folder: works the first time, gives `FILE_EXISTS` the second time, and with `overwrite=true` and Permission = Careful a warning-icon approval dialog appears
- [ ] **Step 6: Commit.** `git add adapters/ tests/test_kugi_adapter.py plugin.py && git commit -m "feat: built-in KUGI adapter (catalog, schema, standardize, QC, export, template)"`

---

### Task 8: Plugins dialog and panel button

**Files:**
- Create: `ui/plugins_dialog.py`
- Modify: `ui/mcp_panel.py` (footer shortcuts tuple: insert `("puzzle", "Plugins — choose which plugins agents may open or call", self._ctl.open_plugins)` after the `database` entry)
- Modify: `ui/theme.py` (`make_vector_icon`: new kind `"puzzle"`, drawn with the same painter style as `"database"`)
- Modify: `plugin.py` (`open_plugins()` controller method, like `open_folders`)

**Interfaces:**
- Consumes: `eligible_plugins()`, `PluginAccessStore` (Task 1), `PluginHub.sync(force=True)`, `PluginHub.tool_count`, `PluginHub.status` (Task 3)
- Produces: `class PluginAccessDialog(QDialog)` with `__init__(self, access: PluginAccessStore, hub: PluginHub, log: Callable[[str], None], parent=None)`

Dialog (spec §6.2):
- Title `"Q-Copilot MCP — Plugin Access"`.
- Intro label: `"Choose what AI agents may do with each installed plugin. Off: hidden from agents. Open UI only: agents may open the plugin's menu or dialog for you, with your approval. Tools + Open UI: agents may also call the plugin's registered tools, under the Permission mode."`
- Table columns `Plugin` (`"<name> <version>"`), `Agent access` (a `QComboBox` with items `Off`/`Open UI only`/`Tools + Open UI` mapped to `off`/`ui`/`tools`), `Tools` (`"N (plugin)"`, `"N (built-in)"`, `"—"`, or the `status` text when it is set).
- Footer label `"New plugins always start as Off."` and a `Close` button.
- A change saves immediately through `access.set_level` and calls `log(f"Plugin access: {name} → {label}")`.

- [ ] **Step 1: Implement the dialog, icon, panel button and controller method.**
- [ ] **Step 2: Verify syntax and run tests.** Run `python -m unittest discover -s tests -t . -v`. Expected: all OK, and `ast.parse` of the touched files gives no output.
- [ ] **Step 3: Manual check in QGIS 3.44 (Qt5) and, if available, QGIS 4 (Qt6).**
  - the puzzle button shows next to the database button
  - the dialog lists KUGI and other user plugins, but not Q-Copilot MCP, Plugin Reloader, Processing or DB Manager
  - switching KUGI to `Off` makes `list_plugin_tools` hide it immediately, without restarting the server
  - the activity log shows the change
- [ ] **Step 4: Commit.** `git add ui/plugins_dialog.py ui/mcp_panel.py ui/theme.py plugin.py && git commit -m "feat: Plugins dialog for per-plugin agent access"`

---

### Task 9: Docs, version, release check

**Files:**
- Modify: `README.md` (new section "For plugin authors": the hook example from spec §5.1, push mode §5.2, the rules table §5.3, the three access levels §6.1, and an English note that registered tools still obey the Permission mode)
- Modify: `metadata.txt` (`version=2.6.0`, changelog entry with no bare `%`)

- [ ] **Step 1: Write the README section and bump the version and changelog.**
- [ ] **Step 2: Run the whole suite.** Run `python -m unittest discover -s tests -t . -v`. Expected: all OK.
- [ ] **Step 3: Scanner self-check (`qgis-plugin` skill).** Run Bandit and Flake8 over the plugin files, excluding `tests/` and `docs/`. Expected: no new findings compared with v2.5.4. Then build the ZIP outside the repo and confirm it contains no `tests/` or `docs/`.
- [ ] **Step 4: Commit.** `git add README.md metadata.txt && git commit -m "release: Q-Copilot MCP v2.6.0 (plugin tool registry and Plugin Access)"`
