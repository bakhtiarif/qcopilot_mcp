# SPDX-License-Identifier: GPL-2.0-or-later
"""
Clean-Room QGIS Plugin Lifecycle Controller & Locator Bar Filter (`plugin.py`).

Integrates `Q-Copilot MCP` into QGIS 3.28 - 4.99 (PyQt5 & PyQt6) across Windows 10/11, macOS, and Linux:
- Dockable panel (`QCopilotDock`) docked to the right area by default
- Toolbar (`QCopilotToolbar`), Plugins menu (`Q-Copilot MCP`), and shortcut (`Ctrl+Shift+G`)
- QGIS Locator filter (`geo <prompt>`) to trigger spatial commands directly from `Ctrl+K`
- Optional local MCP server (`core/mcp_server.py` + `core/mcp_bridge.py`) for external agents
"""

from __future__ import annotations

import logging

import os
from typing import Any

from qgis.core import QgsLocatorFilter, QgsLocatorResult
from qgis.PyQt.QtCore import QTimer, Qt
from qgis.PyQt.QtGui import QIcon, QKeySequence
try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction

from .core.compat import exec_dialog, get_plugin_metadata, qt_enum
from .core.mcp_bridge import McpBridge
from .core.mcp_server import McpHttpServer
from .core.settings import SettingsStore
from .tools import build_default_registry
from .ui.about_dialog import AboutDialog
from .ui.dock_panel import QCopilotDock
from .ui.mcp_dialog import McpServerDialog
from .ui.theme import make_vector_icon


class QCopilotLocatorFilter(QgsLocatorFilter):
    """Lets users run `geo <spatial prompt>` directly from the QGIS Locator Bar (`Ctrl+K`)."""

    def __init__(self, on_trigger_prompt, parent=None) -> None:
        super().__init__(parent)
        self._on_trigger_prompt = on_trigger_prompt

    def name(self) -> str:
        return "q_copilot_mcp_prompt"

    def displayName(self) -> str:
        return "Q-Copilot MCP Spatial AI (geo <prompt>)"

    def prefix(self) -> str:
        return "geo"

    def clone(self) -> QCopilotLocatorFilter:
        return QCopilotLocatorFilter(self._on_trigger_prompt)

    def fetchResults(self, string: str, context: Any, feedback: Any) -> None:
        q = str(string or "").strip()
        if not q or (feedback is not None and feedback.isCanceled()):
            return
        res = QgsLocatorResult()
        res.filter = self
        res.displayString = f"Ask Q-Copilot MCP: {q}"
        try:
            res.setUserData(q)
        except AttributeError:
            res.userData = q
        self.resultFetched.emit(res)

    def triggerResult(self, result: QgsLocatorResult) -> None:
        try:
            prompt = result.userData() if callable(getattr(result, "userData", None)) else result.userData
        except Exception:
            prompt = str(result.displayString or "").replace("Ask Q-Copilot MCP: ", "", 1)
        if prompt:
            QTimer.singleShot(0, lambda p=str(prompt): self._on_trigger_prompt(p))


class QCopilotPlugin:
    """Main QGIS Plugin class instantiated by `classFactory(iface)` in `__init__.py`."""

    MENU_NAME = "&Q-Copilot MCP"

    def __init__(self, iface: Any) -> None:
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.settings = SettingsStore()
        self.registry = build_default_registry(self.settings)

        self.dock: QCopilotDock | None = None
        self.toolbar = None
        self.action_toggle: QAction | None = None
        self.action_folders: QAction | None = None
        self.action_data: QAction | None = None
        self.action_profiles: QAction | None = None
        self.action_about: QAction | None = None
        self.action_mcp: QAction | None = None
        self.mcp_bridge: McpBridge | None = None
        self.mcp_server: McpHttpServer | None = None
        self._mcp_error: str = ""
        self.locator_filter: QCopilotLocatorFilter | None = None

    def _plugin_icon(self) -> QIcon:
        for candidate in ("icon_64.png", "logo.png"):
            p = os.path.join(self.plugin_dir, "icons", candidate)
            if os.path.isfile(p):
                return QIcon(p)
        return make_vector_icon("globe", "#14B8A6", 24)

    def initGui(self) -> None:
        main_win = self.iface.mainWindow() if self.iface is not None else None
        icon = self._plugin_icon()

        self.action_toggle = QAction(icon, "Q-Copilot MCP Panel", main_win)
        self.action_toggle.setCheckable(True)
        self.action_toggle.setShortcut(QKeySequence("Ctrl+Shift+G"))
        self.action_toggle.setToolTip("Toggle Q-Copilot MCP Spatial AI Panel (Ctrl+Shift+G)")
        self.action_toggle.triggered.connect(self.toggle_dock)

        self.action_folders = QAction(make_vector_icon("folder", "#14B8A6", 18), "Connected Folders...", main_win)
        self.action_folders.triggered.connect(self._open_folders)

        self.action_data = QAction(make_vector_icon("database", "#14B8A6", 18), "QGIS Browser Data Connections...", main_win)
        self.action_data.triggered.connect(self._open_connections)

        self.action_profiles = QAction(make_vector_icon("shield", "#14B8A6", 18), "AI Provider Profiles...", main_win)
        self.action_profiles.triggered.connect(self._open_profiles)

        ver = get_plugin_metadata().get("version") or ""
        about_label = f"About Q-Copilot MCP (v{ver})..." if ver else "About Q-Copilot MCP..."
        self.action_about = QAction(make_vector_icon("info", "#14B8A6", 18), about_label, main_win)
        self.action_about.triggered.connect(self._open_about)

        self.action_mcp = QAction(make_vector_icon("database", "#14B8A6", 18), "MCP Server (Claude Code / Codex / Antigravity)...", main_win)
        self.action_mcp.triggered.connect(self._open_mcp)

        if self.iface is not None:
            self.toolbar = self.iface.addToolBar("Q-Copilot MCP")
            if self.toolbar is not None:
                self.toolbar.setObjectName("QCopilotMCPToolbar")
                self.toolbar.addAction(self.action_toggle)

            for act in (self.action_toggle, self.action_folders, self.action_data, self.action_profiles, self.action_mcp, self.action_about):
                self.iface.addPluginToMenu(self.MENU_NAME, act)

            # Create and dock panel on the right side
            self._ensure_dock(visible=True)

            # Register QGIS Locator filter (`geo <prompt>`) — parent MUST be None because QgsLocator owns & deletes it
            if hasattr(self.iface, "registerLocatorFilter"):
                try:
                    self.locator_filter = QCopilotLocatorFilter(self._run_locator_prompt)
                    self.iface.registerLocatorFilter(self.locator_filter)
                except Exception:
                    self.locator_filter = None

        if self.settings.mcp_enabled:
            ok, msg = self._start_mcp()
            if not ok and self.iface is not None:
                try:
                    self.iface.messageBar().pushWarning("Q-Copilot MCP", msg)
                except Exception:
                    logging.getLogger("q_copilot_mcp").debug("messageBar unavailable: %s", msg)

    def _ensure_dock(self, visible: bool = True) -> QCopilotDock:
        if self.dock is None:
            main_win = self.iface.mainWindow() if self.iface is not None else None
            self.dock = QCopilotDock(self.iface, self.settings, self.registry, main_win)
            self.dock.visibilityChanged.connect(self._sync_toggle_action)
            right_area = qt_enum(Qt, "DockWidgetArea.RightDockWidgetArea", "RightDockWidgetArea")
            if self.iface is not None and hasattr(self.iface, "addTabifiedDockWidget") and right_area is not None:
                self.iface.addTabifiedDockWidget(right_area, self.dock, raiseTab=visible)
            elif main_win is not None and right_area is not None:
                main_win.addDockWidget(right_area, self.dock)
        if visible:
            self.dock.show()
            self.dock.raise_()
        return self.dock

    def _sync_toggle_action(self, visible: bool) -> None:
        if self.action_toggle is not None:
            self.action_toggle.setChecked(bool(visible))

    def toggle_dock(self) -> None:
        if self.dock is None or not self.dock.isVisible():
            self._ensure_dock(visible=True)
        else:
            self.dock.hide()

    def _open_folders(self) -> None:
        dock = self._ensure_dock(visible=True)
        dock.open_folders_dialog()

    def _open_connections(self) -> None:
        dock = self._ensure_dock(visible=True)
        dock.open_connections_dialog()

    def _open_profiles(self) -> None:
        dock = self._ensure_dock(visible=True)
        dock._provider_bar.open_profiles_dialog()

    def _open_about(self) -> None:
        main_win = self.iface.mainWindow() if self.iface is not None else None
        dlg = AboutDialog(main_win)
        exec_dialog(dlg)

    # ------------------------------------------------------------------ MCP server
    def _checkpoint_for_mcp(self, label: str) -> None:
        dock = self._ensure_dock(visible=False)
        dock._capture_auto_checkpoint(label)

    def _main_window(self) -> Any:
        return self.iface.mainWindow() if self.iface is not None else None

    def _start_mcp(self) -> tuple[bool, str]:
        self._stop_mcp()
        if self.mcp_bridge is None:
            self.mcp_bridge = McpBridge(
                self.settings,
                self.registry,
                checkpoint_cb=self._checkpoint_for_mcp,
                parent_window_provider=self._main_window,
            )
        port = self.settings.mcp_port
        server = McpHttpServer(self.mcp_bridge, token=self.settings.mcp_token, port=port)
        try:
            server.start()
        except OSError as exc:
            self._mcp_error = f"Could not listen on 127.0.0.1:{port} ({exc}). Choose another port."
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
                logging.getLogger("q_copilot_mcp").debug("MCP server stop failed", exc_info=True)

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
            return True, "MCP server stopped"
        return self._start_mcp()

    def _open_mcp(self) -> None:
        dlg = McpServerDialog(self, self._main_window())
        exec_dialog(dlg)

    def _run_locator_prompt(self, prompt: str) -> None:
        dock = self._ensure_dock(visible=True)
        dock.submit_external_prompt(prompt)

    def unload(self) -> None:
        self._stop_mcp()
        if self.mcp_bridge is not None:
            self.mcp_bridge.shutdown()
            self.mcp_bridge.deleteLater()
            self.mcp_bridge = None

        if self.locator_filter is not None and self.iface is not None and hasattr(self.iface, "deregisterLocatorFilter"):
            try:
                self.iface.deregisterLocatorFilter(self.locator_filter)
            except Exception:
                logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 183)
            self.locator_filter = None

        if self.dock is not None:
            try:
                self.dock.shutdown_dock()
            except Exception:
                logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 190)
            if self.iface is not None:
                try:
                    self.iface.removeDockWidget(self.dock)
                except Exception:
                    logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 195)
            self.dock.deleteLater()
            self.dock = None

        if self.iface is not None:
            for act in (self.action_toggle, self.action_folders, self.action_data, self.action_profiles, self.action_mcp, self.action_about):
                if act is not None:
                    try:
                        self.iface.removePluginMenu(self.MENU_NAME, act)
                    except Exception:
                        logging.getLogger("q_copilot_mcp").debug("Handled non-fatal fallback in %s:%d", __name__, 205)

        if self.toolbar is not None:
            self.toolbar.deleteLater()
            self.toolbar = None
