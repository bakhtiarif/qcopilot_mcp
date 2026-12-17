# SPDX-License-Identifier: GPL-2.0-or-later
"""Clean-Room Geospatial Tool Suite for Q-Copilot MCP."""

from __future__ import annotations

from typing import Any

from ..core.settings import SettingsStore
from ..core.tool_registry import ToolRegistry
from .browser_connection_tools import register_browser_connection_tools
from .cartography_layout_tools import register_cartography_layout_tools
from .editing_tools import register_editing_tools
from .geoqc_tools import register_geoqc_tools
from .open_datasets import register_open_dataset_tools
from .open_geodata_tools import register_open_geodata_tools
from .plugin_bridge_tools import register_plugin_bridge_tools
from .processing_tools import register_processing_tools
from .qgis_desktop_tools import register_qgis_desktop_tools
from .project_tools import register_project_tools
from .spatial_macro_tools import register_spatial_macro_tools
from .workspace_folder_tools import register_workspace_folder_tools


def build_default_registry(settings: SettingsStore | None = None, plugin_hub: Any = None) -> ToolRegistry:
    store = settings or SettingsStore()
    reg = ToolRegistry()
    register_project_tools(reg)
    register_editing_tools(reg, store)
    register_qgis_desktop_tools(reg, store)
    register_processing_tools(reg)
    register_spatial_macro_tools(reg, store)
    register_geoqc_tools(reg, store)
    register_workspace_folder_tools(reg, store)
    register_browser_connection_tools(reg, store)
    register_cartography_layout_tools(reg)
    register_open_geodata_tools(reg)
    register_open_dataset_tools(reg, store)
    if plugin_hub is not None:
        register_plugin_bridge_tools(reg, plugin_hub)
    return reg
