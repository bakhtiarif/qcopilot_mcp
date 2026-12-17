# SPDX-License-Identifier: GPL-2.0-or-later
"""
Plugin Access dialog (`ui/plugins_dialog.py`).

Lets the user decide, per installed third-party plugin, whether AI agents get
no access, may only open its UI, or may also call its registered tools.
"""

from __future__ import annotations

import logging
from typing import Callable

from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.compat import qt_enum
from ..core.plugin_access import PluginAccessStore, eligible_plugins
from ..core.plugin_hub import PluginHub

_LEVELS = (
    ("off", "Off"),
    ("ui", "Open UI only"),
    ("tools", "Tools + Open UI"),
)
_STATUS_MAX = 80


class PluginAccessDialog(QDialog):
    """Per-plugin agent access levels (Off / Open UI only / Tools + Open UI)."""

    def __init__(
        self,
        access: PluginAccessStore,
        hub: PluginHub,
        log: Callable[[str], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Q-Copilot MCP — Plugin Access")
        self.resize(700, 420)
        self._access = access
        self._hub = hub
        self._log = log

        try:
            hub.sync(force=True)
        except Exception as exc:  # a broken plugin must never block the dialog
            logging.getLogger("q_copilot_mcp").debug("Plugin sync failed: %s", exc)

        root = QVBoxLayout(self)
        intro = QLabel(
            "Choose what AI agents may do with each installed plugin. "
            "Off: hidden from agents. "
            "Open UI only: agents may open the plugin's menu or dialog for you, with your approval. "
            "Tools + Open UI: agents may also call the plugin's registered tools, under the Permission mode."
        )
        intro.setWordWrap(True)
        root.addWidget(intro)

        self._table = QTableWidget(0, 3, self)
        self._table.setHorizontalHeaderLabels(["Plugin", "Agent access", "Tools"])
        no_edit = qt_enum(QAbstractItemView, "EditTrigger.NoEditTriggers", "NoEditTriggers")
        if no_edit is not None:
            self._table.setEditTriggers(no_edit)
        hdr = self._table.horizontalHeader()
        if hdr is not None:
            stretch = qt_enum(QHeaderView, "ResizeMode.Stretch", "Stretch")
            resize_contents = qt_enum(QHeaderView, "ResizeMode.ResizeToContents", "ResizeToContents")
            if stretch is not None:
                hdr.setSectionResizeMode(0, stretch)
                hdr.setSectionResizeMode(2, stretch)
            if resize_contents is not None:
                hdr.setSectionResizeMode(1, resize_contents)
        root.addWidget(self._table, 1)

        self._empty = QLabel("No third-party plugins are loaded.", self)
        root.addWidget(self._empty)

        foot = QHBoxLayout()
        foot.addWidget(QLabel("New plugins always start as Off.", self))
        foot.addStretch(1)
        btn_close = QPushButton("Close", self)
        btn_close.clicked.connect(self.accept)
        foot.addWidget(btn_close)
        root.addLayout(foot)

        self._populate()

    def _tools_text(self, pid: str) -> tuple:
        status = str(self._hub.status.get(pid) or "")
        if status:
            short = status if len(status) <= _STATUS_MAX else status[: _STATUS_MAX - 1] + "…"
            return short, status
        count, source = self._hub.tool_count(pid)
        if source:
            return f"{count} ({source})", ""
        return "—", ""

    def _populate(self) -> None:
        try:
            plugins = eligible_plugins()
        except Exception:
            plugins = []
        self._table.setRowCount(0)
        self._empty.setVisible(not plugins)
        self._table.setVisible(bool(plugins))

        for row, info in enumerate(plugins):
            self._table.insertRow(row)
            name_item = QTableWidgetItem(f"{info.name} {info.version}".strip())
            name_item.setToolTip(info.id)
            self._table.setItem(row, 0, name_item)

            combo = QComboBox(self._table)
            for value, label in _LEVELS:
                combo.addItem(label, value)
            current = self._access.level(info.id)
            idx = combo.findData(current)
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.currentIndexChanged.connect(
                lambda _i, pid=info.id, nm=info.name, cb=combo: self._on_level_changed(pid, nm, cb)
            )
            self._table.setCellWidget(row, 1, combo)

            text, tip = self._tools_text(info.id)
            tools_item = QTableWidgetItem(text)
            if tip:
                tools_item.setToolTip(tip)
            self._table.setItem(row, 2, tools_item)

    def _on_level_changed(self, pid: str, name: str, combo: QComboBox) -> None:
        value = str(combo.currentData())
        self._access.set_level(pid, value)
        self._log(f"Plugin access: {name} → {combo.currentText()}")
