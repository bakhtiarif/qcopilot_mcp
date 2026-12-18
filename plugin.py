# SPDX-License-Identifier: GPL-2.0-or-later
"""
QGIS Plugin Lifecycle for Q-Copilot MCP (`plugin.py`).

Q-Copilot MCP is a headless companion to the Q-Copilot chat plugin: it has no chat and no LLM of
its own. It exposes the Q-Copilot QGIS tool suite to external agents (Antigravity, Claude Code,
...) through a local Model Context Protocol server.

UI surface (QGIS 3.28 - 4.99, Qt5 & Qt6):
- Toolbar icon: shows / hides the Q-Copilot MCP dock (checked = dock visible)
- Dock (under the Layers panel by default): server ON/OFF switch, connected agents, permission
  mode, activity log, shortcuts to folders / data connections / settings / about
- Plugins > Q-Copilot MCP: the same panel toggle, settings and about
"""

from __future__ import annotations

import logging
import os
from typing import Any

import qgis.utils
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QIcon

try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction

from .adapters import BUILTIN_ADAPTERS, kugi as kugi_adapter
from .core.compat import exec_dialog, get_plugin_metadata, qt_enum
from .core.mcp_bridge import McpBridge
from .core.mcp_server import McpHttpServer
from .core.plugin_access import PluginAccessStore, eligible_plugins
from .core.plugin_hub import PluginHub
from .core.settings import SettingsStore, describe_legacy_offer
from .tools import build_default_registry
from .ui.about_dialog import AboutDialog
from .ui.connections_dialog import BrowserConnectionsDialog
from .ui.folders_dialog import ConnectedFoldersDialog
from .ui.mcp_dialog import McpServerDialog
from .ui.mcp_panel import McpDockPanel
from .ui.plugins_dialog import PluginAccessDialog
from .ui.theme import make_vector_icon

_LOG = logging.getLogger("q_copilot_mcp")
DOCK_HEIGHT_SHARE = 0.25  # default panel height: a quarter of the column it shares with Layers


def _plugin_version(plugin_id: str) -> str:
    try:
        return str(qgis.utils.pluginMetadata(plugin_id, "version") or "")
    except Exception:
        return ""


class QCopilotMcpPlugin:
    """Main QGIS plugin class instantiated by `classFactory(iface)` in `__init__.py`."""

    MENU_NAME = "&Q-Copilot MCP"
    TITLE = "Q-Copilot MCP"

    def __init__(self, iface: Any) -> None:
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.settings = SettingsStore()
        kugi_adapter.set_settings(self.settings)
        self.plugin_access = PluginAccessStore(self.settings)
        self.plugin_hub = PluginHub(
            self.plugin_access,
            plugins_provider=lambda: dict(qgis.utils.plugins),
            adapters=BUILTIN_ADAPTERS,
            version_of=_plugin_version,
            eligible=lambda pid: pid in {p.id for p in eligible_plugins()},
        )
        self.api = self.plugin_hub.api  # public API other plugins use
        self.registry = build_default_registry(self.settings, plugin_hub=self.plugin_hub)

        self.toolbar = None
        self.actions: list[QAction] = []
        self.action_panel: QAction | None = None
        self.dock: McpDockPanel | None = None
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
        self.action_panel = self._add_action(self._plugin_icon(), "Q-Copilot MCP Panel", self._toggle_dock)
        self.action_panel.setCheckable(True)
        self.action_panel.setToolTip("Q-Copilot MCP — let AI agents (Antigravity, Claude Code) work in QGIS")
        self._add_action(make_vector_icon("layers", "#14B8A6", 18), "Move Panel under Layers", self._move_dock_under_layers)
        self._add_action(make_vector_icon("shield", "#14B8A6", 18), "Server Settings…", self.open_settings)
        ver = get_plugin_metadata().get("version") or ""
        self._add_action(make_vector_icon("info", "#14B8A6", 18), f"About Q-Copilot MCP (v{ver})…" if ver else "About Q-Copilot MCP…", self.open_about)

        self.mcp_bridge = McpBridge(
            self.settings,
            self.registry,
            parent_window_provider=self._main_window,
        )

        if self.iface is not None:
            self.toolbar = self.iface.addToolBar(self.TITLE)
            if self.toolbar is not None:
                self.toolbar.setObjectName("QCopilotMCPToolbar")
                self.toolbar.addAction(self.action_panel)
            for act in self.actions:
                self.iface.addPluginToMenu(self.MENU_NAME, act)

        self._create_dock()
        self.mcp_bridge.activity.connect(self._on_activity)

        if self.settings.mcp_enabled:
            ok, msg = self._start_mcp()
            self._on_activity(msg if ok else f"⚠ {msg}")
        first_run = not self.settings.mcp_onboarded
        if first_run:
            self.settings.mcp_onboarded = True
        if self.iface is not None and self.settings.legacy_settings_offer():
            QTimer.singleShot(2000, self._offer_legacy_settings)  # after QGIS has finished opening
        # First run: open the panel so the user immediately sees the switch and the Connect buttons.
        self._set_dock_visible(first_run or self.settings.get("dock_visible", "false") == "true")

    def _offer_legacy_settings(self) -> None:
        """Asks once whether agents may use the folders and connections the user gave the Q-Copilot chat."""
        from qgis.PyQt.QtWidgets import QMessageBox

        offer = self.settings.legacy_settings_offer()
        what = describe_legacy_offer(offer)
        if not what:
            self.settings.answer_legacy_offer(offer, copy=False)
            return
        yes = qt_enum(QMessageBox, "StandardButton.Yes", "Yes")
        no = qt_enum(QMessageBox, "StandardButton.No", "No")
        answer = QMessageBox.question(
            self._main_window(), "Q-Copilot MCP",
            f"The Q-Copilot chat plugin has {what}.\n\nGive AI agents that connect to Q-Copilot MCP the same access? "
            "You can change this later with the Folders and Data Connections buttons. Permission starts at Careful.",
            yes | no, no)
        self.settings.answer_legacy_offer(offer, copy=answer == yes)
        if answer == yes and self.dock is not None:
            self.dock.refresh()

    def unload(self) -> None:
        if getattr(self, "plugin_hub", None) is not None:
            self.plugin_hub.reset()  # tools, discovery signature and kept plugin references
        self._stop_mcp()
        if self.mcp_bridge is not None:
            try:
                self.mcp_bridge.activity.disconnect(self._on_activity)
            except (TypeError, RuntimeError):
                pass
            self.mcp_bridge.shutdown()
            self.mcp_bridge.deleteLater()
            self.mcp_bridge = None
        if self.dock is not None:
            self.dock.shutdown()
            if self.iface is not None:
                self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
            self.dock = None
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

    # ------------------------------------------------------------------ dock
    def _create_dock(self) -> None:
        mw = self._main_window()
        self.dock = McpDockPanel(self, self.plugin_dir, mw)
        self.dock.visibilityChanged.connect(self._on_dock_visibility)
        if self.iface is None or mw is None:
            return
        first_use = self.settings.get("dock_placed", "false") != "true"
        self._place_dock_under_layers(resize=first_use)
        self.dock.hide()
        if first_use:
            # At QGIS start-up the saved window layout is restored *after* plugins load and can move a
            # brand-new dock; place it again once QGIS has finished initialising (first use only).
            sig = getattr(self.iface, "initializationCompleted", None)
            if sig is not None:
                try:
                    sig.connect(self._on_qgis_ready)
                except (TypeError, RuntimeError):
                    _LOG.debug("initializationCompleted not connectable")

    def _place_dock_under_layers(self, resize: bool = False) -> bool:
        """Docks the panel on the Layers panel's side, directly underneath it. Returns True on success.

        With `resize`, the panel then gets DOCK_HEIGHT_SHARE of that column's height (Layers keeps the rest).
        Only used when the panel is placed for the first time or moved from the menu, so a height the user
        dragged is kept across QGIS restarts."""
        mw = self._main_window()
        if self.dock is None or mw is None:
            return False
        from qgis.PyQt.QtWidgets import QDockWidget

        vertical = qt_enum(Qt, "Orientation.Vertical", "Vertical")
        layers = mw.findChild(QDockWidget, "Layers")
        if layers is not None and not layers.isFloating():
            area = mw.dockWidgetArea(layers)
            self.dock.setFloating(False)
            if mw.tabifiedDockWidgets(layers):
                # Layers shares a tab group (e.g. with Browser): Qt would only add us as another tab,
                # so append the panel at the bottom of that side instead, i.e. under the tab group.
                mw.removeDockWidget(self.dock)
                mw.addDockWidget(area, self.dock, vertical)
            else:
                mw.addDockWidget(area, self.dock)
                mw.splitDockWidget(layers, self.dock, vertical)
            if resize:
                QTimer.singleShot(0, self._size_dock_share)
            return True
        left = qt_enum(Qt, "DockWidgetArea.LeftDockWidgetArea", "LeftDockWidgetArea")
        mw.addDockWidget(left, self.dock)
        return False

    def _size_dock_share(self) -> None:
        """Gives the panel DOCK_HEIGHT_SHARE of the column it shares with Layers (runs once the layout exists)."""
        mw = self._main_window()
        if self.dock is None or mw is None or not self.dock.isVisible() or self.dock.isFloating():
            return
        from qgis.PyQt.QtWidgets import QDockWidget

        layers = mw.findChild(QDockWidget, "Layers")
        if layers is None or layers.isFloating() or mw.dockWidgetArea(layers) != mw.dockWidgetArea(self.dock):
            return
        column = layers.height() + self.dock.height()
        if column <= 0:
            return
        panel = int(column * DOCK_HEIGHT_SHARE)
        mw.resizeDocks([layers, self.dock], [column - panel, panel], qt_enum(Qt, "Orientation.Vertical", "Vertical"))

    def _on_qgis_ready(self) -> None:
        try:
            self.iface.initializationCompleted.disconnect(self._on_qgis_ready)
        except (TypeError, RuntimeError, AttributeError):
            pass
        if self.dock is None:
            return
        visible = self.dock.isVisible()
        if self._place_dock_under_layers(resize=True):
            self.settings.set("dock_placed", "true")
        self._set_dock_visible(visible)

    def _move_dock_under_layers(self) -> None:
        if self._place_dock_under_layers(resize=True):
            self.settings.set("dock_placed", "true")
        self._set_dock_visible(True)

    def _set_dock_visible(self, visible: bool) -> None:
        if self.dock is None:
            return
        if visible:
            self.dock.show()
            self.dock.raise_()
        else:
            self.dock.hide()

    def _toggle_dock(self) -> None:
        self._set_dock_visible(self.dock is not None and not self.dock.isVisible())

    def _on_dock_visibility(self, visible: bool) -> None:
        if self.action_panel is not None:
            self.action_panel.setChecked(bool(visible))
        self.settings.set("dock_visible", "true" if visible else "false")

    def _on_activity(self, text: str) -> None:
        if self.dock is not None:
            self.dock.add_activity(text)

    # ------------------------------------------------------------------ MCP server
    def _start_mcp(self) -> tuple[bool, str]:
        self._stop_mcp()
        port = self.settings.mcp_port
        server = McpHttpServer(self.mcp_bridge, port=port)
        try:
            server.start()
        except OSError:
            self._mcp_error = (
                f"Port {port} is already in use (maybe another QGIS window runs Q-Copilot MCP). "
                "Choose another port in Settings."
            )
            return False, self._mcp_error
        self.mcp_server = server
        self.mcp_bridge.client_label = server.protocol.client_label  # approval dialogs name the agent
        self._mcp_error = ""
        return True, f"MCP server ON at {server.url}"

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

    def sessions_snapshot(self) -> list[dict[str, Any]]:
        srv = self.mcp_server
        return srv.protocol.sessions_snapshot() if srv is not None and srv.running else []

    def apply_mcp(self, enabled: bool, port: int) -> tuple[bool, str]:
        self.settings.mcp_port = int(port)
        self.settings.mcp_enabled = bool(enabled)
        if not enabled:
            self._stop_mcp()
            self._mcp_error = ""
            result = (True, "MCP server OFF")
        else:
            result = self._start_mcp()
        if self.dock is not None:
            self.dock.refresh()
        return result

    # ------------------------------------------------------------------ actions (dock + menu)
    def open_settings(self) -> None:
        exec_dialog(McpServerDialog(self, self._main_window()))
        if self.dock is not None:
            self.dock.refresh()

    def open_folders(self) -> None:
        exec_dialog(ConnectedFoldersDialog(self.settings, self._main_window()))

    def open_connections(self) -> None:
        exec_dialog(BrowserConnectionsDialog(self.settings, self._main_window()))

    def open_plugins(self) -> None:
        exec_dialog(
            PluginAccessDialog(self.plugin_access, self.plugin_hub, log=self._on_activity, parent=self._main_window())
        )

    def open_about(self) -> None:
        exec_dialog(AboutDialog(self.registry, self._main_window()))
