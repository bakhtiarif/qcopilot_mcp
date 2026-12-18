# SPDX-License-Identifier: GPL-2.0-or-later
"""B18: a new install starts in Careful mode, and folders or connections of Q-Copilot are copied only when the user agrees."""
from __future__ import annotations

import json
import unittest

from ._support import load, start_qgis

settings_mod = load("core.settings")


@unittest.skipIf(start_qgis() is None, "needs a headless QGIS (python-qgis)")
class FirstSettingsTests(unittest.TestCase):
    FOLDERS = json.dumps([{"id": "dir-1", "path": "D:/data", "label": "data", "enabled": True, "writable": True}])
    SOURCES = json.dumps({"postgres::kantor": {"enabled": True, "writable": True}})

    def setUp(self):
        from qgis.core import QgsSettings

        self.qgs = QgsSettings()
        self.clear()
        self.addCleanup(self.clear)
        for key, value in (("permission_mode", "autopilot"), ("connected_folders_json", self.FOLDERS),
                           ("connected_browser_sources_json", self.SOURCES), ("effort_level", "high")):
            self.qgs.setValue(f"QCopilot/Agent/{key}", value)

    def clear(self):
        for group in ("QCopilotMCP", "QCopilot", "MCPQiu"):
            self.qgs.remove(group)
        for key in [k for k in settings_mod._MEM_FALLBACK if k.startswith(("QCopilotMCP/", "QCopilot/"))]:
            del settings_mod._MEM_FALLBACK[key]

    def test_autopilot_of_the_chat_plugin_is_not_taken_over(self):
        store = settings_mod.SettingsStore()
        self.assertEqual(store.permission_mode, "careful")
        self.assertEqual(store.effort_level, "high")  # harmless settings are still copied

    def test_folders_and_connections_wait_for_the_user(self):
        store = settings_mod.SettingsStore()
        self.assertEqual(store.get("connected_folders_json", ""), "")
        offer = store.legacy_settings_offer()
        self.assertEqual(offer, {"connected_folders_json": self.FOLDERS, "connected_browser_sources_json": self.SOURCES})
        self.assertEqual(settings_mod.describe_legacy_offer(offer), "1 Connected Folder and 1 data connection")
        store.answer_legacy_offer(offer, copy=True)
        self.assertEqual(store.get("connected_folders_json", ""), self.FOLDERS)
        self.assertEqual(store.get("connected_browser_sources_json", ""), self.SOURCES)
        self.assertEqual(settings_mod.SettingsStore().legacy_settings_offer(), {})

    def test_no_means_nothing_is_copied_and_nothing_is_asked_again(self):
        store = settings_mod.SettingsStore()
        store.answer_legacy_offer(store.legacy_settings_offer(), copy=False)
        self.assertEqual(store.get("connected_folders_json", ""), "")
        self.assertEqual(settings_mod.SettingsStore().legacy_settings_offer(), {})

    def test_nothing_to_offer_without_the_chat_plugin(self):
        self.clear()
        self.assertEqual(settings_mod.SettingsStore().legacy_settings_offer(), {})


if __name__ == "__main__":
    unittest.main()
