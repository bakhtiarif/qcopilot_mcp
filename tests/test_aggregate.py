# SPDX-License-Identifier: GPL-2.0-or-later
"""C6: spatial_aggregate_smart keeps totals: nothing counted twice, nothing lost, codes are not summed."""
from __future__ import annotations

import unittest

from ._support import QgisTestCase, make_layer, square, start_processing

X, Y = 700000, 9300000


@unittest.skipUnless(start_processing(), "needs the QGIS Processing plugin")
class AggregateTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        make_layer("zona", [square(X, Y), square(X + 100, Y), square(X + 200, Y)], rows=[[1], [2], [3]], fields="zid:integer")

    def aggregate(self, join, **args):
        out = self.ok(self.call("spatial_aggregate_smart", target_layer="zona", join_layer=join, **args))
        layer = self.project.mapLayer(out["output_layer_id"])
        rows = {f["zid"]: {n: f[n] for n in layer.fields().names()} for f in layer.getFeatures()}
        return out, rows

    def test_a_polygon_across_two_zones_is_split_by_area(self):
        make_layer("persil", [square(X + 50, Y), square(X + 10, Y + 10, 20)], rows=[[1, 1000.0], [2, 500.0]],
                   fields="id:integer,pop:double")
        out, rows = self.aggregate("persil")
        self.assertEqual([rows[z]["pop_sum"] for z in (1, 2, 3)], [1000.0, 500.0, 0.0])
        check = out["totals_check"]["pop"]
        self.assertEqual((check["input"], check["output"], check["difference"]), (1500.0, 1500.0, 0.0))

    def test_a_point_on_a_border_is_counted_once(self):
        make_layer("sumur", [f"POINT({X + 100} {Y + 50})", f"POINT({X + 50} {Y + 50})"], rows=[[1, 10.0], [2, 5.0]],
                   fields="id:integer,debit:double")
        out, rows = self.aggregate("sumur")
        self.assertEqual(sum(rows[z]["debit_sum"] for z in (1, 2, 3)), 15.0)
        self.assertEqual(sum(rows[z]["join_count"] for z in (1, 2, 3)), 2)

    def test_lines_are_split_by_length_and_a_touch_is_not_counted(self):
        make_layer("jalan", [f"LINESTRING({X + 50} {Y + 50}, {X + 150} {Y + 50})", f"LINESTRING({X - 50} {Y + 50}, {X} {Y + 50})"],
                   rows=[[1, 20.0], [2, 7.0]], fields="id:integer,biaya:double")
        out, rows = self.aggregate("jalan")
        self.assertEqual([rows[z]["biaya_sum"] for z in (1, 2, 3)], [10.0, 10.0, 0.0])
        self.assertEqual(out["totals_check"]["biaya"]["difference"], -7.0)
        self.assertEqual(out["join_features_outside_all_zones"], 1)

    def test_codes_and_years_are_not_summed(self):
        make_layer("persil", [square(X + 10, Y + 10, 20)], rows=[[1, 2024, 3201, 5.0]],
                   fields="id:integer,tahun:integer,kode:integer,luas:double")
        out, rows = self.aggregate("persil")
        names = set(rows[1])
        self.assertNotIn("tahun_sum", names)
        self.assertNotIn("kode_sum", names)
        self.assertIn("luas_sum", names)
        self.assertTrue({"tahun", "kode", "id"} <= set(out["fields_not_aggregated"]))

    def test_largest_overlap_picks_the_zone_with_the_most_even_below_half(self):
        """A block split 40/35/25 used to go to no zone at all, because no part reached 50 %."""
        make_layer("petak", [square(X, Y, 40, 100), square(X + 40, Y, 35, 100), square(X + 75, Y, 25, 100)],
                   rows=[[1], [2], [3]], fields="zid:integer")
        make_layer("blok", [square(X, Y, 100)], rows=[[1, 9.0]], fields="id:integer,unit:double")
        out = self.ok(self.call("spatial_aggregate_smart", target_layer="petak", join_layer="blok", predicate="largest_overlap"))
        layer = self.project.mapLayer(out["output_layer_id"])
        self.assertEqual({f["zid"]: f["unit_sum"] for f in layer.getFeatures()}, {1: 9.0, 2: 0.0, 3: 0.0})

    def test_more_than_twenty_number_fields_are_all_used(self):
        names = [f"v{i}" for i in range(25)]
        make_layer("banyak", [square(X + 10, Y + 10, 20)], rows=[[1] + [1.0] * 25],
                   fields="id:integer," + ",".join(f"{n}:double" for n in names))
        out, rows = self.aggregate("banyak")
        self.assertEqual(sum(1 for n in names if f"{n}_sum" in rows[1]), 25)


if __name__ == "__main__":
    unittest.main()
