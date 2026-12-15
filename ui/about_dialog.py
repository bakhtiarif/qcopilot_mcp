# SPDX-License-Identifier: GPL-2.0-or-later
"""About & Version Dialog for Q-Copilot MCP (`ui/about_dialog.py`)."""

from __future__ import annotations

import html
import os

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..core.compat import get_plugin_metadata, qt_enum
from .theme import build_dock_stylesheet, detect_qgis_theme, make_vector_icon


class AboutDialog(QDialog):
    """Displays plugin version, author, license, repository links, and changelog directly from `metadata.txt`."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        meta = get_plugin_metadata(force_reload=True)
        name = meta.get("name") or "Q-Copilot MCP"
        version = meta.get("version") or "0.0.0"
        author = meta.get("author") or "Bakhtiar Arif"
        lic = meta.get("license") or "GPL-2.0-or-later"
        qmin = meta.get("qgisMinimumVersion") or "3.28"
        qmax = meta.get("qgisMaximumVersion") or "4.99"
        desc = meta.get("description") or ""
        repo = meta.get("repository") or ""
        tracker = meta.get("tracker") or ""
        changelog = meta.get("changelog") or ""

        self.setWindowTitle(f"About {name} — v{version}")
        self.setMinimumWidth(480)
        self.resize(520, 460)

        pal = detect_qgis_theme()
        self.setStyleSheet(build_dock_stylesheet(pal))

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 16, 16, 14)
        lay.setSpacing(12)

        # Header with logo + title + version badge
        header = QHBoxLayout()
        header.setSpacing(12)

        logo_lbl = QLabel(self)
        plugin_root = os.path.dirname(os.path.dirname(__file__))
        logo_icon: QIcon | None = None
        for cand in ("logo.png", "icon_64.png"):
            p = os.path.join(plugin_root, "icons", cand)
            if os.path.isfile(p):
                logo_icon = QIcon(p)
                break
        if logo_icon is not None:
            logo_lbl.setPixmap(logo_icon.pixmap(52, 52))
        else:
            logo_lbl.setPixmap(make_vector_icon("globe", pal.accent, 48).pixmap(48, 48))
        header.addWidget(logo_lbl)

        title_col = QVBoxLayout()
        title_col.setSpacing(3)
        title_lbl = QLabel(
            f"<b style='font-size:16px;'>{html.escape(name)}</b> "
            f"<span style='color:{pal.accent}; font-weight:600; font-size:13px;'>v{html.escape(version)}</span>",
            self,
        )
        title_col.addWidget(title_lbl)

        sub_lbl = QLabel(
            f"<span style='color:{pal.text_muted}; font-size:11px;'>"
            f"QGIS {html.escape(qmin)} – {html.escape(qmax)} (Qt5 &amp; Qt6) · {html.escape(lic)}"
            f"</span>",
            self,
        )
        title_col.addWidget(sub_lbl)
        header.addLayout(title_col, 1)
        lay.addLayout(header)

        if desc:
            desc_lbl = QLabel(html.escape(desc), self)
            desc_lbl.setWordWrap(True)
            lay.addWidget(desc_lbl)

        # Metadata card
        info_card = QFrame(self)
        info_card.setObjectName("CardFrame")
        i_lay = QVBoxLayout(info_card)
        i_lay.setContentsMargins(12, 10, 12, 10)
        i_lay.setSpacing(5)

        lines = [
            f"<b>Version:</b> v{html.escape(version)}",
            f"<b>Author:</b> {html.escape(author)}",
            f"<b>License:</b> {html.escape(lic)}",
        ]
        if repo:
            esc_repo = html.escape(repo, quote=True)
            lines.append(f"<b>Repository:</b> <a href='{esc_repo}' style='color:{pal.accent};'>{html.escape(repo)}</a>")
        if tracker:
            esc_trk = html.escape(tracker, quote=True)
            lines.append(f"<b>Issue Tracker:</b> <a href='{esc_trk}' style='color:{pal.accent};'>{html.escape(tracker)}</a>")
        lines.append(
            f"<span style='color:{pal.text_muted}; font-size:11px;'>"
            "Authored and maintained by Bakhtiar Arif, developed with AI-assisted engineering and human geospatial review.<br>"
            "Spatial topology audit rules adapted from GeoQC (MIT License, Ananda Gunawan)."
            "</span>"
        )

        meta_lbl = QLabel("<br>".join(lines), info_card)
        meta_lbl.setWordWrap(True)
        meta_lbl.setOpenExternalLinks(True)
        txt_sel = qt_enum(Qt, "TextInteractionFlag.TextBrowserInteraction", "TextBrowserInteraction")
        if txt_sel is not None:
            meta_lbl.setTextInteractionFlags(txt_sel)
        i_lay.addWidget(meta_lbl)
        lay.addWidget(info_card)

        # Changelog viewer
        if changelog:
            cl_hdr = QLabel("<b>Changelog</b>", self)
            lay.addWidget(cl_hdr)
            cl_box = QPlainTextEdit(self)
            cl_box.setReadOnly(True)
            cl_box.setPlainText(changelog)
            cl_box.setMinimumHeight(130)
            lay.addWidget(cl_box, 1)

        # Footer buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton("Close", self)
        btn_close.setProperty("accent", True)
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)
