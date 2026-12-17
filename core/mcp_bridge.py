# SPDX-License-Identifier: GPL-2.0-or-later
"""
Main-Thread QGIS Backend for the Local MCP Server (`core/mcp_bridge.py`).

`McpHttpServer` (core/mcp_server.py) answers requests on background threads. Every QGIS /
Qt access must happen on the main GUI thread, so `McpBridge` marshals work there through a
queued Qt signal and hands the result back with a `threading.Event` - the same pattern the
original Q-Copilot chat session uses for its own tool calls.

Per tool call:
1. (main)   permission mode + spatial pre-flight harness + approval dialog
2. (worker) optional pure-Python network prefetch (geocode, OSM, STAC, catalogs)
3. (main)   `ToolRegistry.execute` + post-execution digest
Results are converted into MCP `content` blocks (JSON text plus extracted PNG/JPEG images).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Callable

from qgis.PyQt.QtCore import QObject, Qt, pyqtSignal

from .compat import capture_qgis_net_config, exec_dialog, get_plugin_metadata, is_main_qt_thread, qt_enum, set_active_cancel_event
from .output_guard import humanize_tool_call
from .redaction import scrub_payload
from .settings import SettingsStore
from .spatial_harness import build_post_execution_digest, preflight_check_tool_call
from .tool_registry import ToolRegistry, ToolSpec, sanitize_schema, tool_error

_LOG = logging.getLogger("q_copilot_mcp")
LOG_TAG = "Q-Copilot MCP"

# Tools that only make sense inside the built-in chat UI.
HIDDEN_FROM_MCP = frozenset({"ask_user"})
PREFETCH_TOOLS = frozenset({"geocode", "reverse_geocode", "fetch_osm_overpass", "search_stac_catalog", "connection_inspect_catalog", "load_open_dataset"})
OPEN_WORLD_TOOLS = PREFETCH_TOOLS | {"add_basemap_xyz", "connection_query_or_write", "connection_load_to_canvas"}
CALL_TIMEOUT_SEC = 600.0
MAX_TEXT_CHARS = 200_000
_DATA_IMAGE_RE = re.compile(r"^data:image/(png|jpeg|jpg|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
_RAW_IMG_PREFIXES = ("iVBORw0KGgo", "/9j/4AAQ", "UklGR")

MCP_INSTRUCTIONS = """Q-Copilot MCP operates the user's running QGIS desktop session (live project, layers, map canvas, Processing, layouts, connected folders and QGIS Browser connections).
1. Start with `get_project_context`, then `get_layer_info` for the layers involved (geometry, CRS, extent, feature count, fields). When the user refers to "this layer", "the selected features", "here" or what is on screen, call `get_user_context` (active layer, selection, Map Canvas view). Ground every statement in tool results.
2. Never run metric buffer/distance/area on a geographic CRS (EPSG:4326): reproject to a local UTM / equal-area CRS first (`prepare_clean_layer` or `run_processing`). The server's spatial pre-flight harness may reject or auto-heal unsafe calls; read its `_error`, `suggestion` and `_auto_healed` fields and adapt.
3. Prefer the structured tools (`run_processing`, `manage_layer_tree`, `set_layer_style`, `spatial_aggregate_smart`, GeoQC, cartography, layout, export tools, `identify_at_point`, `measure`, `set_raster_style`, `manage_layer_style`). For open data (boundaries, DEM, land cover, population, earthquakes, weather, BIG Indonesia) call `open_data_catalog` then `load_open_dataset`, and cite the returned attribution. Use `run_pyqgis` only when no dedicated tool exists. Use `list_algorithms` / `get_algorithm_help` before unfamiliar Processing algorithms.
4. Write/destructive tools may open an approval dialog inside QGIS: the user must click Allow there. `USER_DENIED` means stop and ask the user; `READ_ONLY_MODE` means the server is in Ask (read-only) mode. The Permission setting in the Q-Copilot MCP panel decides this: Ask = read-only, Careful = approve each change, Autopilot = no questions. `run_pyqgis` never runs code itself: it opens the code in the QGIS Python Console editor for the user to review and run, so ask the user to click Run Script and verify the result with the other tools before relying on it. Opening a plugin's menu or dialog (trigger_plugin_action) always asks the user for approval, even in Ask mode.
5. Editing works like a person in QGIS: `edit_features`, `calculate_field` (Field Calculator) and `manage_fields` put changes in the layer's edit buffer (Toggle Editing ON) so the user can review them in the Attribute Table and undo with Ctrl+Z. Keep commit=false unless the user asked to save; then use `manage_layer_editing(action='save')`. Saved data edits cannot be undone, so confirm with the user before saving or deleting. `open_project` / `new_project` refuse to drop unsaved work: ask the user before passing discard_unsaved_changes=true.
6. Workspace file tools only reach folders the user connected (Read-Only or Read & Write); database/OGC tools only reach QGIS Browser connections the user marked Active. If a tool says none are active, ask the user to enable one with the Folders / Data Connections buttons in the Q-Copilot MCP panel.
7. After styling or layout changes, verify with `audit_cartography_and_quality` or `render_map` (returns a PNG image).
8. GeoQC: decide by the audit `verdict` (PASS/FAIL), never by `quality_score` alone (one serious error in a large layer barely lowers the score). An enclosed gap may be a real polygon that was simply not loaded (outside the selected area or filtered out); check before calling it an error. Prefer `geoqc_repair_safely` mode 'safe' or 'intrinsic'; use 'coverage' only when the user wants overlaps/gaps fixed, keep the default thresholds unless the user asks, and report `flagged_for_human_review` items to the user.
9. Never guess administrative/place names from raw coordinates or tile codes; only report names present in attributes, file names, user text, or returned by `reverse_geocode`.
10. Third-party QGIS plugins: call list_plugin_tools and use call_plugin_tool(tool, arguments). If a plugin has no tools, list_plugin_actions and trigger_plugin_action open its menu or dialog for the user, who continues there (always asks for approval, even in Ask mode). Plugins the user has not enabled are hidden: ask the user to enable them with the Plugins button in the Q-Copilot MCP panel."""


def _queued_connection() -> Any:
    return qt_enum(Qt, "ConnectionType.QueuedConnection", "QueuedConnection")


def _message_log(text: str, level: str = "info") -> None:
    try:
        from qgis.core import Qgis, QgsMessageLog

        lvl = {
            "info": qt_enum(Qgis, "MessageLevel.Info", "Info"),
            "warning": qt_enum(Qgis, "MessageLevel.Warning", "Warning"),
            "critical": qt_enum(Qgis, "MessageLevel.Critical", "Critical"),
        }.get(level)
        QgsMessageLog.logMessage(text, LOG_TAG, lvl)
    except Exception:
        _LOG.debug("QgsMessageLog unavailable: %s", text)


class _Job:
    __slots__ = ("fn", "event", "result", "error")

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None


class McpBridge(QObject):
    """Implements the `McpBackend` protocol expected by `McpHttpServer`."""

    _job_posted = pyqtSignal(object)
    activity = pyqtSignal(str)  # human-readable activity line for the UI

    def __init__(
        self,
        settings: SettingsStore,
        registry: ToolRegistry,
        *,
        parent_window_provider: Callable[[], Any] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._registry = registry
        self._parent_window_provider = parent_window_provider or (lambda: None)
        self._call_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._approved: dict[str, set[str]] = {}
        self._closed = False
        self._job_posted.connect(self._run_job, _queued_connection())

        meta = get_plugin_metadata()
        self._server_info = {
            "name": "q-copilot-mcp",
            "title": "Q-Copilot MCP (QGIS)",
            "version": str(meta.get("version") or "0"),
        }
        self._tools = self._build_tool_list()

    # ------------------------------------------------------------------ main-thread marshalling
    def _run_job(self, job: object) -> None:
        if not isinstance(job, _Job):
            return
        try:
            job.result = job.fn()
        except BaseException as exc:  # noqa: BLE001 - must always release the waiter
            job.error = exc
        finally:
            job.event.set()

    def shutdown(self) -> None:
        """Stops accepting work; pending HTTP waiters time out harmlessly."""
        self._closed = True
        try:
            self._job_posted.disconnect(self._run_job)
        except (TypeError, RuntimeError):
            _LOG.debug("MCP bridge already disconnected")

    def run_on_main(self, fn: Callable[[], Any], timeout: float = CALL_TIMEOUT_SEC) -> Any:
        if self._closed:
            raise TimeoutError("Q-Copilot MCP is shutting down")
        if is_main_qt_thread():
            return fn()
        job = _Job(fn)
        self._job_posted.emit(job)
        if not job.event.wait(timeout):
            raise TimeoutError(f"QGIS did not respond within {int(timeout)} s")
        if job.error is not None:
            raise job.error
        return job.result

    # ------------------------------------------------------------------ McpBackend
    def server_info(self) -> dict[str, Any]:
        return dict(self._server_info)

    def instructions(self) -> str:
        return MCP_INSTRUCTIONS

    def list_tools(self) -> list[dict[str, Any]]:
        return [dict(t) for t in self._tools]

    def session_closed(self, session_id: str) -> None:
        with self._state_lock:
            self._approved.pop(session_id, None)

    def call_tool(self, session_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        spec = self._registry.get_tool(name)
        if spec is None or name in HIDDEN_FROM_MCP:
            return _to_mcp_result(tool_error(f"Unknown tool '{name}'. Call tools/list for valid names.", code="UNKNOWN_TOOL"))
        # Internal control keys (`_prefetched`, `_capture_checkpoint`, ...) are never accepted from clients.
        args = {k: v for k, v in (arguments or {}).items() if not str(k).startswith("_")}

        with self._call_lock:  # QGIS work is serialized: one MCP tool at a time
            try:
                prep = self.run_on_main(lambda: self._prepare_on_main(session_id, spec, args))
            except TimeoutError as exc:
                return _to_mcp_result(tool_error(f"{exc} (is an approval dialog still open in QGIS?)", code="QGIS_TIMEOUT"))
            if prep.get("_error"):
                return _to_mcp_result(prep)

            call_args: dict[str, Any] = prep["args"]
            if name in PREFETCH_TOOLS:
                pre = self._prefetch(name, call_args, prep.get("net_config") or {})
                if pre is not None:
                    call_args["_prefetched"] = pre

            cancel_ev = threading.Event()
            try:
                res = self.run_on_main(lambda: self._execute_on_main(name, call_args, cancel_ev))
            except TimeoutError as exc:
                cancel_ev.set()
                return _to_mcp_result(tool_error(str(exc), code="QGIS_TIMEOUT"))

        if isinstance(res, dict) and prep.get("auto_healed"):
            res["_auto_healed"] = prep["auto_healed"]
        return _to_mcp_result(res)

    # ------------------------------------------------------------------ steps
    def _prepare_on_main(self, session_id: str, spec: ToolSpec, args: dict[str, Any]) -> dict[str, Any]:
        name = spec.name
        mode = self._settings.permission_mode
        danger = spec.effective_danger(args)

        if mode == "ask" and danger != "read":
            self._log(f"Refused {name} (server is in Ask / read-only mode)", "warning")
            return tool_error(
                f"Tool `{name}` changes data, but Q-Copilot MCP is in Ask (read-only) mode.",
                code="READ_ONLY_MODE",
                suggestion="Ask the user to change Permission in the Q-Copilot MCP panel to Careful or Autopilot.",
            )

        err = spec.run_precheck(args)
        if err is not None:
            return err

        if name == "load_open_dataset":  # area (layer / map view) and output folder need QGIS objects: resolve here
            from ..tools.open_datasets import resolve_open_dataset_on_main

            resolve_open_dataset_on_main(args, self._settings)

        try:
            pf = preflight_check_tool_call(name, args)  # may auto-heal `args` in place
        except Exception as exc:
            pf = {"ok": True, "auto_healed": [], "_pf_note": str(exc)}
        if not pf.get("ok", True):
            self._log(f"Pre-flight blocked {name}: {pf.get('error')}", "warning")
            return {
                "_error": pf.get("error") or "Spatial pre-flight check failed",
                "code": pf.get("code", "SPATIAL_PREFLIGHT_COACH"),
                "suggestion": pf.get("suggestion", ""),
                "facts": pf.get("facts", {}),
            }

        with self._state_lock:
            approved = self._approved.setdefault(session_id, set())
        key = spec.approval_name(args)  # None: broken approval key, never session-approvable
        if needs_user_approval(danger, mode, key, spec.always_confirm, approved):
            decision = self._ask_approval(name, args, danger,
                                          allow_session=not spec.always_confirm and key is not None)
            if decision == "allow_session":
                if key is not None:
                    with self._state_lock:
                        approved.add(key)
            elif decision != "allow_once":
                self._log(f"User denied {name}", "warning")
                return tool_error(
                    f"The user declined `{name}` in QGIS.",
                    code="USER_DENIED",
                    suggestion="Do not retry automatically; ask the user how to proceed.",
                )

        out: dict[str, Any] = {"args": args, "auto_healed": pf.get("auto_healed") or []}
        if name in PREFETCH_TOOLS:
            out["net_config"] = capture_qgis_net_config()
        return out

    def _execute_on_main(self, name: str, args: dict[str, Any], cancel_ev: threading.Event) -> dict[str, Any]:
        self._log(f"▶ {humanize_tool_call(name, args, lang='en')}")
        t0 = time.monotonic()
        set_active_cancel_event(cancel_ev)
        try:
            res = self._registry.execute(name, args)
        except Exception as exc:
            res = {"_error": f"{type(exc).__name__}: {exc}", "code": "EXECUTION_EXCEPTION"}
        finally:
            set_active_cancel_event(None)
        try:
            digest = build_post_execution_digest(name, args, res)
            if digest and isinstance(res, dict):
                res["_digest"] = digest
        except Exception:
            _LOG.debug("Post-execution digest skipped for %s", name, exc_info=True)
        ok = not (isinstance(res, dict) and res.get("_error"))
        self._log(f"{'✓' if ok else '✗'} {name} · {time.monotonic() - t0:.1f} s", "info" if ok else "warning")
        return res

    def _prefetch(self, name: str, args: dict[str, Any], net_config: dict[str, Any]) -> dict[str, Any] | None:
        try:
            if name == "connection_inspect_catalog":
                from ..tools.browser_connection_tools import prefetch_connection_catalog

                return prefetch_connection_catalog(args, self._settings, net_config=net_config)
            if name == "load_open_dataset":
                from ..tools.open_datasets import prefetch_open_dataset

                return prefetch_open_dataset(args, net_config=net_config)
            from ..tools.open_geodata_tools import prefetch_open_geodata

            return prefetch_open_geodata(name, args, net_config=net_config)
        except Exception as exc:
            _LOG.debug("MCP prefetch skipped for %s: %s", name, exc)
            return None

    def _ask_approval(self, name: str, args: dict[str, Any], danger: str, *, allow_session: bool = True) -> str:
        from qgis.PyQt.QtWidgets import QMessageBox

        parent = None
        try:
            parent = self._parent_window_provider()
        except Exception:
            parent = None
        box = QMessageBox(parent)
        box.setWindowTitle("Q-Copilot MCP — External agent request")
        warn_icon = qt_enum(QMessageBox, "Icon.Warning", "Warning")
        info_icon = qt_enum(QMessageBox, "Icon.Question", "Question")
        box.setIcon(warn_icon if danger == "destructive" else info_icon)
        box.setText(
            f"An external MCP agent wants to run <b>{name}</b> ({danger}).<br><br>"
            f"{_html_escape(humanize_tool_call(name, args, lang='en'))}"
            + (f"<br><br><b>Purpose:</b> {_html_escape(str(args.get('purpose') or ''))}"
               f"<pre style='font-size:11px;'>{_html_escape(str(args.get('code') or '')[:2500])}</pre>"
               if name == "run_pyqgis" else "")
        )
        box.setDetailedText(json.dumps(scrub_payload(args), ensure_ascii=False, indent=2, default=str)[:8000])
        accept_role = qt_enum(QMessageBox, "ButtonRole.AcceptRole", "AcceptRole")
        reject_role = qt_enum(QMessageBox, "ButtonRole.RejectRole", "RejectRole")
        btn_once = box.addButton("Allow once", accept_role)
        btn_session = box.addButton("Allow for this session", accept_role) if allow_session else None
        btn_deny = box.addButton("Deny", reject_role)
        box.setDefaultButton(btn_deny)
        box.setEscapeButton(btn_deny)
        if parent is not None:
            try:
                parent.raise_()
                parent.activateWindow()
            except Exception:
                _LOG.debug("Could not raise QGIS window")
        exec_dialog(box)
        clicked = box.clickedButton()
        if clicked is btn_once:
            return "allow_once"
        if clicked is btn_session:
            return "allow_session"
        return "deny"

    def _log(self, text: str, level: str = "info") -> None:
        _message_log(text, level)
        try:
            self.activity.emit(text)
        except Exception:
            _LOG.debug("activity signal skipped")

    # ------------------------------------------------------------------ tool catalogue
    def _build_tool_list(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        for name in self._registry.tool_names:
            if name in HIDDEN_FROM_MCP or name.startswith("_"):
                continue
            spec = self._registry.get_tool(name)
            if spec is None:
                continue
            schema = sanitize_schema(spec.parameters if isinstance(spec.parameters, dict) else {}, provider_kind="openai")
            schema["type"] = "object"
            schema.setdefault("properties", {})
            read_only = spec.danger == "read" and spec.dynamic_danger is None and not spec.always_confirm
            desc = spec.description
            if not read_only:
                desc += f" [{spec.danger}: may require user approval inside QGIS]"
            tools.append({
                "name": name,
                "title": name.replace("_", " ").capitalize(),
                "description": desc,
                "inputSchema": schema,
                "annotations": {
                    "readOnlyHint": read_only,
                    "destructiveHint": spec.danger == "destructive",
                    "idempotentHint": read_only,
                    "openWorldHint": name in OPEN_WORLD_TOOLS,
                },
            })
        return tools


def needs_user_approval(
    danger: str,
    mode: str,
    tool_name: str | None,
    always_confirm: bool,
    session_approved: set[str] | frozenset[str],
) -> bool:
    """`tool_name` None (no usable approval key) is never found in the session set."""
    if always_confirm:
        return tool_name is None or tool_name not in session_approved
    if danger == "read" or mode == "autopilot":
        return False
    return tool_name is None or tool_name not in session_approved


def extract_images(value: Any, images_out: list[str], max_images: int = 3) -> Any:
    """Replaces base64 images inside a payload with placeholders and collects them as data URIs."""
    if isinstance(value, str):
        s = value.strip()
        if len(s) > 256:
            if _DATA_IMAGE_RE.match(s):
                if len(images_out) < max_images:
                    images_out.append("".join(s.split()))
                return f"[Image extracted ({len(s)} base64 chars)]"
            if s.startswith(_RAW_IMG_PREFIXES) and len(s) > 600:
                mime = "image/png" if s.startswith("iVBOR") else ("image/jpeg" if s.startswith("/9j/") else "image/webp")
                if len(images_out) < max_images:
                    images_out.append(f"data:{mime};base64,{''.join(s.split())}")
                return f"[Image extracted ({len(s)} base64 chars)]"
        return value
    if isinstance(value, dict):
        return {k: extract_images(v, images_out, max_images) for k, v in value.items()}
    if isinstance(value, list):
        return [extract_images(v, images_out, max_images) for v in value]
    return value


def _html_escape(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _to_mcp_result(payload: Any) -> dict[str, Any]:
    """Converts a tool payload into an MCP `CallToolResult`."""
    images: list[str] = []
    clean = extract_images(scrub_payload(payload), images)
    is_error = isinstance(clean, dict) and bool(clean.get("_error"))
    text = json.dumps(clean, ensure_ascii=False, default=str)
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS] + f'... [truncated {len(text) - MAX_TEXT_CHARS} chars; request fewer features/fields]'
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for uri in images:
        head, _, data = uri.partition(",")
        mime = head[5:].split(";", 1)[0] if head.startswith("data:") else "image/png"
        if data:
            content.append({"type": "image", "data": data, "mimeType": mime})
    return {"content": content, "isError": is_error}
