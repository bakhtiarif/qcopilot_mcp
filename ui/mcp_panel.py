# SPDX-License-Identifier: GPL-2.0-or-later
"""
Q-Copilot MCP dock panel (`ui/mcp_panel.py`).

Opened from the toolbar icon and docked under the QGIS Layers panel by default. It shows:
- a large ON/OFF switch that starts/stops the local MCP server,
- an AI agent dropdown (Antigravity, Claude Code, others) with each agent's status and a Connect button,
- the Permission mode, a live activity log, and shortcuts (folders, data connections, settings, about).
"""

from __future__ import annotations

import html
import os
import time
from typing import Any, Protocol

from qgis.PyQt.QtCore import QRectF, QSize, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor, QIcon, QPainter, QPixmap
from qgis.PyQt.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

try:
    from qgis.gui import QgsDockWidget as _BaseDock
except ImportError:  # pragma: no cover - very old QGIS
    from qgis.PyQt.QtWidgets import QDockWidget as _BaseDock

from ..core import client_setup
from ..core.compat import get_plugin_metadata, qt_enum
from ..core.settings import SettingsStore
from ..core.tool_registry import CORE_MCP_TOOLS
from .mcp_dialog import PERMISSION_MODES
from .theme import ThemePalette, build_dock_stylesheet, detect_qgis_theme, make_vector_icon

ACTIVE_WINDOW_SEC = 120      # an agent that talked to QGIS within 2 min is shown as "Active"
IDLE_WINDOW_SEC = 3 * 3600   # older sessions still count as "Connected (idle)" for 3 h
MAX_ACTIVITY = 200
SHORT_PERMISSION_LABELS = {
    "ask": "Ask · read only",
    "careful": "Careful · approve each change",
    "autopilot": "Autopilot · asks only if risky",
}

_GREEN, _AMBER, _GREY, _RED = "#16A34A", "#D97706", "#9CA3AF", "#DC2626"


class PanelController(Protocol):
    settings: SettingsStore

    def mcp_status(self) -> dict[str, Any]: ...

    def sessions_snapshot(self) -> list[dict[str, Any]]: ...

    def apply_mcp(self, enabled: bool, port: int) -> tuple[bool, str]: ...

    def open_settings(self) -> None: ...

    def open_folders(self) -> None: ...

    def open_connections(self) -> None: ...

    def open_plugins(self) -> None: ...

    def open_about(self) -> None: ...


class ToggleSwitch(QAbstractButton):
    """iOS-style ON/OFF switch (checkable)."""

    def __init__(self, parent: QWidget | None = None, on_color: str = _GREEN) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(qt_enum(Qt, "CursorShape.PointingHandCursor", "PointingHandCursor"))
        self._on = QColor(on_color)
        self._off = QColor("#9CA3AF")
        fixed = qt_enum(QSizePolicy, "Policy.Fixed", "Fixed")
        self.setSizePolicy(fixed, fixed)

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(42, 22)

    def paintEvent(self, _event: Any) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(qt_enum(QPainter, "RenderHint.Antialiasing", "Antialiasing"))
        p.setPen(qt_enum(Qt, "PenStyle.NoPen", "NoPen"))
        w, h = self.width(), self.height()
        track = QRectF(1, 1, w - 2, h - 2)
        color = self._on if self.isChecked() else self._off
        if not self.isEnabled():
            color = QColor(color.red(), color.green(), color.blue(), 110)
        p.setBrush(color)
        p.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        d = h - 6
        x = w - d - 3 if self.isChecked() else 3
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(x, 3, d, d))
        p.end()


def _ago(ts: float) -> str:
    sec = max(0, int(time.time() - ts))
    if sec < 60:
        return "just now"
    if sec < 3600:
        return f"{sec // 60} min ago"
    return f"{sec // 3600} h ago"


def _calls(n: int) -> str:
    return f"{n} call" if n == 1 else f"{n} calls"


def _dot(color: str) -> str:
    return f"<span style='color:{color}; font-size:15px;'>●</span>"


_DOT_ICONS: dict[str, QIcon] = {}


def _dot_icon(color: str) -> QIcon:
    """Small colored status dot for the agent dropdown."""
    icon = _DOT_ICONS.get(color)
    if icon is None:
        pix = QPixmap(12, 12)
        pix.fill(QColor(0, 0, 0, 0))
        p = QPainter(pix)
        p.setRenderHint(qt_enum(QPainter, "RenderHint.Antialiasing", "Antialiasing"))
        p.setPen(qt_enum(Qt, "PenStyle.NoPen", "NoPen"))
        p.setBrush(QColor(color))
        p.drawEllipse(QRectF(1, 1, 10, 10))
        p.end()
        icon = _DOT_ICONS[color] = QIcon(pix)
    return icon


class McpDockPanel(_BaseDock):
    """Main dock of the Q-Copilot MCP plugin."""

    server_toggled = pyqtSignal(bool)

    def __init__(self, controller: PanelController, plugin_dir: str, parent: QWidget | None = None) -> None:
        super().__init__("Q-Copilot MCP", parent)
        self.setObjectName("QCopilotMCPDock")
        self._ctl = controller
        self._settings = controller.settings
        self._plugin_dir = plugin_dir
        self._pal: ThemePalette = detect_qgis_theme()
        self._agent_state: dict[str, dict[str, Any]] = {}
        self._agent_picked = False  # True once the user chose an agent in the dropdown
        self._seen_sessions: set[str] = set()
        self._build_ui()
        self.apply_theme()

        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self.refresh)
        self.visibilityChanged.connect(self._on_visibility)
        self.refresh()

    # ------------------------------------------------------------------ layout
    def _build_ui(self) -> None:
        root = QWidget(self)
        root.setObjectName("QCopilotRoot")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(4)
        align_v = qt_enum(Qt, "AlignmentFlag.AlignVCenter", "AlignVCenter")

        # header: logo, name, version and the server switch on one line
        head = QHBoxLayout()
        head.setSpacing(6)
        logo = QLabel(root)
        icon_path = os.path.join(self._plugin_dir, "icons", "icon_64.png")
        if os.path.isfile(icon_path):
            logo.setPixmap(QIcon(icon_path).pixmap(22, 22))
        head.addWidget(logo)
        ver = get_plugin_metadata().get("version") or ""
        title = QLabel(f"<b>Q-Copilot MCP</b> <span style='color:{self._pal.text_muted};'>v{html.escape(ver)}</span>", root)
        head.addWidget(title, 1)
        self._switch = ToggleSwitch(root)
        self._switch.setToolTip("Start / stop the MCP server")
        self._switch.clicked.connect(self._on_switch)
        head.addWidget(self._switch, 0, align_v)
        lay.addLayout(head)

        # server status: one line, with a small Copy URL button
        srv = QHBoxLayout()
        srv.setSpacing(4)
        self._lbl_server = QLabel(root)
        self._lbl_server.setWordWrap(True)
        srv.addWidget(self._lbl_server, 1)
        self._btn_copy_url = QToolButton(root)
        self._btn_copy_url.setIcon(make_vector_icon("copy", self._pal.accent, 14))
        self._btn_copy_url.setIconSize(QSize(14, 14))
        self._btn_copy_url.setAutoRaise(True)
        self._btn_copy_url.setObjectName("McpFlat")
        self._btn_copy_url.setToolTip("Copy server URL")
        self._btn_copy_url.clicked.connect(self._copy_url)
        srv.addWidget(self._btn_copy_url, 0, align_v)
        lay.addLayout(srv)
        self._lbl_agents_summary = QLabel(root)
        self._lbl_agents_summary.setWordWrap(True)
        lay.addWidget(self._lbl_agents_summary)

        line = QFrame(root)
        line.setObjectName("McpLine")
        line.setFixedHeight(1)
        lay.addWidget(line)

        # agent and permission rows
        grid = QGridLayout()
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(3)
        grid.addWidget(QLabel("Agent", root), 0, 0)
        self._cb_agent = QComboBox(root)
        self._cb_agent.setToolTip("Choose an AI agent to see its status and connect it to QGIS")
        for client in client_setup.CLIENTS:
            self._cb_agent.addItem(_dot_icon(_GREY), client.title, client.key)
        self._cb_agent.activated.connect(self._on_agent_picked)
        grid.addWidget(self._cb_agent, 0, 1)
        self._btn_agent = QPushButton("Connect", root)
        self._btn_agent.clicked.connect(self._connect_selected)
        grid.addWidget(self._btn_agent, 0, 2)
        self._lbl_agent_status = QLabel(root)
        self._lbl_agent_status.setWordWrap(True)
        grid.addWidget(self._lbl_agent_status, 1, 1, 1, 2)
        grid.addWidget(QLabel("Permission", root), 2, 0)
        self._cb_perm = QComboBox(root)
        for key, _label in PERMISSION_MODES:
            self._cb_perm.addItem(SHORT_PERMISSION_LABELS.get(key, key), key)
        self._cb_perm.setToolTip("Ask = read-only · Careful = approve each change in QGIS · Autopilot = asks only before it "
                                 "uses files outside your folders, loses unsaved work or runs code")
        self._cb_perm.currentIndexChanged.connect(self._on_perm_changed)
        grid.addWidget(self._cb_perm, 2, 1, 1, 2)
        grid.addWidget(QLabel("Tools", root), 3, 0)
        self._cb_tools = QComboBox(root)
        self._cb_tools.addItem("All tools", "all")
        self._cb_tools.addItem(f"Core tools ({len(CORE_MCP_TOOLS)}): shorter list", "core")
        self._cb_tools.setToolTip("Core tools: a shorter tool list for agents that load every tool at the start, which saves "
                                  "their context. Other tools still run when an agent names them. Agents read the list when "
                                  "they connect: reconnect an agent after changing this.")
        self._cb_tools.setCurrentIndex(max(0, self._cb_tools.findData(self._settings.tool_set)))
        self._cb_tools.currentIndexChanged.connect(self._on_tools_changed)
        grid.addWidget(self._cb_tools, 3, 1, 1, 2)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)

        # activity log
        self._activity = QListWidget(root)
        self._activity.setObjectName("McpActivity")
        self._activity.setMinimumHeight(1)  # may collapse when the panel is kept short
        self._activity.setToolTip("Activity: agents connecting and every tool that runs")
        lay.addWidget(self._activity, 1)

        # footer shortcuts
        foot = QHBoxLayout()
        foot.setSpacing(2)
        for icon, tip, slot in (
            ("folder", "Connected Folders — choose which folders agents may read/write", self._ctl.open_folders),
            ("database", "QGIS Browser Data Connections — choose which databases/services agents may use", self._ctl.open_connections),
            ("puzzle", "Plugins — choose which plugins agents may open or call", self._ctl.open_plugins),
            ("shield", "Server Settings — port and manual setup for other agents", self._ctl.open_settings),
            ("info", "About Q-Copilot MCP", self._ctl.open_about),
        ):
            b = QToolButton(root)
            b.setIcon(make_vector_icon(icon, self._pal.accent, 16))
            b.setIconSize(QSize(16, 16))
            b.setAutoRaise(True)
            b.setObjectName("McpFlat")
            b.setToolTip(tip)
            b.clicked.connect(slot)
            foot.addWidget(b)
        foot.addStretch(1)
        lay.addLayout(foot)

        self.setWidget(root)
        self._root = root

    def apply_theme(self) -> None:
        t = self._pal
        self._root.setStyleSheet(build_dock_stylesheet(t) + f"""
            QFrame#McpLine {{ background-color: {t.border}; border: none; }}
            QToolButton#McpFlat {{ background: transparent; border: none; padding: 3px; border-radius: 4px; }}
            QToolButton#McpFlat:hover {{ background-color: {t.surface_alt}; }}
            QListWidget#McpActivity {{ background-color: {t.surface}; alternate-background-color: {t.surface_alt};
                border: 1px solid {t.border}; border-radius: 6px; color: {t.text_muted}; font-size: 11px; }}
        """)

    # ------------------------------------------------------------------ refresh
    def _on_visibility(self, visible: bool) -> None:
        if visible:
            self.refresh()
            self._timer.start()
        else:
            self._timer.stop()

    def refresh(self) -> None:
        st = self._ctl.mcp_status()
        running = bool(st.get("running"))
        self._switch.blockSignals(True)
        self._switch.setChecked(running)
        self._switch.blockSignals(False)
        self._switch.update()
        self._btn_copy_url.setVisible(running)
        if running:
            addr = str(st.get("url", "")).replace("http://", "").replace("/mcp", "")
            self._lbl_server.setText(
                f"{_dot(_GREEN)} <b>ON</b> <span style='color:{self._pal.text_muted};'>· {html.escape(addr)}"
                f" · {_calls(st.get('calls', 0))}</span>"
            )
            self._lbl_server.setToolTip(f"{st.get('url', '')} · {_calls(st.get('calls', 0))} since QGIS started")
            self.setWindowTitle("Q-Copilot MCP — ON")
        else:
            err = st.get("error") or ""
            self._lbl_server.setText(
                f"{_dot(_GREY)} <b>OFF</b> <span style='color:{self._pal.text_muted};'>· agents cannot reach QGIS</span>"
                + (f"<br><span style='color:{_RED};'>{html.escape(err)}</span>" if err else "")
            )
            self.setWindowTitle("Q-Copilot MCP — OFF")
        idx = self._cb_perm.findData(self._settings.permission_mode)
        if idx >= 0 and idx != self._cb_perm.currentIndex():
            self._cb_perm.blockSignals(True)
            self._cb_perm.setCurrentIndex(idx)
            self._cb_perm.blockSignals(False)
        self._refresh_agents(running)

    def _refresh_agents(self, running: bool) -> None:
        port = self._settings.mcp_port
        now = time.time()
        live: dict[str, dict[str, Any]] = {}
        others: dict[str, dict[str, Any]] = {}
        for sess in (self._ctl.sessions_snapshot() if running else []):
            if now - float(sess.get("last_seen") or 0) > IDLE_WINDOW_SEC:
                continue
            key, title = client_setup.identify_client(sess.get("client", ""))
            if sess["id"] not in self._seen_sessions:
                self._seen_sessions.add(sess["id"])
                if sess.get("client"):
                    self.add_activity(f"⇄ {title} connected")
            bucket = others if key == "other" else live
            k = title if key == "other" else key
            cur = bucket.get(k)
            if cur is None or sess["last_seen"] > cur["last_seen"]:
                bucket[k] = {**sess, "title": title, "calls": sess.get("calls", 0) + (cur or {}).get("calls", 0)}
            else:
                cur["calls"] = cur.get("calls", 0) + sess.get("calls", 0)

        state: dict[str, dict[str, Any]] = {}
        for client in client_setup.CLIENTS:
            try:
                cfg = client.status(port)
            except Exception:
                cfg = client_setup.UNKNOWN
            sess = live.get(client.key)
            if sess is not None and now - sess["last_seen"] <= ACTIVE_WINDOW_SEC:
                color, text, rank = _GREEN, f"Active now · {_calls(sess['calls'])}", 0
            elif sess is not None:
                color, text, rank = _GREEN, f"Connected · last activity {_ago(sess['last_seen'])}", 1
            elif cfg == client_setup.CONNECTED:
                color, text, rank = _AMBER, ("Set up · waiting for the agent (reload it)" if running else "Set up · turn the server ON"), 2
            elif cfg == client_setup.OUTDATED:
                color, text, rank = _AMBER, "Set up for another port · click Reconnect", 3
            elif cfg == client_setup.NOT_FOUND:
                color, text, rank = _GREY, "Not installed on this computer", 5
            elif cfg == client_setup.UNKNOWN:
                color, text, rank = _RED, "Config file unreadable · see Server Settings", 4
            else:
                color, text, rank = _GREY, "Not set up yet", 4
            state[client.key] = {
                "title": client.title, "color": color, "text": text, "rank": rank, "client": client,
                "button": ("Reconnect" if cfg in (client_setup.CONNECTED, client_setup.OUTDATED) else "Connect"),
                # no button while the agent is live or already set up; show it to connect or fix the port
                "show_button": sess is None and cfg != client_setup.CONNECTED,
            }
        for title, o in others.items():
            state[f"other:{title}"] = {
                "title": title, "color": _GREEN, "rank": 0 if now - o["last_seen"] <= ACTIVE_WINDOW_SEC else 1,
                "text": f"Connected · {_calls(o['calls'])} · last activity {_ago(o['last_seen'])}",
                "client": None, "button": "", "show_button": False,
            }
        self._agent_state = state

        # dropdown items: update in place so an open popup is not reset
        for key, st in state.items():
            idx = self._cb_agent.findData(key)
            if idx < 0:
                self._cb_agent.addItem(st["title"], key)
                idx = self._cb_agent.count() - 1
            self._cb_agent.setItemIcon(idx, _dot_icon(st["color"]))
            self._cb_agent.setItemData(idx, f"{st['title']}: {st['text']}", qt_enum(Qt, "ItemDataRole.ToolTipRole", "ToolTipRole"))
        if not self._agent_picked:
            best = min(state, key=lambda k: state[k]["rank"])
            self._cb_agent.setCurrentIndex(self._cb_agent.findData(best))

        active = [st["title"] for st in state.values() if st["rank"] <= 1]
        self._lbl_agents_summary.setText(
            f"{_dot(_GREEN)} Connected: <b>{html.escape(', '.join(active))}</b>" if active else ""
        )
        self._lbl_agents_summary.setVisible(bool(active))
        self._show_selected_agent()

    def _show_selected_agent(self) -> None:
        st = self._agent_state.get(str(self._cb_agent.currentData() or ""))
        if st is None:
            self._lbl_agent_status.setText("")
            self._btn_agent.setVisible(False)
            return
        self._lbl_agent_status.setText(f"{_dot(st['color'])} <span style='color:{self._pal.text_muted};'>{html.escape(st['text'])}</span>")
        self._btn_agent.setText(st["button"] or "Connect")
        self._btn_agent.setVisible(bool(st["show_button"] and st["client"] is not None))

    def _on_agent_picked(self, _idx: int) -> None:
        self._agent_picked = True
        self._show_selected_agent()

    def _connect_selected(self) -> None:
        st = self._agent_state.get(str(self._cb_agent.currentData() or ""))
        if st is not None and st["client"] is not None:
            self._connect(st["client"])

    # ------------------------------------------------------------------ actions
    def _on_switch(self, checked: bool) -> None:
        ok, msg = self._ctl.apply_mcp(bool(checked), self._settings.mcp_port)
        self.add_activity(msg if ok else f"⚠ {msg}")
        self.server_toggled.emit(bool(checked) and ok)
        self.refresh()

    def _on_tools_changed(self, _idx: int) -> None:
        choice = str(self._cb_tools.currentData() or "all")
        self._settings.tool_set = choice
        self.add_activity(f"Tool list: {'core tools' if choice == 'core' else 'all tools'}. Reconnect agents to load it.")

    def _on_perm_changed(self, _idx: int) -> None:
        mode = str(self._cb_perm.currentData() or "careful")
        self._settings.permission_mode = mode
        self.add_activity(f"Permission mode: {mode}")

    def _connect(self, client: client_setup.ClientInfo) -> None:
        try:
            ok, msg = client.connect(self._settings.mcp_port)
        except Exception as exc:
            ok, msg = False, f"{type(exc).__name__}: {exc}"
        self.add_activity((f"{msg} Next: {client.after_connect_hint}") if ok else f"⚠ {msg}")
        if ok:
            from qgis.PyQt.QtWidgets import QMessageBox

            QMessageBox.information(self, "Q-Copilot MCP", f"{msg}\n\nNext step: {client.after_connect_hint}")
        self.refresh()

    def _copy_url(self) -> None:
        cb = QApplication.clipboard()
        url = self._ctl.mcp_status().get("url")
        if cb is not None and url:
            cb.setText(url)
            self.add_activity(f"Copied {url}")

    def add_activity(self, text: str) -> None:
        self._activity.insertItem(0, f"{time.strftime('%H:%M:%S')}  {text}")
        while self._activity.count() > MAX_ACTIVITY:
            self._activity.takeItem(self._activity.count() - 1)

    def shutdown(self) -> None:
        self._timer.stop()
