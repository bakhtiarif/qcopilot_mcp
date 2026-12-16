# SPDX-License-Identifier: GPL-2.0-or-later
"""
Q-Copilot MCP dock panel (`ui/mcp_panel.py`).

Opened from the toolbar icon and docked under the QGIS Layers panel by default. It shows:
- a large ON/OFF switch that starts/stops the local MCP server,
- which AI agents (Antigravity, Claude Code, Codex, others) are connected, set up, or missing,
- the permission mode, a live activity log, and shortcuts (folders, data, undo, settings).
"""

from __future__ import annotations

import html
import os
import time
from typing import Any, Protocol

from qgis.PyQt.QtCore import QRectF, QSize, Qt, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor, QIcon, QPainter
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
from .mcp_dialog import PERMISSION_MODES
from .theme import ThemePalette, build_dock_stylesheet, detect_qgis_theme, make_vector_icon

ACTIVE_WINDOW_SEC = 120      # an agent that talked to QGIS within 2 min is shown as "Active"
IDLE_WINDOW_SEC = 3 * 3600   # older sessions still count as "Connected (idle)" for 3 h
MAX_ACTIVITY = 200
SHORT_PERMISSION_LABELS = {
    "ask": "Read only (Ask)",
    "careful": "Change with my approval (Careful)",
    "autopilot": "Change without asking (Autopilot)",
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

    def undo_last(self) -> None: ...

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
        return QSize(58, 30)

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
        d = h - 8
        x = w - d - 4 if self.isChecked() else 4
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(QRectF(x, 4, d, d))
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
        self._agent_rows: dict[str, tuple[QLabel, QLabel, QPushButton]] = {}
        self._other_box: QLabel | None = None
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
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        # header
        head = QHBoxLayout()
        logo = QLabel(root)
        icon_path = os.path.join(self._plugin_dir, "icons", "icon_64.png")
        if os.path.isfile(icon_path):
            logo.setPixmap(QIcon(icon_path).pixmap(28, 28))
        head.addWidget(logo)
        ver = get_plugin_metadata().get("version") or ""
        title = QLabel(f"<b style='font-size:14px;'>Q-Copilot MCP</b> <span style='color:{self._pal.text_muted};'>v{html.escape(ver)}</span>", root)
        head.addWidget(title, 1)
        lay.addLayout(head)

        # server card
        server = QFrame(root)
        server.setObjectName("McpCard")
        s_lay = QGridLayout(server)
        s_lay.setContentsMargins(12, 10, 12, 10)
        s_lay.setHorizontalSpacing(10)
        self._lbl_server = QLabel(server)
        self._lbl_server.setWordWrap(True)
        self._switch = ToggleSwitch(server)
        self._switch.setToolTip("Start / stop the MCP server")
        self._switch.clicked.connect(self._on_switch)
        s_lay.addWidget(QLabel("<b>MCP server</b>", server), 0, 0)
        s_lay.addWidget(self._switch, 0, 1, 2, 1, qt_enum(Qt, "AlignmentFlag.AlignRight", "AlignRight"))
        s_lay.addWidget(self._lbl_server, 1, 0)
        self._btn_copy_url = QToolButton(server)
        self._btn_copy_url.setText("Copy URL")
        self._btn_copy_url.clicked.connect(self._copy_url)
        s_lay.addWidget(self._btn_copy_url, 2, 0, 1, 2, qt_enum(Qt, "AlignmentFlag.AlignLeft", "AlignLeft"))
        s_lay.setColumnStretch(0, 1)
        lay.addWidget(server)

        # agents card
        lay.addWidget(self._section("AI agents"))
        agents = QFrame(root)
        agents.setObjectName("McpCard")
        a_lay = QGridLayout(agents)
        a_lay.setContentsMargins(12, 8, 12, 8)
        a_lay.setHorizontalSpacing(8)
        a_lay.setVerticalSpacing(6)
        for i, client in enumerate(client_setup.CLIENTS):
            dot = QLabel(agents)
            name = QLabel(f"<b>{html.escape(client.title)}</b><br><span style='color:{self._pal.text_muted};'>…</span>", agents)
            name.setWordWrap(True)
            btn = QPushButton("Connect", agents)
            btn.clicked.connect(lambda _=False, c=client: self._connect(c))
            a_lay.addWidget(dot, i, 0, qt_enum(Qt, "AlignmentFlag.AlignTop", "AlignTop"))
            a_lay.addWidget(name, i, 1)
            a_lay.addWidget(btn, i, 2, qt_enum(Qt, "AlignmentFlag.AlignVCenter", "AlignVCenter"))
            self._agent_rows[client.key] = (dot, name, btn)
        self._other_box = QLabel(agents)
        self._other_box.setWordWrap(True)
        a_lay.addWidget(self._other_box, len(client_setup.CLIENTS), 0, 1, 3)
        a_lay.setColumnStretch(1, 1)
        lay.addWidget(agents)

        # permission mode
        perm_row = QHBoxLayout()
        perm_row.addWidget(QLabel("Agents may:", root))
        self._cb_perm = QComboBox(root)
        for key, _label in PERMISSION_MODES:
            self._cb_perm.addItem(SHORT_PERMISSION_LABELS.get(key, key), key)
        self._cb_perm.setToolTip("Ask = read-only · Careful = approve each change in QGIS · Autopilot = no questions")
        self._cb_perm.currentIndexChanged.connect(self._on_perm_changed)
        perm_row.addWidget(self._cb_perm, 1)
        lay.addLayout(perm_row)

        # activity
        lay.addWidget(self._section("Activity"))
        self._activity = QListWidget(root)
        self._activity.setObjectName("McpActivity")
        self._activity.setMinimumHeight(80)
        self._activity.setAlternatingRowColors(True)
        lay.addWidget(self._activity, 1)

        # footer shortcuts
        foot = QHBoxLayout()
        foot.setSpacing(4)
        for icon, tip, slot in (
            ("folder", "Connected Folders — choose which folders agents may read/write", self._ctl.open_folders),
            ("database", "QGIS Browser Data Connections — choose which databases/services agents may use", self._ctl.open_connections),
            ("undo", "Undo Last Agent Change (restore the last checkpoint)", self._ctl.undo_last),
            ("shield", "Server Settings — port and manual setup for other agents", self._ctl.open_settings),
            ("info", "About Q-Copilot MCP", self._ctl.open_about),
        ):
            b = QToolButton(root)
            b.setIcon(make_vector_icon(icon, self._pal.accent, 18))
            b.setIconSize(QSize(18, 18))
            b.setToolTip(tip)
            b.clicked.connect(slot)
            foot.addWidget(b)
        foot.addStretch(1)
        lay.addLayout(foot)

        self.setWidget(root)
        self._root = root

    def _section(self, text: str) -> QLabel:
        lbl = QLabel(text.upper(), self)
        lbl.setStyleSheet(f"color:{self._pal.text_muted}; font-size:10.5px; font-weight:600; letter-spacing:0.5px;")
        return lbl

    def apply_theme(self) -> None:
        t = self._pal
        self._root.setStyleSheet(build_dock_stylesheet(t) + f"""
            QFrame#McpCard {{ background-color: {t.surface}; border: 1px solid {t.border}; border-radius: 10px; }}
            QListWidget#McpActivity {{ background-color: {t.surface}; alternate-background-color: {t.surface_alt};
                border: 1px solid {t.border}; border-radius: 8px; color: {t.text}; font-size: 11.5px; }}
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
            self._lbl_server.setText(
                f"{_dot(_GREEN)} <b>ON</b> · <code>{html.escape(st.get('url', ''))}</code><br>"
                f"<span style='color:{self._pal.text_muted};'>{st.get('tools', 0)} QGIS tools available · "
                f"{_calls(st.get('calls', 0))} since QGIS started</span>"
            )
            self.setWindowTitle("Q-Copilot MCP — ON")
        else:
            err = st.get("error") or ""
            self._lbl_server.setText(
                f"{_dot(_GREY)} <b>OFF</b> · agents cannot reach QGIS"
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

        muted = self._pal.text_muted
        for client in client_setup.CLIENTS:
            dot, name, btn = self._agent_rows[client.key]
            try:
                cfg = client.status(port)
            except Exception:
                cfg = client_setup.UNKNOWN
            sess = live.get(client.key)
            if sess is not None and now - sess["last_seen"] <= ACTIVE_WINDOW_SEC:
                color, text = _GREEN, f"Active now · {_calls(sess['calls'])}"
            elif sess is not None:
                color, text = _GREEN, f"Connected · last activity {_ago(sess['last_seen'])}"
            elif cfg == client_setup.CONNECTED:
                color, text = _AMBER, "Set up · waiting for the agent (reload it)" if running else "Set up · turn the server ON"
            elif cfg == client_setup.OUTDATED:
                color, text = _AMBER, "Set up for another port · click Reconnect"
            elif cfg == client_setup.NOT_FOUND:
                color, text = _GREY, "Not installed on this computer"
            elif cfg == client_setup.UNKNOWN:
                color, text = _RED, "Config file unreadable · see Settings"
            else:
                color, text = _GREY, "Not set up yet"
            dot.setText(_dot(color))
            name.setText(f"<b>{html.escape(client.title)}</b><br><span style='color:{muted};'>{html.escape(text)}</span>")
            btn.setText("Reconnect" if cfg in (client_setup.CONNECTED, client_setup.OUTDATED) else "Connect")
            # No button while the agent is live or already set up; show it to connect or fix the port.
            btn.setVisible(sess is None and cfg != client_setup.CONNECTED)

        if self._other_box is not None:
            if others:
                lines = [
                    f"{_dot(_GREEN)} <b>{html.escape(o['title'])}</b> "
                    f"<span style='color:{muted};'>· {_calls(o['calls'])} · {_ago(o['last_seen'])}</span>"
                    for o in others.values()
                ]
                self._other_box.setText("<br>".join(lines))
                self._other_box.setVisible(True)
            else:
                self._other_box.setVisible(False)

    # ------------------------------------------------------------------ actions
    def _on_switch(self, checked: bool) -> None:
        ok, msg = self._ctl.apply_mcp(bool(checked), self._settings.mcp_port)
        self.add_activity(msg if ok else f"⚠ {msg}")
        self.server_toggled.emit(bool(checked) and ok)
        self.refresh()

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
