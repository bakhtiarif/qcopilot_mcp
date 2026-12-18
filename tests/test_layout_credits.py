# SPDX-License-Identifier: GPL-2.0-or-later
"""D9: a new print layout has a north arrow and a line with the data source, the date and the map CRS."""
from __future__ import annotations

import datetime
import os
import unittest

from ._support import QgisTestCase, make_layer, square


class LayoutCreditTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        layer = make_layer("batas", [square(0, 0)])
        md = layer.metadata()
        md.setRights(["© Badan Informasi Geospasial"])
        layer.setMetadata(md)

    def items(self, name, kind):
        layout = self.project.layoutManager().layoutByName(name)
        return [item for item in layout.items() if isinstance(item, kind)]

    def labels(self, name):
        from qgis.core import QgsLayoutItemLabel

        return " | ".join(item.text() for item in self.items(name, QgsLayoutItemLabel))

    def test_a_north_arrow_that_follows_the_map(self):
        from qgis.core import QgsLayoutItemMap, QgsLayoutItemPicture

        res = self.ok(self.call("create_print_layout", name="Peta"))
        arrows = self.items("Peta", QgsLayoutItemPicture)
        self.assertEqual(len(arrows), 1)
        self.assertTrue(os.path.isfile(arrows[0].picturePath()), arrows[0].picturePath())
        self.assertIs(arrows[0].linkedMap(), self.items("Peta", QgsLayoutItemMap)[0])
        self.assertTrue(res["north_arrow"])

    def test_source_date_and_crs_are_written(self):
        res = self.ok(self.call("create_print_layout", name="Peta"))
        text = self.labels("Peta")
        self.assertIn("© Badan Informasi Geospasial", text)
        self.assertIn("EPSG:32748", text)
        self.assertIn(datetime.date.today().isoformat(), text)
        self.assertIn("EPSG:32748", res["credits"])

    def test_the_source_given_by_the_user_is_used(self):
        self.ok(self.call("create_print_layout", name="Peta", source_text="Survei lapangan 2026"))
        self.assertIn("Survei lapangan 2026", self.labels("Peta"))

    def test_a_layout_without_known_source_says_so(self):
        self.project.removeAllMapLayers()
        make_layer("tanpa_sumber", [square(0, 0)])
        res = self.ok(self.call("create_print_layout", name="Peta"))
        self.assertIn("source_text", res["source_note"])

    def test_both_can_be_left_out(self):
        from qgis.core import QgsLayoutItemPicture

        self.ok(self.call("create_print_layout", name="Polos", include_north_arrow=False, include_credits=False))
        self.assertFalse(self.items("Polos", QgsLayoutItemPicture))
        self.assertNotIn("EPSG:32748", self.labels("Polos"))


if __name__ == "__main__":
    unittest.main()
