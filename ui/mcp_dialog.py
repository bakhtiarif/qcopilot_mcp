# SPDX-License-Identifier: GPL-2.0-or-later
"""MCP Server settings & client-configuration dialog for Q-Copilot MCP (`ui/mcp_dialog.py`)."""

from __future__ import annotations

import html
import json
import os
import shutil
import sys
from typing import Any, Protocol

from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.compat import qt_enum
from ..core.settings import SettingsStore
from .theme import build_dock_stylesheet, detect_qgis_theme

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE_SCRIPT = os.path.join(PLUGIN_ROOT, "mcp_stdio_bridge.py")
SERVER_KEY = "qgis"
PERMISSION_MODES = (
    ("ask", "Ask: read-only, every change is refused"),
    ("careful", "Careful: approve each change in a QGIS dialog (recommended)"),
    ("autopilot", "Autopilot: run changes without asking (checkpoint still captured)"),
)


class McpController(Protocol):
    settings: SettingsStore

    def mcp_status(self) -> dict[str, Any]: ...

    def apply_mcp(self, enabled: bool, port: int) -> tuple[bool, str]: ...


def _python_command() -> str:
    """Best-effort system Python for the stdio bridge (any Python 3.8+ works)."""
    is_win = sys.platform.startswith("win")
    names = ("python", "py", "python3") if is_win else ("python3", "python")
    # Scan PATH ourselves: inside QGIS the bundled interpreter comes first, but it usually needs
    # QGIS's environment (PYTHONHOME etc.) and fails when an MCP client launches it directly.
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        if not folder or "WindowsApps" in folder:  # skip the Microsoft Store stub
            continue
        for name in names:
            found = shutil.which(name, path=folder)
            if not found:
                continue
            low = found.lower()
            if "qgis" in low or "osgeo4w" in low or ".app/contents" in low:
                continue
            return found.replace("\\", "/")
    # Not found from inside QGIS: a bare name is resolved later by the client's own PATH.
    return "python" if is_win else "python3"


def build_client_snippets(port: int, token: str) -> dict[str, str]:
    url = f"http://127.0.0.1:{port}/mcp"
    py = _python_command()
    bridge = BRIDGE_SCRIPT.replace("\\", "/")

    claude = (
        "# Option A - direct HTTP (recommended). Run in a terminal:\n"
        f'claude mcp add --transport http --scope user {SERVER_KEY} {url} --header "Authorization: Bearer {token}"\n\n'
        "# Option B - via the stdio bridge:\n"
        f'claude mcp add --scope user {SERVER_KEY} --env QCOPILOT_MCP_TOKEN={token} -- "{py}" "{bridge}" --port {port}\n\n'
        "# Check:  claude mcp list   (QGIS must be open with the server enabled)\n"
    )

    codex = (
        "# Add to ~/.codex/config.toml  (Windows: %USERPROFILE%\\.codex\\config.toml)\n"
        f"[mcp_servers.{SERVER_KEY}]\n"
        f"command = {json.dumps(py)}\n"
        f"args = [{json.dumps(bridge)}, \"--port\", \"{port}\"]\n"
        f"env = {{ QCOPILOT_MCP_TOKEN = {json.dumps(token)} }}\n"
        "startup_timeout_sec = 20\n"
        "# long enough to click Allow in the QGIS approval dialog\n"
        "tool_timeout_sec = 900\n"
    )

    antigravity_http = {"mcpServers": {SERVER_KEY: {"serverUrl": url, "headers": {"Authorization": f"Bearer {token}"}}}}
    antigravity_stdio = {
        "mcpServers": {
            SERVER_KEY: {
                "command": py,
                "args": [bridge, "--port", str(port)],
                "env": {"QCOPILOT_MCP_TOKEN": token},
            }
        }
    }
    antigravity = (
        "// Antigravity: Agent panel > ... > MCP Servers > Manage MCP Servers > View raw config\n"
        "// (mcp_config.json). Merge ONE of these into \"mcpServers\".\n\n"
        "// Option A - direct HTTP:\n"
        f"{json.dumps(antigravity_http, indent=2)}\n\n"
        "// Option B - stdio bridge (use if your build does not send custom headers):\n"
        f"{json.dumps(antigravity_stdio, indent=2)}\n"
    )

    generic = (
        f"Endpoint:   {url}\n"
        "Transport:  Streamable HTTP (JSON responses)\n"
        f"Header:     Authorization: Bearer {token}\n\n"
        f"stdio:      {py} \"{bridge}\" --port {port}\n"
        f"            with env QCOPILOT_MCP_TOKEN={token}\n\n"
        "MCP Inspector:  npx @modelcontextprotocol/inspector  -> Transport 'Streamable HTTP',\n"
        "                URL above, add the Authorization header.\n"
    )
    return {"Claude Code": claude, "Codex CLI": codex, "Antigravity": antigravity, "Other / Inspector": generic}


class McpServerDialog(QDialog):
    def __init__(self, controller: McpController, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ctl = controller
        self._settings = controller.settings
        self.setWindowTitle("Q-Copilot MCP — Local MCP Server for external agents")
        self.setMinimumWidth(640)
        self.resize(720, 620)
        pal = detect_qgis_theme()
        self._pal = pal
        self.setStyleSheet(build_dock_stylesheet(pal))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 14)
        lay.setSpacing(10)

        intro = QLabel(
            "Let external AI agents (Claude Code, Codex CLI, Antigravity, ...) operate this QGIS session "
            "through the Model Context Protocol. The server listens on <b>127.0.0.1</b> only and requires the "
            "token below. Whether agents may change data is set by the permission mode below.",
            self,
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)

        # --- status card
        card = QFrame(self)
        card.setObjectName("CardFrame")
        c_lay = QVBoxLayout(card)
        c_lay.setContentsMargins(12, 10, 12, 10)
        self._lbl_status = QLabel(card)
        self._lbl_status.setWordWrap(True)
        c_lay.addWidget(self._lbl_status)
        lay.addWidget(card)

        # --- settings row
        row = QHBoxLayout()
        self._chk_enabled = QCheckBox("Enable MCP server (also starts with QGIS)", self)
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

        # --- permission mode
        p_row = QHBoxLayout()
        p_row.addWidget(QLabel("Permission mode:", self))
        self._cb_perm = QComboBox(self)
        for key, label in PERMISSION_MODES:
            self._cb_perm.addItem(label, key)
        self._cb_perm.setCurrentIndex(max(0, self._cb_perm.findData(self._settings.permission_mode)))
        self._cb_perm.currentIndexChanged.connect(self._on_perm_changed)
        p_row.addWidget(self._cb_perm, 1)
        lay.addLayout(p_row)

        # --- token row
        t_row = QHBoxLayout()
        t_row.addWidget(QLabel("Token:", self))
        self._ed_token = QLineEdit(self._settings.mcp_token, self)
        self._ed_token.setReadOnly(True)
        self._ed_token.setEchoMode(qt_enum(QLineEdit, "EchoMode.Password", "Password"))
        t_row.addWidget(self._ed_token, 1)
        btn_show = QPushButton("Show", self)
        btn_show.setCheckable(True)
        btn_show.toggled.connect(self._toggle_token)
        t_row.addWidget(btn_show)
        btn_copy_tok = QPushButton("Copy", self)
        btn_copy_tok.clicked.connect(lambda: self._copy(self._ed_token.text()))
        t_row.addWidget(btn_copy_tok)
        btn_regen = QPushButton("Regenerate", self)
        btn_regen.clicked.connect(self._regenerate)
        t_row.addWidget(btn_regen)
        lay.addLayout(t_row)

        # --- client snippets
        lay.addWidget(QLabel("<b>Connect a client</b> (snippets include your token — keep them private):", self))
        self._tabs = QTabWidget(self)
        self._snippet_edits: dict[str, QPlainTextEdit] = {}
        lay.addWidget(self._tabs, 1)
        self._rebuild_snippets()

        b_row = QHBoxLayout()
        b_row.addStretch(1)
        btn_copy = QPushButton("Copy snippet", self)
        btn_copy.clicked.connect(self._copy_current_snippet)
        b_row.addWidget(btn_copy)
        btn_close = QPushButton("Close", self)
        btn_close.clicked.connect(self.accept)
        b_row.addWidget(btn_close)
        lay.addLayout(b_row)

        self._timer = QTimer(self)
        self._timer.setInterval(1500)
        self._timer.timeout.connect(self._refresh_status)
        self._timer.start()
        self._refresh_status()

    # ------------------------------------------------------------------
    def _rebuild_snippets(self) -> None:
        current = self._tabs.currentIndex()
        self._tabs.clear()
        self._snippet_edits.clear()
        for title, text in build_client_snippets(self._spin_port.value(), self._ed_token.text()).items():
            ed = QPlainTextEdit(self._tabs)
            ed.setReadOnly(True)
            ed.setPlainText(text)
            self._snippet_edits[title] = ed
            self._tabs.addTab(ed, title)
        if current >= 0:
            self._tabs.setCurrentIndex(current)

    def _refresh_status(self) -> None:
        st = self._ctl.mcp_status()
        mode = self._settings.permission_mode
        if st.get("running"):
            clients = ", ".join(st.get("clients") or []) or "none yet"
            last = st.get("last_call") or "-"
            text = (
                f"<span style='color:{self._pal.accent};'><b>● Running</b></span> at <code>{html.escape(st.get('url', ''))}</code><br>"
                f"Sessions: {st.get('sessions', 0)} ({html.escape(clients)}) · Tool calls: {st.get('calls', 0)} · Last: {html.escape(last)}<br>"
                f"Permission mode: <b>{html.escape(mode)}</b> · Tools exposed: {st.get('tools', 0)}"
            )
        else:
            err = st.get("error") or ""
            text = "<b>○ Stopped</b>" + (f"<br><span style='color:#DC2626;'>{html.escape(err)}</span>" if err else "")
        self._lbl_status.setText(text)

    def _apply(self) -> None:
        ok, msg = self._ctl.apply_mcp(self._chk_enabled.isChecked(), self._spin_port.value())
        self._rebuild_snippets()
        self._refresh_status()
        if not ok:
            QMessageBox.warning(self, "Q-Copilot MCP", msg)

    def _on_perm_changed(self, _idx: int) -> None:
        self._settings.permission_mode = str(self._cb_perm.currentData() or "careful")
        self._refresh_status()

    def _toggle_token(self, show: bool) -> None:
        mode = "EchoMode.Normal" if show else "EchoMode.Password"
        self._ed_token.setEchoMode(qt_enum(QLineEdit, mode, mode.split(".")[1]))

    def _regenerate(self) -> None:
        yes = qt_enum(QMessageBox, "StandardButton.Yes", "Yes")
        no = qt_enum(QMessageBox, "StandardButton.No", "No")
        ans = QMessageBox.question(
            self,
            "Q-Copilot MCP",
            "Generate a new token? Every configured client must be updated with the new snippet.",
            yes | no,
            no,
        )
        if ans != yes:
            return
        self._ed_token.setText(self._settings.regenerate_mcp_token())
        if self._ctl.mcp_status().get("running"):
            self._ctl.apply_mcp(True, self._spin_port.value())  # restart with the new token
        self._rebuild_snippets()
        self._refresh_status()

    def _copy(self, text: str) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)

    def _copy_current_snippet(self) -> None:
        ed = self._tabs.currentWidget()
        if isinstance(ed, QPlainTextEdit):
            self._copy(ed.toPlainText())

    def done(self, result: int) -> None:  # noqa: D401 - Qt override
        self._timer.stop()
        super().done(result)
