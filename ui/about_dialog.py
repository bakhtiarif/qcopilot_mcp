# SPDX-License-Identifier: GPL-2.0-or-later
"""About & Version Dialog for Q-Copilot MCP (`ui/about_dialog.py`)."""

from __future__ import annotations

import html
import os
from typing import Any

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from ..core.compat import get_plugin_metadata, qt_enum
from .theme import build_dock_stylesheet, detect_qgis_theme, make_vector_icon


# What agents can do, grouped like the QGIS Desktop menus. Built from the live tool registry, so the list always
# matches the tools the MCP server really exposes; tools missing from these groups are listed under "Other".
CAPABILITY_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Project", ("get_project_context", "get_user_context", "new_project", "open_project", "save_project", "set_project_crs")),
    ("Map Canvas & View", ("set_map_view", "zoom_to_layer", "identify_at_point", "measure", "render_map",
                           "manage_bookmarks_and_themes", "configure_3d_tiles")),
    ("Layers panel & Add Layer", ("list_layers", "get_layer_info", "add_data", "manage_layer_tree",
                                  "set_layer_visibility", "set_layer_properties")),
    ("Editing & Attribute Table", ("edit_features", "manage_layer_editing", "calculate_field", "manage_fields",
                                   "select_features", "get_features", "get_field_statistics", "evaluate_expression")),
    ("Symbology & Labels", ("set_layer_style", "set_raster_style", "apply_cartographic_theme", "set_layer_labels",
                            "manage_layer_style", "audit_cartography_and_quality")),
    ("Processing Toolbox", ("list_algorithms", "get_algorithm_help", "run_processing", "prepare_clean_layer",
                            "spatial_aggregate_smart", "plan_spatial_workflow")),
    ("Data Quality (GeoQC)", ("geoqc_audit_layer", "geoqc_audit_folder", "geoqc_repair_safely")),
    ("Print Layouts", ("list_layouts", "create_print_layout", "export_layout")),
    ("Export", ("export_layer", "export_ogc_geopackage_bundle", "workspace_export_to_folder")),
    ("Connected Folders", ("workspace_list_folder", "workspace_read_file", "workspace_search_text", "workspace_write_file",
                           "workspace_manage_files", "workspace_load_to_canvas")),
    ("Browser: Databases & Web Services", ("connection_list_sources", "connection_inspect_catalog",
                                           "connection_load_to_canvas", "connection_query_or_write")),
    ("Open Data", ("open_data_catalog", "load_open_dataset", "fetch_osm_overpass", "search_stac_catalog", "add_basemap_xyz",
                   "geocode", "reverse_geocode")),
    ("Python Console", ("run_pyqgis",)),
)
_HIDDEN_TOOLS = frozenset({"ask_user"})


def _first_sentence(text: str) -> str:
    text = " ".join(str(text or "").replace("`", "").split())
    for stop in (". ", ": "):
        cut = text.find(stop)
        if 20 < cut < 200:
            return text[: cut + 1].rstrip(":") + ("" if stop == ". " else ".")
    return text[:200]


def capabilities_html(registry: Any, accent: str, muted: str) -> str:
    """HTML list of every tool the server exposes, grouped by QGIS area."""
    names = [n for n in registry.tool_names if n not in _HIDDEN_TOOLS]
    used: set[str] = set()
    parts: list[str] = []
    groups = list(CAPABILITY_GROUPS) + [("Other", tuple(n for n in names if not any(n in g for _t, g in CAPABILITY_GROUPS)))]
    for title, tools in groups:
        rows = []
        for name in tools:
            spec = registry.get_tool(name)
            if spec is None or name in used or name in _HIDDEN_TOOLS:
                continue
            used.add(name)
            rows.append(f"<li><code style='color:{accent};'>{html.escape(name)}</code> "
                        f"<span style='color:{muted};'>{html.escape(_first_sentence(spec.description))}</span></li>")
        if rows:
            parts.append(f"<p style='margin:8px 0 2px 0;'><b>{html.escape(title)}</b> "
                         f"<span style='color:{muted};'>({len(rows)})</span></p><ul style='margin:0 0 0 -18px;'>{''.join(rows)}</ul>")
    head = (f"<p style='margin:0;'><b>{len(used)} tools</b> available to connected agents. Any other QGIS feature "
            f"(plugins, layout items, temporal controller, mesh…) is reachable through <code>run_pyqgis</code>, "
            f"which opens the code in the QGIS Python Console for you to review and run.</p>")
    return head + "".join(parts)


class AboutDialog(QDialog):
    """Displays plugin version, author, license, repository links, and the agent capabilities (from the tool registry)."""

    def __init__(self, registry: Any = None, parent: QWidget | None = None) -> None:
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

        self.setWindowTitle(f"About {name} — v{version}")
        self.setMinimumWidth(480)
        self.resize(600, 640)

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

        # Capabilities of the tools the server exposes (replaces the changelog)
        if registry is not None:
            lay.addWidget(QLabel("<b>What agents can do in QGIS</b>", self))
            self.capabilities = QTextBrowser(self)
            self.capabilities.setOpenExternalLinks(False)
            self.capabilities.setHtml(capabilities_html(registry, pal.accent, pal.text_muted))
            self.capabilities.setMinimumHeight(260)
            lay.addWidget(self.capabilities, 1)

        # Footer buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton("Close", self)
        btn_close.setProperty("accent", True)
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)
