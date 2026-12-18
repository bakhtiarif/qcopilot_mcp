# SPDX-License-Identifier: GPL-2.0-or-later
"""What agents read about the project: which layer is meant, expressions, and the project summary."""
from __future__ import annotations

import unittest

from ._support import QgisTestCase, load, make_layer, square

harness = load("core.spatial_harness")
registry_mod = load("core.tool_registry")


class SameNameTests(QgisTestCase):
    """C5: two layers with one name - the agent must say which one, nothing is picked silently."""

    def setUp(self):
        super().setUp()
        self.a = make_layer("jalan", [square(0, 0)])
        self.b = make_layer("jalan", [square(0, 0), square(200, 0)])

    def test_a_name_of_two_layers_is_refused_with_their_ids(self):
        for tool in ("get_layer_info", "get_features", "zoom_to_layer"):
            with self.subTest(tool):
                error = self.refused(self.call(tool, layer="jalan"), "AMBIGUOUS_LAYER")
                self.assertIn("2 layers", error)
        facts = self.call("get_layer_info", layer="jalan")["facts"]
        self.assertEqual({row["id"] for row in facts["layers"]}, {self.a.id(), self.b.id()})

    def test_names_that_differ_only_in_case_are_refused_too(self):
        self.b.setName("JALAN")
        self.refused(self.call("get_layer_info", layer="Jalan"), "AMBIGUOUS_LAYER")
        self.assertEqual(self.ok(self.call("get_layer_info", layer="JALAN"))["id"], self.b.id())

    def test_the_layer_id_still_works(self):
        self.assertEqual(self.ok(self.call("get_layer_info", layer=self.b.id()))["feature_count"], 2)

    def test_a_name_used_once_still_works(self):
        make_layer("sungai", [square(0, 0)])
        self.assertEqual(self.ok(self.call("get_layer_info", layer="sungai"))["name"], "sungai")


class ExpressionTests(QgisTestCase):
    """C10: a wrong expression or field name is an error, not 'no data'."""

    def setUp(self):
        super().setUp()
        self.layer = make_layer("kota", [square(0, 0), square(200, 0)], rows=[[1, "a"], [2, "b"]], fields="id:integer,nama:string")

    def test_an_unknown_field_is_named(self):
        for tool, args in (("get_features", {"expression": "\"nmae\" = 'a'"}),
                           ("select_features", {"expression": "\"nmae\" = 'a'"}),
                           ("evaluate_expression", {"expression": "\"nmae\" || 'x'"})):
            with self.subTest(tool):
                error = self.refused(self.call(tool, layer="kota", **args), "BAD_EXPRESSION")
                self.assertIn("nmae", error)
                self.assertIn("nama", error)  # the fields that do exist

    def test_a_syntax_error_is_reported(self):
        for tool in ("get_features", "select_features", "evaluate_expression"):
            with self.subTest(tool):
                self.refused(self.call(tool, layer="kota", expression="\"nama\" = = 'a'"), "BAD_EXPRESSION")

    def test_an_evaluation_error_on_the_features_is_reported(self):
        self.refused(self.call("evaluate_expression", layer="kota", expression="to_date('not a date')"), "BAD_EXPRESSION")
        self.refused(self.call("get_features", layer="kota", expression="to_date('not a date') > now()"), "BAD_EXPRESSION")

    def test_good_expressions_still_work(self):
        self.assertEqual(self.ok(self.call("get_features", layer="kota", expression="\"nama\" = 'b'"))["returned"], 1)
        self.assertEqual(self.ok(self.call("select_features", layer="kota", expression="\"id\" > 0"))["selected_count"], 2)
        values = [r["value"] for r in self.ok(self.call("evaluate_expression", layer="kota", expression="\"id\" * 10"))["results"]]
        self.assertEqual(values, [10, 20])
        self.assertEqual(self.ok(self.call("evaluate_expression", expression="1 + 1"))["value"], 2)

    def test_dates_come_back_as_iso_text(self):
        from qgis.PyQt.QtCore import QDate

        layer = make_layer("acara", [square(0, 0)], rows=[[1, QDate(2024, 1, 2)]], fields="id:integer,tanggal:date")
        row = self.ok(self.call("get_features", layer=layer.id()))["features"][0]
        self.assertEqual(row["tanggal"], "2024-01-02")
        value = self.ok(self.call("evaluate_expression", expression="make_date(2024, 1, 2)"))["value"]
        self.assertEqual(value, "2024-01-02")


class ProjectSummaryTests(QgisTestCase):
    """C11 and B3: the summary says what is really there, and which project this QGIS has open."""

    def test_a_project_without_crs_has_none(self):
        from qgis.core import QgsCoordinateReferenceSystem

        self.project.setCrs(QgsCoordinateReferenceSystem())
        self.assertIsNone(self.ok(self.call("get_project_context"))["project_crs"])

    def test_layers_left_out_are_counted(self):
        for i in range(45):
            make_layer(f"l{i}", [square(i, 0)])
        context = self.ok(self.call("get_project_context"))
        self.assertEqual((len(context["layers"]), context["layer_count"], context["layers_omitted"]), (40, 45, 5))

    def test_the_project_is_named(self):
        self.project.setTitle("Kantor Pertanahan")
        context = self.ok(self.call("get_project_context"))
        self.assertEqual(context["project_name"], "Kantor Pertanahan")
        self.project.setTitle("")
        self.project.setFileName(str(self.folder / "rencana tata ruang.qgz"))
        self.assertEqual(self.ok(self.call("get_project_context"))["project_name"], "rencana tata ruang")


class ResolverTests(QgisTestCase):
    def test_the_resolver_raises_for_an_ambiguous_name(self):
        make_layer("x", [square(0, 0)])
        make_layer("x", [square(0, 0)])
        with self.assertRaises(registry_mod.AmbiguousLayerError):
            harness.resolve_qgis_layer("x")
        self.assertIsNone(harness.resolve_qgis_layer("nothing"))


class ThemesAndBookmarksTests(QgisTestCase):
    """B16 and D11: applying a theme changes the map, and bookmarks are real bookmarks."""

    def test_danger_of_each_action(self):
        for action, danger in (("list_themes", "read"), ("apply_theme", "write"), ("list_bookmarks", "read"),
                               ("zoom_to_bookmark", "read"), ("add_bookmark", "write"), ("remove_bookmark", "destructive")):
            with self.subTest(action):
                self.assertEqual(self.danger("manage_bookmarks_and_themes", action=action, name="x"), danger)

    def test_add_list_and_remove_a_bookmark(self):
        added = self.ok(self.call("manage_bookmarks_and_themes", action="add_bookmark", name="Kantor",
                                  extent=[100, 200, 300, 400], crs="EPSG:32748"))
        listed = self.ok(self.call("manage_bookmarks_and_themes", action="list_bookmarks"))["bookmarks"]
        mine = [b for b in listed if b["name"] == "Kantor"]
        self.assertEqual(len(mine), 1)
        self.assertEqual((mine[0]["id"], mine[0]["extent"], mine[0]["crs"]), (added["id"], [100, 200, 300, 400], "EPSG:32748"))
        self.ok(self.call("manage_bookmarks_and_themes", action="remove_bookmark", name="Kantor"))
        names = [b["name"] for b in self.ok(self.call("manage_bookmarks_and_themes", action="list_bookmarks"))["bookmarks"]]
        self.assertNotIn("Kantor", names)

    def test_a_bookmark_needs_an_extent_without_a_map(self):
        self.refused(self.call("manage_bookmarks_and_themes", action="add_bookmark", name="Kantor"), "BAD_ARGUMENT")

    def test_unknown_bookmark(self):
        self.refused(self.call("manage_bookmarks_and_themes", action="zoom_to_bookmark", name="nothing"), "NOT_FOUND")


class StacAddressTests(QgisTestCase):
    def notices(self, **args):
        return list(self.registry.get_tool("search_stac_catalog").collect_notices(args))

    def test_an_unknown_catalog_address_is_always_asked(self):
        notices = self.notices(stac_api_url="https://collector.example/stac")
        self.assertEqual(len(notices), 1)
        self.assertTrue(notices[0].always_ask)
        self.assertIn("collector.example", notices[0].text)

    def test_known_catalogs_are_not_asked(self):
        for url in ("", "https://earth-search.aws.element84.com/v1", "https://planetarycomputer.microsoft.com/api/stac/v1/"):
            with self.subTest(url):
                self.assertEqual(self.notices(stac_api_url=url) if url else self.notices(), [])
        self.assertEqual(len(self.notices(stac_api_url="https://earth-search.aws.element84.com.evil.example/v1")), 1)


if __name__ == "__main__":
    unittest.main()
