# SPDX-License-Identifier: GPL-2.0-or-later
"""D1: "Disable All" in the Data Connections dialog really takes every connection away from agents."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from ._support import FakeSettings, load, start_qgis

sources = load("core.connected_sources")


@unittest.skipIf(start_qgis() is None, "needs a headless QGIS (python-qgis)")
class DisableAllTests(unittest.TestCase):
    def setUp(self):
        self.settings = FakeSettings()
        entries = [sources.BrowserConnectionEntry(key=f"wms::{n}", provider="wms", name=n, endpoint_summary=f"https://{n}.example")
                   for n in ("peta", "citra", "batas")]
        sources.ConnectedSourceStore(self.settings).save_policies({e.key: {"enabled": True, "writable": False} for e in entries})
        patcher = mock.patch.object(sources, "discover_qgis_browser_connections", lambda *_a, **_k: [
            sources.BrowserConnectionEntry(**vars(e)) for e in entries])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.dialog = load("ui.connections_dialog").BrowserConnectionsDialog(self.settings)
        self.addCleanup(self.dialog.deleteLater)

    def saved(self):
        self.dialog._on_save()
        return json.loads(self.settings.get(sources.ConnectedSourceStore.STORAGE_KEY))

    def test_disable_all_is_saved(self):
        self.dialog._disable_all()
        self.assertEqual({k: v["enabled"] for k, v in self.saved().items()}, {"wms::peta": False, "wms::citra": False, "wms::batas": False})

    def test_rows_hidden_by_the_filter_are_disabled_too(self):
        self.dialog._ed_search.setText("peta")
        self.dialog._disable_all()
        self.dialog._ed_search.setText("")
        self.assertFalse(any(v["enabled"] for v in self.saved().values()))

    def test_the_table_shows_them_off(self):
        self.dialog._disable_all()
        for row in range(self.dialog._table.rowCount()):
            self.assertFalse(self.dialog._table.cellWidget(row, 0).property("chk_widget").isChecked())


if __name__ == "__main__":
    unittest.main()
