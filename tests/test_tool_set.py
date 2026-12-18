# SPDX-License-Identifier: GPL-2.0-or-later
"""F4: the panel offers "Core tools" (a short tool list for agents that load every tool up front) or "All tools"."""
from __future__ import annotations

import json
import unittest

from ._support import FakeSettings, QgisTestCase, load

bridge_mod = load("core.mcp_bridge")
reg = load("core.tool_registry")


class _Store(FakeSettings):
    """SettingsStore with its properties, on a dictionary."""


for _name in ("tool_set", "permission_mode", "mcp_port"):
    setattr(_Store, _name, getattr(load("core.settings").SettingsStore, _name))


class ToolSetTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.store = _Store()
        self.bridge = bridge_mod.McpBridge(self.store, self.registry)

    def listed(self):
        return {tool["name"] for tool in self.bridge.list_tools()}

    def test_all_tools_by_default(self):
        self.assertEqual(self.store.tool_set, "all")
        self.assertEqual(len(self.listed()), self.registry.tool_count - 1)  # all but ask_user, which is chat only

    def test_core_tools_are_a_short_list_of_real_tools(self):
        self.store.tool_set = "core"
        listed = self.listed()
        self.assertEqual(listed, set(reg.CORE_MCP_TOOLS))
        self.assertLessEqual(len(listed), 32)
        self.assertTrue({"get_project_context", "get_layer_info", "run_processing"} <= listed)

    def test_a_tool_outside_the_core_list_still_runs_when_named(self):
        self.store.tool_set = "core"
        self.store.permission_mode = "careful"
        result = json.loads(self.bridge.call_tool("s", "open_data_catalog", {})["content"][0]["text"])
        self.assertNotEqual(result.get("code"), "UNKNOWN_TOOL")

    def test_an_unknown_value_means_all(self):
        self.store.set("tool_set", "few")
        self.assertEqual(self.store.tool_set, "all")


class _Controller:
    def __init__(self, settings):
        self.settings = settings

    def mcp_status(self):
        return {"running": False}

    def sessions_snapshot(self):
        return []

    def apply_mcp(self, enabled, port):
        return True, ""

    def open_settings(self):
        """Buttons of the panel footer: not clicked in this test."""

    open_folders = open_connections = open_plugins = open_about = open_settings


class PanelTests(QgisTestCase):
    def test_the_panel_switches_the_tool_list(self):
        import os

        panel_mod = load("ui.mcp_panel")
        store = _Store()
        panel = panel_mod.McpDockPanel(_Controller(store), os.path.dirname(panel_mod.__file__))
        self.addCleanup(panel.deleteLater)
        combo = panel._cb_tools
        self.assertEqual(combo.currentData(), "all")
        combo.setCurrentIndex(combo.findData("core"))
        self.assertEqual(store.tool_set, "core")
        self.assertIn("Core tools", combo.currentText())


if __name__ == "__main__":
    unittest.main()
