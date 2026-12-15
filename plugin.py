# SPDX-License-Identifier: GPL-2.0-or-later
"""
QGIS Plugin Lifecycle for Q-Copilot MCP (`plugin.py`).

Q-Copilot MCP is a headless companion to the Q-Copilot chat plugin: it has no chat panel and no
LLM of its own. It exposes the Q-Copilot QGIS tool suite to external agents (Claude Code, Codex
CLI, Antigravity, ...) through a local Model Context Protocol server.

UI surface (QGIS 3.28 - 4.99, Qt5 & Qt6):
- Toolbar button: start/stop the MCP server (checked = running)
- Plugins > Q-Copilot MCP: MCP Server settings, Connected Folders, QGIS Browser Data Connections,
  Undo last agent change, About
"""

from __future__ import annotations

import logging
import os
from typing import Any

from qgis.PyQt.QtGui import QIcon

try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction

from .core.compat import exec_dialog, get_plugin_metadata
from .core.mcp_bridge import McpBridge
from .core.mcp_checkpoints import McpCheckpoints
from .core.mcp_server import McpHttpServer
from .core.settings import SettingsStore
from .tools import build_default_registry
from .ui.about_dialog import AboutDialog
from .ui.connections_dialog import BrowserConnectionsDialog
from .ui.folders_dialog import ConnectedFoldersDialog
from .ui.mcp_dialog import McpServerDialog
from .ui.theme import make_vector_icon

_LOG = logging.getLogger("q_copilot_mcp")


class QCopilotMcpPlugin:
    """Main QGIS plugin class instantiated by `classFactory(iface)` in `__init__.py`."""

    MENU_NAME = "&Q-Copilot MCP"
    TITLE = "Q-Copilot MCP"

    def __init__(self, iface: Any) -> None:
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.settings = SettingsStore()
        self.registry = build_default_registry(self.settings)
        self.checkpoints = McpCheckpoints(iface)

        self.toolbar = None
        self.actions: list[QAction] = []
        self.action_toggle: QAction | None = None
        self.action_undo: QAction | None = None
        self.mcp_bridge: McpBridge | None = None
        self.mcp_server: McpHttpServer | None = None
        self._mcp_error = ""

    # ------------------------------------------------------------------ GUI
    def _plugin_icon(self) -> QIcon:
        for candidate in ("icon_64.png", "logo.png"):
            p = os.path.join(self.plugin_dir, "icons", candidate)
            if os.path.isfile(p):
                return QIcon(p)
        return make_vector_icon("globe", "#14B8A6", 24)

    def _main_window(self) -> Any:
        return self.iface.mainWindow() if self.iface is not None else None

    def _add_action(self, icon: QIcon, text: str, slot: Any) -> QAction:
        act = QAction(icon, text, self._main_window())
        act.triggered.connect(slot)
        self.actions.append(act)
        return act

    def initGui(self) -> None:
        icon = self._plugin_icon()
        self.action_toggle = self._add_action(icon, "Q-Copilot MCP Server", self._on_toggle_server)
        self.action_toggle.setCheckable(True)
        self._add_action(make_vector_icon("shield", "#14B8A6", 18), "Connect AI Agents (Antigravity / Claude Code / Codex)...", self._open_mcp)
        self._add_action(make_vector_icon("folder", "#14B8A6", 18), "Connected Folders...", self._open_folders)
        self._add_action(make_vector_icon("database", "#14B8A6", 18), "QGIS Browser Data Connections...", self._open_connections)
        self.action_undo = self._add_action(make_vector_icon("undo", "#14B8A6", 18), "Undo last agent change", self._undo_last)
        ver = get_plugin_metadata().get("version") or ""
        self._add_action(make_vector_icon("info", "#14B8A6", 18), f"About Q-Copilot MCP (v{ver})..." if ver else "About Q-Copilot MCP...", self._open_about)

        if self.iface is not None:
            self.toolbar = self.iface.addToolBar(self.TITLE)
            if self.toolbar is not None:
                self.toolbar.setObjectName("QCopilotMCPToolbar")
                self.toolbar.addAction(self.action_toggle)
            for act in self.actions:
                self.iface.addPluginToMenu(self.MENU_NAME, act)

        if self.settings.mcp_enabled:
            ok, msg = self._start_mcp()
            if not ok:
                self._push_message(msg, warning=True, with_button=True)
            elif not self.settings.mcp_onboarded:
                self.settings.mcp_onboarded = True
                self._push_message(
                    "Ready. Connect Antigravity, Claude Code or Codex to QGIS with one click.",
                    with_button=True,
                )
        self._sync_toggle()

    def unload(self) -> None:
        self._stop_mcp()
        if self.mcp_bridge is not None:
            self.mcp_bridge.shutdown()
            self.mcp_bridge.deleteLater()
            self.mcp_bridge = None
        if self.iface is not None:
            for act in self.actions:
                try:
                    self.iface.removePluginMenu(self.MENU_NAME, act)
                except Exception:
                    _LOG.debug("removePluginMenu failed", exc_info=True)
        if self.toolbar is not None:
            self.toolbar.deleteLater()
            self.toolbar = None
        self.actions.clear()
        self.checkpoints.cleanup()

    # ------------------------------------------------------------------ MCP server
    def _start_mcp(self) -> tuple[bool, str]:
        self._stop_mcp()
        if self.mcp_bridge is None:
            self.mcp_bridge = McpBridge(
                self.settings,
                self.registry,
                checkpoint_cb=self.checkpoints.capture,
                parent_window_provider=self._main_window,
            )
        port = self.settings.mcp_port
        server = McpHttpServer(self.mcp_bridge, port=port)
        try:
            server.start()
        except OSError as exc:
            self._mcp_error = (
                f"Port {port} is already in use (maybe another QGIS window runs Q-Copilot MCP). "
                "Open Plugins > Q-Copilot MCP > Connect AI Agents, choose another port and click Apply."
            )
            return False, self._mcp_error
        self.mcp_server = server
        self._mcp_error = ""
        return True, f"MCP server running at {server.url}"

    def _stop_mcp(self) -> None:
        server, self.mcp_server = self.mcp_server, None
        if server is not None:
            try:
                server.stop()
            except Exception:
                _LOG.debug("MCP server stop failed", exc_info=True)

    def mcp_status(self) -> dict[str, Any]:
        srv = self.mcp_server
        if srv is None or not srv.running:
            return {"running": False, "error": self._mcp_error}
        proto = srv.protocol
        return {
            "running": True,
            "url": srv.url,
            "sessions": proto.session_count,
            "clients": proto.client_names(),
            "calls": proto.calls_total,
            "last_call": proto.last_call,
            "tools": len(self.mcp_bridge.list_tools()) if self.mcp_bridge is not None else 0,
        }

    def apply_mcp(self, enabled: bool, port: int) -> tuple[bool, str]:
        self.settings.mcp_port = int(port)
        self.settings.mcp_enabled = bool(enabled)
        if not enabled:
            self._stop_mcp()
            self._mcp_error = ""
            result = (True, "MCP server stopped")
        else:
            result = self._start_mcp()
        self._sync_toggle()
        return result

    def _sync_toggle(self) -> None:
        if self.action_toggle is None:
            return
        running = self.mcp_server is not None and self.mcp_server.running
        self.action_toggle.setChecked(running)
        self.action_toggle.setToolTip(
            f"Q-Copilot MCP server: running at {self.mcp_server.url} (click to stop)" if running and self.mcp_server
            else "Q-Copilot MCP server: stopped (click to start)"
        )

    def _on_toggle_server(self, checked: bool) -> None:
        ok, msg = self.apply_mcp(bool(checked), self.settings.mcp_port)
        self._push_message(msg, warning=not ok)

    # ------------------------------------------------------------------ menu actions
    def _open_mcp(self) -> None:
        exec_dialog(McpServerDialog(self, self._main_window()))
        self._sync_toggle()

    def _open_folders(self) -> None:
        exec_dialog(ConnectedFoldersDialog(self.settings, self._main_window()))

    def _open_connections(self) -> None:
        exec_dialog(BrowserConnectionsDialog(self.settings, self._main_window()))

    def _undo_last(self) -> None:
        if self.checkpoints.count == 0:
            self._push_message("No agent changes to undo in this QGIS session.")
            return
        ok, msg = self.checkpoints.restore_latest()
        self._push_message(msg, warning=not ok)

    def _open_about(self) -> None:
        exec_dialog(AboutDialog(self._main_window()))

    def _push_message(self, text: str, warning: bool = False, with_button: bool = False) -> None:
        if self.iface is None:
            return
        try:
            bar = self.iface.messageBar()
            if not with_button:
                (bar.pushWarning if warning else bar.pushInfo)(self.TITLE, text)
                return
            from qgis.core import Qgis
            from qgis.PyQt.QtWidgets import QPushButton

            from .core.compat import qt_enum

            item = bar.createMessage(self.TITLE, text)
            btn = QPushButton("Connect AI agents…" if not warning else "Open MCP settings…", item)
            btn.clicked.connect(self._open_mcp)
            item.layout().addWidget(btn)
            level = qt_enum(Qgis, "MessageLevel.Warning" if warning else "MessageLevel.Info", "Warning" if warning else "Info")
            bar.pushWidget(item, level, 0)
        except Exception:
            _LOG.debug("messageBar unavailable: %s", text)
