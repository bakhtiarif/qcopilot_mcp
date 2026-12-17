# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

import json
import os
import unittest

from ._support import FakeSettings, load

pa = load("core.plugin_access")


class PluginAccessStoreTests(unittest.TestCase):
    def test_default_is_off(self):
        self.assertEqual(pa.PluginAccessStore(FakeSettings()).level("kugi"), "off")

    def test_roundtrip(self):
        s = FakeSettings()
        store = pa.PluginAccessStore(s)
        store.set_level("kugi", "tools")
        self.assertEqual(store.level("kugi"), "tools")
        self.assertTrue(store.allows_tools("kugi"))
        self.assertTrue(store.allows_ui("kugi"))
        self.assertEqual(json.loads(s.data["plugin_access_json"]), {"kugi": "tools"})

    def test_ui_level(self):
        store = pa.PluginAccessStore(FakeSettings())
        store.set_level("x", "ui")
        self.assertTrue(store.allows_ui("x"))
        self.assertFalse(store.allows_tools("x"))

    def test_unknown_level_raises(self):
        store = pa.PluginAccessStore(FakeSettings())
        with self.assertRaises(ValueError):
            store.set_level("x", "all")

    def test_corrupt_json_means_off(self):
        s = FakeSettings()
        s.data["plugin_access_json"] = "{not json"
        store = pa.PluginAccessStore(s)
        self.assertEqual(store.level("kugi"), "off")
        self.assertEqual(store.all_levels(), {})

    def test_stored_bad_value_means_off(self):
        s = FakeSettings()
        s.data["plugin_access_json"] = '{"kugi": "admin"}'
        self.assertEqual(pa.PluginAccessStore(s).level("kugi"), "off")


class EligibilityTests(unittest.TestCase):
    def test_excluded_ids(self):
        for pid in ("q_copilot_mcp", "q_copilot", "plugin_reloader"):
            self.assertFalse(pa.is_eligible(pid, "D:/p/x", "C:/QGIS/python/plugins", "q_copilot_mcp"))
        self.assertTrue(pa.is_eligible("kugi", "D:/p/kugi", "C:/QGIS/python/plugins", "q_copilot_mcp"))

    def test_self_id_excluded(self):
        self.assertFalse(pa.is_eligible("mcp_q_copilot", "D:/x", "C:/core", "mcp_q_copilot"))

    def test_core_plugin_excluded(self):
        core = "C:/QGIS/apps/qgis/python/plugins"
        self.assertFalse(pa.is_eligible("processing", core + "/processing", core, "q"))

    @unittest.skipUnless(os.name == "nt", "case-insensitive paths are Windows-only")
    def test_core_plugin_excluded_other_case(self):
        self.assertFalse(pa.is_eligible(
            "processing", "c:/qgis/APPS/qgis/python/plugins/processing",
            "C:/QGIS/apps/qgis/python/plugins", "q"))

    def test_sibling_prefix_is_not_core(self):
        self.assertTrue(pa.is_eligible("kugi", "C:/core2/kugi", "C:/core", "q"))


class UnresolvedPathTests(unittest.TestCase):
    def test_empty_path_is_not_eligible(self):
        self.assertFalse(pa.is_eligible("kugi", "", "C:/QGIS/python/plugins", "q_copilot_mcp"))
        self.assertFalse(pa.is_eligible("kugi", "", "", "q_copilot_mcp"))


if __name__ == "__main__":
    unittest.main()
