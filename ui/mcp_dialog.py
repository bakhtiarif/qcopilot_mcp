# SPDX-License-Identifier: GPL-2.0-or-later
"""MCP Server dialog: server status, permission mode, and one-click agent setup (`ui/mcp_dialog.py`)."""

from __future__ import annotations

import html
import os
from typing import Any, Protocol

from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core import client_setup
from ..core.compat import qt_enum
from ..core.settings import SettingsStore
from .theme import build_dock_stylesheet, detect_qgis_theme

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_SCRIPT = os.path.join(PLUGIN_ROOT, "mcp_stdio_bridge.py").replace("\\", "/")
PERMISSION_MODES = (
    ("ask", "Ask: read-only, every change is refused"),
    ("careful", "Careful: approve each change in a QGIS dialog (recommended)"),
    ("autopilot", "Autopilot: run changes without asking (checkpoint still captured)"),
)
_STATUS_TEXT = {
    client_setup.NOT_FOUND: ("○", "#9CA3AF", "Not detected on this computer"),
    client_setup.NOT_CONNECTED: ("○", "#D97706", "Not connected yet"),
    client_setup.OUTDATED: ("◐", "#D97706", "Registered with another port: click Reconnect"),
    client_setup.CONNECTED: ("●", "#16A34A", "Connected"),
    client_setup.UNKNOWN: ("?", "#DC2626", "Config file could not be read"),
}


class McpController(Protocol):
    settings: SettingsStore

    def mcp_status(self) -> dict[str, Any]: ...

    def apply_mcp(self, enabled: bool, port: int) -> tuple[bool, str]: ...


class McpServerDialog(QDialog):
    def __init__(self, controller: McpController, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctl = controller
        self._settings = controller.settings
        self.setWindowTitle("Q-Copilot MCP — Connect AI agents to QGIS")
        self.setMinimumWidth(640)
        self.resize(700, 600)
        self._pal = detect_qgis_theme()
        self.setStyleSheet(build_dock_stylesheet(self._pal))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 14)
        lay.setSpacing(10)

        intro = QLabel(
            "AI agents such as <b>Antigravity</b>, <b>Claude Code</b> and <b>Codex</b> can work in this QGIS "
            "session through the Model Context Protocol. Click <b>Connect</b> next to the agent you use. "
            "The server only accepts connections from this computer.",
            self,
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)

        # --- server status
        card = QFrame(self)
        card.setObjectName("CardFrame")
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(12, 10, 12, 10)
        self._lbl_status = QLabel(card)
        self._lbl_status.setWordWrap(True)
        c_lay.addWidget(self._lbl_status)
        lay.addWidget(card)

        row = QHBoxLayout()
        self._chk_enabled = QCheckBox("Run the MCP server (starts with QGIS)", self)
        self._chk_enabled.setChecked(self._settings.mcp_enabled)
        row.addWidget(self._chk_enabled, 1)
        row.addWidget(QLabel("Port:", self))
        self._spin_port = QSpinBox(self)
        self._spin_port.setRange(1024, 65535)
        self._spin_port.setValue(self._settings.mcp_port)
        row.addWidget(self._spin_port)
        btn_apply = QPushButton("Apply", self)
        btn_apply.clicked.connect(self._apply)
        row.addWidget(btn_apply)
        lay.addLayout(row)

        p_row = QHBoxLayout()
        p_row.addWidget(QLabel("What may agents change?", self))
        self._cb_perm = QComboBox(self)
        for key, label in PERMISSION_MODES:
            self._cb_perm.addItem(label, key)
        self._cb_perm.setCurrentIndex(max(0, self._cb_perm.findData(self._settings.permission_mode)))
        self._cb_perm.currentIndexChanged.connect(self._on_perm_changed)
        p_row.addWidget(self._cb_perm, 1)
        lay.addLayout(p_row)

        # --- one-click agent setup
        lay.addWidget(QLabel("<b>Connect an AI agent</b>", self))
        agents = QFrame(self)
        agents.setObjectName("CardFrame")
        grid = QGridLayout(agents)
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setHorizontalSpacing(12)
        self._client_rows: dict[str, tuple[QLabel, QPushButton]] = {}
        for i, client in enumerate(client_setup.CLIENTS):
            grid.addWidget(QLabel(f"<b>{html.escape(client.title)}</b>", agents), i, 0)
            lbl = QLabel(agents)
            grid.addWidget(lbl, i, 1)
            btn = QPushButton("Connect", agents)
            btn.clicked.connect(lambda _=False, c=client: self._connect(c))
            grid.addWidget(btn, i, 2)
            self._client_rows[client.key] = (lbl, btn)
        grid.setColumnStretch(1, 1)
        lay.addWidget(agents)

        # --- manual setup (collapsed)
        self._btn_manual = QPushButton("Show Manual Setup ▸", self)
        self._btn_manual.setCheckable(True)
        self._btn_manual.toggled.connect(self._toggle_manual)
        lay.addWidget(self._btn_manual)
        self._tabs = QTabWidget(self)
        self._tabs.setVisible(False)
        lay.addWidget(self._tabs, 1)

        b_row = QHBoxLayout()
        b_row.addStretch(1)
        self._btn_copy = QPushButton("Copy Snippet", self)
        self._btn_copy.setVisible(False)
        self._btn_copy.clicked.connect(self._copy_current_snippet)
        b_row.addWidget(self._btn_copy)
        btn_close = QPushButton("Close", self)
        btn_close.clicked.connect(self.accept)
        b_row.addWidget(btn_close)
        lay.addLayout(b_row)

        self._rebuild_manual()
        self._refresh_clients()
        self._timer = QTimer(self)
        self._timer.setInterval(1500)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start()
        self._refresh_status()

    # ------------------------------------------------------------------ helpers
    @property
    def _port(self) -> int:
        return self._settings.mcp_port

    def _refresh_status(self) -> None:
        st = self._ctl.mcp_status()
        if st.get("running"):
            clients = ", ".join(st.get("clients") or []) or "none yet"
            text = (
                f"<span style='color:#16A34A;'><b>● Server running</b></span> at <code>{html.escape(st.get('url', ''))}</code><br>"
                f"Agents connected now: {html.escape(clients)} · Tool calls: {st.get('calls', 0)} · "
                f"Last: {html.escape(st.get('last_call') or '-')} · Tools: {st.get('tools', 0)}"
            )
        else:
            err = st.get("error") or "Tick “Run the MCP server” and click Apply."
            text = f"<b>○ Server stopped</b><br><span style='color:#DC2626;'>{html.escape(err)}</span>"
        self._lbl_status.setText(text)

    def _refresh_clients(self) -> None:
        for client in client_setup.CLIENTS:
            lbl, btn = self._client_rows[client.key]
            try:
                status = client.status(self._port)
            except Exception:
                status = client_setup.UNKNOWN
            icon, color, text = _STATUS_TEXT.get(status, _STATUS_TEXT[client_setup.UNKNOWN])
            lbl.setText(f"<span style='color:{color};'>{icon}</span> {html.escape(text)}")
            btn.setText("Reconnect" if status in (client_setup.CONNECTED, client_setup.OUTDATED) else "Connect")

    def _rebuild_manual(self) -> None:
        current = self._tabs.currentIndex()
        self._tabs.clear()
        port = self._port
        for client in client_setup.CLIENTS:
            self._add_tab(client.title, client.manual(port))
        self._add_tab("Other / stdio", client_setup.generic_manual(port, BRIDGE_SCRIPT))
        if current >= 0:
            self._tabs.setCurrentIndex(current)

    def _add_tab(self, title: str, text: str) -> None:
        ed = QPlainTextEdit(self._tabs)
        ed.setReadOnly(True)
        ed.setPlainText(text)
        self._tabs.addTab(ed, title)

    # ------------------------------------------------------------------ actions
    def _connect(self, client: client_setup.ClientInfo) -> None:
        if client.status(self._port) == client_setup.NOT_FOUND:
            yes = qt_enum(QMessageBox, "StandardButton.Yes", "Yes")
            no = qt_enum(QMessageBox, "StandardButton.No", "No")
            ans = QMessageBox.question(
                self,
                "Q-Copilot MCP",
                f"{client.title} was not detected on this computer.\nWrite its configuration anyway "
                f"(useful if you install {client.title} later)?",
                yes | no,
                no,
            )
            if ans != yes:
                return
        try:
            ok, msg = client.connect(self._port)
        except Exception as exc:
            ok, msg = False, f"{type(exc).__name__}: {exc}"
        self._refresh_clients()
        if ok:
            QMessageBox.information(self, "Q-Copilot MCP", f"{msg}\n\nNext step: {client.after_connect_hint}")
        else:
            QMessageBox.warning(self, "Q-Copilot MCP", f"{msg}\n\nYou can also use “Show Manual Setup”.")

    def _apply(self) -> None:
        old_port = self._port
        ok, msg = self._ctl.apply_mcp(self._chk_enabled.isChecked(), self._spin_port.value())
        self._rebuild_manual()
        self._refresh_clients()
        self._refresh_status()
        if not ok:
            QMessageBox.warning(self, "Q-Copilot MCP", msg)
        elif self._port != old_port:
            QMessageBox.information(self, "Q-Copilot MCP", "Port changed: click Reconnect for each agent you use.")

    def _on_perm_changed(self, _idx: int) -> None:
        self._settings.permission_mode = str(self._cb_perm.currentData() or "careful")

    def _toggle_manual(self, show: bool) -> None:
        self._tabs.setVisible(show)
        self._btn_copy.setVisible(show)
        self._btn_manual.setText("Hide Manual Setup ▾" if show else "Show Manual Setup ▸")

    def _copy_current_snippet(self) -> None:
        ed = self._tabs.currentWidget()
        cb = QApplication.clipboard()
        if isinstance(ed, QPlainTextEdit) and cb is not None:
            cb.setText(ed.toPlainText())

    def done(self, result: int) -> None:  # noqa: D401 - Qt override
        self._timer.stop()
        super().done(result)
