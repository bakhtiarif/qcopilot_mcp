# SPDX-License-Identifier: GPL-2.0-or-later
"""C8: the Field Calculator picks the type of a new field from all values, so decimals are not rounded away."""
from __future__ import annotations

import unittest

from ._support import QgisTestCase, make_layer, square, write_file


class NewFieldTypeTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.layer = make_layer("persil", [square(0, 0), square(200, 0), square(400, 0)], rows=[[1], [2], [3]])

    def values(self, layer, field):
        return [f[field] for f in layer.getFeatures()]

    def calc(self, expression, layer="persil", **args):
        return self.ok(self.call("calculate_field", layer=layer, field="hasil", expression=expression, **args))

    def test_a_first_value_of_zero_does_not_make_an_integer_field(self):
        self.calc('CASE WHEN "id" = 1 THEN 0 ELSE "id" * 1.2345 END')
        self.assertEqual(self.values(self.layer, "hasil"), [0, 2.469, 3.7035])
        self.assertTrue(self.layer.fields().field("hasil").isNumeric())
        self.assertNotIn(self.layer.fields().field("hasil").type(), _integer_types())

    def test_whole_numbers_stay_an_integer_field(self):
        self.calc('"id" * 2')
        self.assertIn(self.layer.fields().field("hasil").type(), _integer_types())

    def test_dates_make_a_date_field(self):
        self.calc("make_date(2024, 1, \"id\")")
        self.assertEqual(self.layer.fields().field("hasil").typeName().lower(), "date")

    def test_decimals_survive_saving_to_a_shapefile(self):
        path = write_file(self.layer, self.folder / "persil.shp", driver="ESRI Shapefile")
        layer = self.open_layer(path, "persil_shp")
        self.calc('CASE WHEN "id" = 1 THEN 0 ELSE "id" * 1.2345 END', layer=layer.id(), commit=True)
        reopened = self.open_layer(path, "lagi")
        self.assertEqual([round(v, 4) for v in self.values(reopened, "hasil")], [0, 2.469, 3.7035])


def _integer_types():
    from qgis.PyQt.QtCore import QVariant

    try:
        from qgis.PyQt.QtCore import QMetaType

        return {QMetaType.Type.Int, QMetaType.Type.LongLong, QVariant.Int, QVariant.LongLong}
    except (ImportError, AttributeError):
        return {QVariant.Int, QVariant.LongLong}


if __name__ == "__main__":
    unittest.main()
