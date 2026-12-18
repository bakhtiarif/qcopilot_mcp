# SPDX-License-Identifier: GPL-2.0-or-later
"""GeoQC: no silent losses, no PASS for half a check, no invented problems, thresholds as the user gave them."""
from __future__ import annotations

import hashlib
import math
import threading
import unittest
from unittest import mock

from ._support import REPO, QgisTestCase, load, make_layer, square, tables, write_file

X, Y = 700000, 9200000
# three neighbours in degrees: B and C share a corner halfway along the straight west side of A
NEIGHBOURS = (
    "POLYGON((106 -6.5,106.5 -6.5,106.5 -6,106 -6,106 -6.5))",
    "POLYGON((105.5 -6.5,106 -6.5,106 -6.25,105.5 -6.25,105.5 -6.5))",
    "POLYGON((105.5 -6.25,106 -6.25,106 -6,105.5 -6,105.5 -6.25))",
)


def grid(n, size=10, per_row=200):
    return [square(X + (i % per_row) * 20, Y + (i // per_row) * 20, size) for i in range(n)]


def ring(x, y, outer, inner):
    """Two L-shaped polygons that enclose a square hole in the middle."""
    a, b = (outer - inner) / 2, (outer + inner) / 2
    p = [(0, 0), (outer, 0), (outer, outer), (b, b), (b, a), (a, a), (0, 0)]
    q = [(0, 0), (a, a), (a, b), (b, b), (outer, outer), (0, outer), (0, 0)]
    return ["POLYGON((" + ",".join(f"{x + i} {y + j}" for i, j in part) + "))" for part in (p, q)]


class GeoqcCase(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.module = load("tools.geoqc_tools")

    def audit(self, layer, **args):
        return self.ok(self.call("geoqc_audit_layer", layer=layer, **args))

    def repair(self, layer, **args):
        result = self.ok(self.call("geoqc_repair_safely", layer=layer, **args))
        self.output = self.project.mapLayer(result["output_layer_id"])
        self.assertTrue(self.output.isValid())
        return result

    def codes(self, result):
        return sorted({i["code"] for i in result["issues"]})

    def shapes(self, layer=None):
        return [f.geometry().asWkt(3) for f in (layer or self.output).getFeatures()]

    def status(self):
        return [f["geoqc_status"] for f in self.output.getFeatures()]

    def cancel(self):
        compat, event = load("core.compat"), threading.Event()
        event.set()
        compat.set_active_cancel_event(event)
        self.addCleanup(compat.set_active_cancel_event, None)


class CompleteCheckTests(GeoqcCase):
    """PASS means that everything was checked."""

    def test_feature_limit_gives_partial(self):
        shapes = grid(150)
        shapes[140] = shapes[139]
        make_layer("parcels", shapes)
        result = self.audit("parcels", max_features=100)
        self.assertEqual((result["verdict"], result["feature_count"], result["features_total"]), ("PARTIAL", 100, 150))
        self.assertRegex(" ".join(result["partial_reasons"]), r"100 .*150")
        result = self.audit("parcels")
        self.assertEqual((result["verdict"], result["feature_count"]), ("FAIL", 150))
        self.assertNotIn("partial_reasons", result)

    def test_an_error_in_the_checked_part_is_still_a_fail(self):
        shapes = grid(150)
        shapes[40] = shapes[39]
        make_layer("parcels", shapes)
        result = self.audit("parcels", max_features=100)
        self.assertEqual(result["verdict"], "FAIL")
        self.assertTrue(result["partial_reasons"])

    def test_exactly_the_limit_is_complete(self):
        make_layer("parcels", grid(100))
        self.assertEqual(self.audit("parcels", max_features=100)["verdict"], "PASS")

    def test_default_limit_is_the_documented_one(self):
        make_layer("wells", [f"POINT({X + i % 200} {Y + i // 200})" for i in range(20050)])
        result = self.audit("wells")
        self.assertEqual((result["feature_count"], result["verdict"]), (20050, "PASS"))
        text = self.registry.get_tool("geoqc_audit_layer").parameters["properties"]["max_features"]["description"]
        self.assertIn("50000", text)

    def test_skipped_gap_check_gives_partial(self):
        make_layer("villages", [square(X + i * 100, Y) for i in range(4)])
        self.assertEqual(self.audit("villages", preset="batas-administrasi")["verdict"], "PASS")
        with mock.patch.object(self.module, "_MAX_GAP_VERTICES", 19):
            result = self.audit("villages", preset="batas-administrasi")
        self.assertEqual(result["verdict"], "PARTIAL")
        self.assertIn("gap", " ".join(result["partial_reasons"]).lower())

    def test_reference_layer_limit_gives_partial(self):
        make_layer("forest", grid(150))
        args = {"preset": "konsesi-kawasan-hutan", "reference_layer": "forest"}
        make_layer("concession", [square(X, Y + 50), square(X + 2900, Y - 150)])  # on both sides of the forest
        self.assertEqual(self.audit("concession", **args)["verdict"], "PASS")
        result = self.audit("concession", **args, max_features=100)
        self.assertEqual(result["verdict"], "PARTIAL")
        self.assertIn("forest", " ".join(result["partial_reasons"]))
        make_layer("far", [square(X + 5000, Y)])  # reference features elsewhere do not matter
        self.assertEqual(self.audit("far", **args, max_features=100)["verdict"], "PASS")

    def test_a_reference_layer_without_crs_is_refused(self):
        make_layer("concession", [square(X, Y)])
        make_layer("forest", [square(X, Y)], crs="")
        args = {"preset": "konsesi-kawasan-hutan", "reference_layer": "forest"}
        self.assertIn("forest", self.refused(self.call("geoqc_audit_layer", layer="concession", **args), "INVALID_CRS"))

    def test_a_layer_full_of_problems_gives_partial(self):
        make_layer("double", [square(X + (i // 2) * 200, Y) for i in range(40)])
        with mock.patch.object(self.module, "_MAX_ISSUES", 5):
            result = self.audit("double", preset="batas-administrasi")
        self.assertIn("stopped after 5 problems", " ".join(result["partial_reasons"]))

    def test_a_table_has_nothing_to_check(self):
        from qgis.core import QgsVectorLayer

        self.project.addMapLayer(QgsVectorLayer("None?field=id:integer", "owners", "memory"))
        for tool in ("geoqc_audit_layer", "geoqc_repair_safely"):
            self.refused(self.call(tool, layer="owners"), "NO_GEOMETRY")

    def test_cancel_is_not_a_result(self):
        make_layer("parcels", grid(5))
        self.cancel()
        self.refused(self.call("geoqc_audit_layer", layer="parcels"), "CANCELLED")
        self.refused(self.call("geoqc_repair_safely", layer="parcels"), "CANCELLED")
        self.refused(self.call("geoqc_audit_folder", folder_path="data"), "CANCELLED")
        self.assertEqual(len(self.project.mapLayers()), 1)

    def test_instructions_explain_partial(self):
        rules = [line for p in (REPO / "core").glob("*.py") for line in p.read_text(encoding="utf-8").splitlines()
                 if "GeoQC: decide by the audit" in line]
        self.assertTrue(rules)
        for line in rules:
            self.assertIn("PARTIAL", line)
        for tool in ("geoqc_audit_layer", "geoqc_audit_folder"):
            self.assertIn("PARTIAL", self.registry.get_tool(tool).description)


class FolderAuditTests(GeoqcCase):
    def row(self, result, name):
        return next(d for d in result["datasets"] if d["dataset"].endswith(name))

    def test_more_than_2500_features(self):
        shapes = grid(2600)
        shapes[2550] = shapes[2549]
        write_file(make_layer("parcels", shapes, add=False), self.folder / "a.gpkg")
        result = self.ok(self.call("geoqc_audit_folder", folder_path="data"))
        self.assertEqual(self.row(result, "parcels")["verdict"], "FAIL")
        result = self.ok(self.call("geoqc_audit_folder", folder_path="data", max_features=1000))
        self.assertEqual(self.row(result, "parcels")["verdict"], "PARTIAL")
        summary = result["crs_and_gate_summary"]
        self.assertEqual((summary["passed_datasets"], summary["failed_datasets"], summary["partial_datasets"]), (0, 0, 1))

    def test_more_than_ten_tables(self):
        for i in range(12):
            write_file(make_layer(f"t{i}", grid(2), add=False), self.folder / "a.gpkg")
        result = self.ok(self.call("geoqc_audit_folder", folder_path="data"))
        self.assertEqual(len(result["datasets"]), 12)
        self.assertEqual(result["crs_and_gate_summary"]["datasets_not_scanned"], 0)

    def test_what_was_not_scanned_is_reported(self):
        for name in ("a", "b", "c"):
            write_file(make_layer(name, grid(2), add=False), self.folder / f"{name}.gpkg")
        (self.folder / "broken.geojson").write_text("{not a map")
        result = self.ok(self.call("geoqc_audit_folder", folder_path="data", max_datasets=2))
        self.assertEqual((len(result["datasets"]), result["crs_and_gate_summary"]["datasets_not_scanned"]), (2, 2))
        (self.folder / "settings.json").write_text('{"theme": "dark"}')  # this is no map at all
        result = self.ok(self.call("geoqc_audit_folder", folder_path="data"))
        self.assertEqual((len(result["datasets"]), result["unreadable_files"]), (3, ["broken.geojson"]))
        for name in self.files():  # no file stays in use
            (self.folder / name).rename(self.folder / f"moved_{name}")


class TrueProblemTests(GeoqcCase):
    """Only real problems, at the place where they are."""

    def test_neighbours_in_degrees_do_not_overlap(self):
        make_layer("districts", NEIGHBOURS, crs="EPSG:4326")
        for preset in ("auto", "batas-administrasi"):
            with self.subTest(preset=preset):
                result = self.audit("districts", preset=preset)
                self.assertEqual([c for c in self.codes(result) if c.startswith("TOP")], [])
                self.assertEqual(result["verdict"], "PASS")
        self.repair("districts", mode="coverage")
        self.assertEqual(self.status(), ["unchanged"] * 3)

    def test_overlap_in_degrees_is_found_and_measured_in_metres(self):
        make_layer("districts", [square(106, -6.5, 0.01), square(106.009, -6.5, 0.01)], crs="EPSG:4326")
        issue = next(i for i in self.audit("districts")["issues"] if i["code"] == "TOP-NO_OVERLAP")
        width = 0.001 * 111320 * math.cos(math.radians(6.495))
        self.assertAlmostEqual(issue["metric_value"] / (width * 0.01 * 110578), 1, delta=0.01)
        self.assertRegex(issue["pin_wkt"], r"^POINT \(106\.009\d* -6\.49\d*\)$")

    def test_road_end_on_a_long_straight_road_in_degrees(self):
        make_layer("roads", ["LINESTRING(106 -6,107 -7)", "LINESTRING(106.5 -6.5,106.6 -6.4)"], crs="EPSG:4326")
        loose = [i["pin_wkt"] for i in self.audit("roads", preset="jalan")["issues"] if i["category"] == "network"]
        self.assertEqual(sorted(loose), ["POINT (106 -6)", "POINT (106.6 -6.4)", "POINT (107 -7)"])  # the junction is joined

    def test_small_road_gap_in_degrees_is_measured_in_metres(self):
        gap = 1.5 / 110578
        make_layer("roads", ["LINESTRING(106 -6,106.01 -6)", f"LINESTRING(106.005 {-6 + gap},106.005 -5.99)"], crs="EPSG:4326")
        issue = next(i for i in self.audit("roads", preset="jalan")["issues"] if i["code"] == "ROAD-UNDERSHOOT_OVERSHOOT")
        self.assertAlmostEqual(issue["metric_value"], 1.5, delta=0.01)

    def test_a_boundary_shared_with_a_layer_in_another_crs_only_touches(self):
        from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry

        degrees = QgsCoordinateReferenceSystem("EPSG:4326")
        shape = QgsGeometry.fromWkt(square(X + 99.9995, Y))  # 0.5 mm is all that remains of some conversions
        shape.transform(QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:32748"), degrees, self.project))
        make_layer("forest", [shape.asWkt(14)], crs="EPSG:4326")
        make_layer("concession", [square(X, Y), square(X, Y + 200, 101, 100)])
        args = {"preset": "konsesi-kawasan-hutan", "reference_layer": "forest"}
        found = [(i["feature_id"], i["severity"]) for i in self.audit("concession", **args)["issues"]]
        self.assertEqual(found, [(1, "warning")])
        make_layer("inside", [square(X, Y, 100.5, 100)])
        self.assertEqual([i["severity"] for i in self.audit("inside", **args)["issues"]], ["error"])

    def test_one_part_is_no_multipart_road(self):
        # the type of every line from a Shapefile is MultiLineString
        one, other = f"({X} {Y},{X + 50} {Y})", f"({X} {Y + 90},{X + 50} {Y + 90})"
        for parts, expected in ((one, False), (f"{one},{other}", True)):
            layer = make_layer("roads", [f"MULTILINESTRING({parts})"])
            self.assertEqual("TOP-MULTIPART_GEOMETRY" in self.codes(self.audit(layer.id(), preset="jalan")), expected, parts)

    def test_a_roundabout_has_no_loose_ends(self):
        circle = [(X + 20 * math.cos(a * math.pi / 8), Y + 20 * math.sin(a * math.pi / 8)) for a in range(16)]
        line = "LINESTRING(" + ",".join(f"{x!r} {y!r}" for x, y in circle + circle[:1]) + ")"
        make_layer("roads", [line, f"LINESTRING({circle[8][0]!r} {circle[8][1]!r},{X - 90} {Y})"])
        loose = [i["pin_wkt"] for i in self.audit("roads", preset="jalan")["issues"] if i["category"] == "network"]
        self.assertEqual(loose, [f"POINT ({X - 90} {Y})"])

    def test_a_vertical_edge_is_not_a_duplicate_vertex(self):
        make_layer("walls", [f"LINESTRING Z({X} {Y} 0,{X} {Y} 5,{X + 9} {Y} 5)", f"LINESTRING Z({X} {Y} 0,{X} {Y} 0,{X + 9} {Y} 5)"], kind="LineStringZ")
        found = [i["feature_id"] for i in self.audit("walls")["issues"] if i["code"] == "GEO-DUPLICATE_VERTEX"]
        self.assertEqual(found, [2])
        self.repair("walls")
        self.assertEqual(self.status(), ["unchanged", "repaired"])

    def test_lengths_in_feet_are_converted(self):
        make_layer("parcels", [square(1000000, 200000, 1.5)], crs="EPSG:2263")
        issue = next(i for i in self.audit("parcels")["issues"] if i["code"] == "TOP-MINIMUM_AREA")
        self.assertAlmostEqual(issue["metric_value"], (1.5 * 0.3048006) ** 2, places=4)

    def test_a_loop_has_no_duplicate_vertex(self):
        loop = f"LINESTRING({X} {Y},{X + 10} {Y},{X + 10} {Y + 10},{X} {Y + 10},{X} {Y},{X - 10} {Y})"
        make_layer("loop", [loop])
        self.assertNotIn("GEO-DUPLICATE_VERTEX", self.codes(self.audit("loop")))
        make_layer("repeat", [f"LINESTRING({X} {Y},{X + 10} {Y},{X + 10} {Y},{X + 20} {Y})"])
        self.assertIn("GEO-DUPLICATE_VERTEX", self.codes(self.audit("repeat")))
        make_layer("points", [f"MULTIPOINT(({X} {Y}),({X + 5} {Y}),({X} {Y}))"], kind="MultiPoint")
        self.assertIn("GEO-DUPLICATE_VERTEX", self.codes(self.audit("points")))

    def test_identical_features_far_apart_in_the_list(self):
        shapes = [square(106 + i * 0.002, -6, 0.001) for i in range(4)]
        make_layer("parcels", [*shapes, shapes[2]], crs="EPSG:4326")
        pairs = [(i["related_feature_id"], i["feature_id"]) for i in self.audit("parcels")["issues"] if i["code"] == "TOP-SPATIAL_DUPLICATE"]
        self.assertEqual(pairs, [(3, 5)])

    def test_issue_layer_holds_every_issue(self):
        make_layer("double", [square(X + (i // 2) * 200, Y) for i in range(400)])
        result = self.audit("double", create_issue_layer=True)
        self.assertEqual((result["total_issues"], len(result["issues"]), result["issues_truncated"]), (400, 120, True))
        self.assertEqual(result["pinned_features"], 400)
        self.assertEqual(result["issues"][0]["severity"], "error")  # the worst ones come first

    def test_nothing_is_pinned_at_zero(self):
        make_layer("parcels", [square(X, Y), None, square(X, Y)], kind="Polygon", crs="")
        result = self.audit("parcels", create_issue_layer=True)
        pins = self.project.mapLayer(result["issue_layer_id"])
        self.assertGreater(pins.featureCount(), 0)
        for f in pins.getFeatures():
            self.assertTrue(f.geometry().boundingBox().xMinimum() >= X, f["code"])
        empty = next(i for i in result["issues"] if i["code"] == "GEO-EMPTY_GEOMETRY")
        self.assertEqual(empty["pin_wkt"], "")

    def test_pins_use_the_layer_crs(self):
        make_layer("double", [square(106, -6, 0.01)] * 2, crs="EPSG:4326")
        result = self.audit("double", create_issue_layer=True)
        extent = self.project.mapLayer(result["issue_layer_id"]).extent()
        self.assertTrue(106 <= extent.xMinimum() <= extent.xMaximum() <= 106.01, extent.toString())


class RepairTests(GeoqcCase):
    def test_every_feature_is_kept(self):
        make_layer("wells", [f"POINT({X + i % 200} {Y + i // 200})" for i in range(30050)])
        self.assertEqual(self.repair("wells")["output_features"], 30050)

    def test_a_layer_that_is_too_large_is_refused(self):
        make_layer("parcels", grid(5))
        with mock.patch.object(self.module, "_MAX_REPAIR_FEATURES", 4):
            self.refused(self.call("geoqc_repair_safely", layer="parcels"), "TOO_MANY_FEATURES")
        self.assertEqual(len(self.project.mapLayers()), 1)

    def test_the_source_is_never_overwritten(self):
        path = self.folder / "src.gpkg"
        write_file(make_layer("parcels", grid(3), add=False), path)
        write_file(make_layer("rivers", grid(2), add=False), path)
        self.open_layer(path, "parcels", "parcels")
        before = hashlib.sha256(path.read_bytes()).hexdigest()
        args = {"layer": "parcels", "output_path": "src.gpkg"}
        for overwrite in (False, True):
            self.refused(self.call("geoqc_repair_safely", **args, output_name="Parcels", overwrite=overwrite), "SOURCE_IS_TARGET")
        self.refused(self.call("geoqc_repair_safely", **args, output_name="rivers"), "FILE_EXISTS")
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), before)
        self.repair("parcels", output_path="src.gpkg")
        self.assertEqual(tables(path), {"parcels": 3, "rivers": 2, "parcels_geoqc_clean": 3})

    def test_only_geopackage_output(self):
        make_layer("parcels", grid(2))
        self.refused(self.call("geoqc_repair_safely", layer="parcels", output_path="a.shp"), "UNSUPPORTED_FORMAT")
        self.assertEqual((self.files(), len(self.project.mapLayers())), ([], 1))

    def test_second_run_replaces_the_first_result(self):
        make_layer("parcels", grid(3))
        first = self.repair("parcels", output_path="clean.gpkg")["output_layer_id"]
        self.refused(self.call("geoqc_repair_safely", layer="parcels", output_path="clean.gpkg"), "FILE_EXISTS")
        second = self.repair("parcels", output_path="clean.gpkg", overwrite=True)["output_layer_id"]
        self.assertEqual((second, len(self.project.mapLayers())), (first, 2))
        self.assertEqual(self.output.featureCount(), 3)

    def test_repairing_a_result_again_keeps_one_status_column(self):
        make_layer("parcels", grid(3))
        self.repair("parcels", output_name="one")
        fields = [f.name() for f in self.output.fields()]
        self.repair("one", output_name="two")
        self.assertEqual([f.name() for f in self.output.fields()], fields)
        self.assertEqual(self.status(), ["unchanged"] * 3)

    def test_unknown_mode_and_bad_numbers_are_refused(self):
        make_layer("parcels", grid(2))
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 9} {Y})"])
        for layer, mode, code in (("parcels", "deep", "BAD_ARGUMENT"), ("parcels", "roads", "INVALID_MODE"), ("roads", "coverage", "INVALID_MODE")):
            self.refused(self.call("geoqc_repair_safely", layer=layer, mode=mode), code)
        for name in ("max_shape_shift", "gap_area_threshold", "road_snap_tolerance"):
            for value in (-1, "wide", float("nan")):
                with self.subTest(name=name, value=value):
                    self.assertIn(name, self.refused(self.call("geoqc_repair_safely", layer="parcels", **{name: value}), "BAD_ARGUMENT"))

    def test_zero_thresholds_are_honoured(self):
        parts = [square(X, Y, 100), square(X + 300, Y, 0.5)]
        make_layer("parts", ["MULTIPOLYGON(" + ",".join(p[len("POLYGON"):] for p in parts) + ")"])
        self.repair("parts", mode="intrinsic", max_shape_shift=1000)
        self.assertEqual((self.status(), self.output.getFeature(1).geometry().constGet().partCount()), (["repaired"], 1))
        self.repair("parts", mode="intrinsic", max_shape_shift=1000, sliver_area_threshold=0)
        self.assertEqual((self.status(), self.output.getFeature(1).geometry().constGet().partCount()), (["unchanged"], 2))
        for limit in ({"max_shape_shift": 0}, {"max_shape_shift": 1000, "max_relative_area_change": 0}):
            with self.subTest(**limit):
                result = self.repair("parts", mode="intrinsic", **limit)
                self.assertEqual((self.status(), result["flagged_for_human_review"]), (["flagged"], 1))

    def test_gap_threshold(self):
        make_layer("villages", ring(X, Y, 100, 2))
        self.repair("villages", mode="coverage", gap_area_threshold=0)
        self.assertEqual(self.status(), ["unchanged", "unchanged"])
        self.repair("villages", mode="coverage")
        self.assertEqual(sorted(self.status()), ["repaired", "unchanged"])
        self.assertAlmostEqual(sum(f.geometry().area() for f in self.output.getFeatures()), 100 * 100, places=3)

    def test_a_polygon_inside_a_gap_is_not_covered(self):
        make_layer("villages", [*ring(X, Y, 100, 4), square(X + 49, Y + 49, 2)])
        gap = next(i for i in self.audit("villages", preset="batas-administrasi")["issues"] if i["code"] == "TOP-ENCLOSED_GAP")
        self.assertAlmostEqual(gap["metric_value"], 16 - 4, places=3)
        self.repair("villages", mode="coverage", gap_area_threshold=13)
        self.assertEqual(sorted(self.status()), ["repaired", "unchanged", "unchanged"])
        left = self.codes(self.audit(self.output.id(), preset="batas-administrasi"))
        self.assertFalse({"TOP-ENCLOSED_GAP", "TOP-NO_OVERLAP"} & set(left), left)

    def test_a_gap_whose_corners_lie_beside_the_neighbours_is_filled(self):
        # after the overlaps are cut off, every corner of the gap is a rounding error away from the next polygon
        make_layer("villages", [
            "POLYGON((699957.6 9199949.3,700056.9 9199959.8,700052.4 9200004.4,699942.6 9200003.8,699957.6 9199949.3))",
            "POLYGON((700040.8 9199988.4,700040.5 9200052.1,699997.7 9200054.3,700002.4 9199980.5,700040.8 9199988.4))",
            "POLYGON((699959.7 9199988.6,699947.9 9200049.9,699999.3 9200040.3,699997.2 9199982.5,699959.7 9199988.6))"])
        options = {"mode": "coverage", "gap_area_threshold": 500, "max_shape_shift": 50, "max_relative_area_change": 0.5}
        self.repair("villages", **options)
        self.assertEqual(self.audit(self.output.id(), preset="batas-administrasi")["issues"], [])
        self.assertEqual([f.geometry().constGet().partCount() for f in self.output.getFeatures()], [1, 1, 1])
        with mock.patch.object(self.module, "with_gap", return_value=None):
            self.assertIn("was not filled", self.repair("villages", **options)["review_items"][0]["reason"])

    def test_a_gap_that_appears_after_filling_another_one_is_filled_too(self):
        make_layer("villages", [
            "POLYGON((699954.3 9199954.6,700049.3 9199940.8,700041.8 9199994.4,699958.6 9200000.9,699954.3 9199954.6))",
            "POLYGON((700051.4 9199995.8,700057.2 9200042.5,700006.9 9200050,700001.4 9199995.2,700051.4 9199995.8))",
            "POLYGON((699954.4 9199999.3,699942.6 9200048.1,700008 9200040.2,699992.1 9199989.4,699954.4 9199999.3))",
            "POLYGON((699946.7 9200042.5,700040.3 9200040.7,700059.4 9200088.2,699946.4 9200089.1,699946.7 9200042.5))"])
        self.repair("villages", mode="coverage", gap_area_threshold=500, max_shape_shift=50, max_relative_area_change=0.5)
        self.assertEqual(self.audit(self.output.id(), preset="batas-administrasi")["issues"], [])

    def test_a_shape_that_does_not_merge_cleanly_is_not_used(self):
        from qgis.core import QgsGeometry

        with_gap, shape = load("core.qc_geometry").with_gap, QgsGeometry.fromWkt(square(X, Y))
        gaps = {"next to it": square(X + 100, Y, 5), "elsewhere": square(X + 200, Y, 5), "on top of it": square(X + 98, Y, 5),
                "bow tie": f"POLYGON(({X + 100} {Y},{X + 110} {Y + 10},{X + 110} {Y},{X + 100} {Y + 10},{X + 100} {Y}))"}
        merged = {name: with_gap(shape, QgsGeometry.fromWkt(wkt), (1.0, 1.0)) for name, wkt in gaps.items()}
        self.assertAlmostEqual(merged.pop("next to it").area(), 100 * 100 + 25, places=6)
        self.assertEqual(set(merged.values()), {None}, merged)

    def test_one_refused_gap_does_not_stop_the_others(self):
        # one polygon with two gaps next to it: the small one fits the limits, the long one does not
        make_layer("villages", [
            f"POLYGON(({X} {Y},{X + 200} {Y},{X + 200} {Y + 50},{X + 152} {Y + 50},{X + 150} {Y + 48},{X + 148} {Y + 50},{X + 52} {Y + 50},{X + 50} {Y + 40},{X + 48} {Y + 50},{X} {Y + 50},{X} {Y}))",
            f"POLYGON(({X} {Y + 50},{X + 200} {Y + 50},{X + 200} {Y + 100},{X} {Y + 100},{X} {Y + 50}))"])
        result = self.repair("villages", mode="coverage", gap_area_threshold=50)
        self.assertEqual((self.status(), result["flagged_for_human_review"]), (["repaired", "unchanged"], 1))
        self.assertIn("20.000 m²", result["review_items"][0]["reason"])
        self.assertAlmostEqual(self.output.getFeature(1).geometry().area(), 200 * 50 - 20, places=3)

    def test_a_filled_gap_gets_the_heights_around_it(self):
        flat = [w.replace("POLYGON((", "POLYGON Z((").replace(",", " 50,").replace("))", " 50))") for w in ring(X, Y, 100, 2)]
        make_layer("villages", flat, kind="PolygonZ")
        self.repair("villages", mode="coverage")
        self.assertEqual(sorted(self.status()), ["repaired", "unchanged"])
        self.assertEqual({p.z() for f in self.output.getFeatures() for p in f.geometry().vertices()}, {50.0})

    def test_skipped_gap_filling_is_reported(self):
        make_layer("villages", ring(X, Y, 100, 2))
        with mock.patch.object(self.module, "_MAX_GAP_VERTICES", 13):
            result = self.repair("villages", mode="coverage")
        self.assertIn("gap", " ".join(result["warnings"]).lower())

    def test_coverage_removes_overlaps_also_in_degrees(self):
        make_layer("metres", [square(X, Y), square(X + 99, Y)])
        make_layer("degrees", [square(106, -6, 0.001), square(106.00099, -6, 0.001)], crs="EPSG:4326")
        for name in ("metres", "degrees"):
            with self.subTest(name=name):
                self.assertIn("TOP-NO_OVERLAP", self.codes(self.audit(name)))
                result = self.repair(name, mode="coverage")
                self.assertEqual(self.status(), ["unchanged", "repaired"])
                self.assertNotIn("TOP-NO_OVERLAP", self.codes(self.audit(result["output_layer_id"])))

    def test_a_polygon_inside_another_is_left_for_review(self):
        make_layer("villages", [square(X, Y), square(X + 40, Y + 40, 10)])
        result = self.repair("villages", mode="coverage")
        self.assertEqual((self.status(), result["flagged_for_human_review"]), (["unchanged", "flagged"], 1))
        self.assertEqual(self.shapes()[1], self.shapes(self.project.mapLayersByName("villages")[0])[1])

    def test_untouched_geometry_is_identical(self):
        shape = "POLYGON Z((106.123456789012 -6.5 10,106.2 -6.5 20,106.2 -6.4 30,106.123456789012 -6.5 10))"
        source = make_layer("plots", [shape, "POLYGON Z((107 -6 1,107.1 -6 2,107.1 -6 2,107.1 -5.9 3,107 -6 1))"], crs="EPSG:4326", kind="PolygonZ")
        self.repair("plots", mode="intrinsic")
        self.assertEqual(self.status(), ["unchanged", "repaired"])
        old, new = (next(lyr.getFeatures()).geometry() for lyr in (source, self.output))
        self.assertEqual(old.asWkb(), new.asWkb(), new.asWkt())
        corners = [(p.x(), p.y(), p.z()) for p in self.output.getFeature(2).geometry().vertices()]
        self.assertEqual(corners, [(107, -6, 1), (107.1, -6, 2), (107.1, -5.9, 3), (107, -6, 1)])

    def test_a_split_bowtie_is_stored_as_multipolygon(self):
        make_layer("bowtie", [f"POLYGON(({X} {Y},{X + 10} {Y + 10},{X + 10} {Y},{X} {Y + 10},{X} {Y}))"])
        self.repair("bowtie", mode="intrinsic", output_path="bowtie.gpkg")
        self.assertEqual(self.status(), ["repaired"])
        geometry = next(self.output.getFeatures()).geometry()
        self.assertEqual((geometry.constGet().partCount(), round(geometry.area(), 3)), (2, 50.0))

    def test_layer_without_crs_stays_without_crs(self):
        make_layer("plan", grid(2), crs="")
        for extra in ({}, {"output_path": "plan.gpkg"}):
            with self.subTest(**extra):
                result = self.repair("plan", **extra)
                self.assertFalse(self.output.crs().isValid(), self.output.crs().authid())
                self.assertEqual(result["crs"], "UNKNOWN")
                self.assertIn("CRS", " ".join(result["warnings"]))

    def test_degrees_without_crs_are_not_read_as_metres(self):
        make_layer("plan", ring(106, -6, 0.1, 0.01), crs="")  # the hole is more than 1 km wide
        self.repair("plan", mode="coverage")
        self.assertEqual(self.status(), ["unchanged", "unchanged"])

    def test_custom_crs_is_kept(self):
        from qgis.core import QgsCoordinateReferenceSystem

        crs = QgsCoordinateReferenceSystem.fromProj("+proj=tmerc +lat_0=0 +lon_0=106.7 +k=0.99987 +x_0=250000 +y_0=1600000 +ellps=WGS84 +units=m")
        self.assertTrue(crs.isValid() and not crs.authid().startswith("EPSG"), crs.authid())
        make_layer("plan", [square(200000, 800000)] * 2).setCrs(crs)
        self.repair("plan")
        self.assertEqual(self.output.crs(), crs)
        result = self.audit("plan", create_issue_layer=True)
        self.assertEqual(self.project.mapLayer(result["issue_layer_id"]).crs(), crs)
        self.assertNotIn("CRS-MISSING", self.codes(result))


class RoadRepairTests(GeoqcCase):
    def ends(self):
        out = []
        for f in self.output.getFeatures():
            points = list(f.geometry().vertices())
            out += [(points[0].x(), points[0].y()), (points[-1].x(), points[-1].y())]
        return out

    def assert_complete(self, result):
        """Every road meets the others at shared ends, so there is nothing left to repair."""
        self.assertFalse({"ROAD-UNNODED_INTERSECTION", "ROAD-UNDERSHOOT_OVERSHOOT"}
                         & set(self.codes(self.audit(result["output_layer_id"], preset="jalan"))))
        self.assertEqual(self.repair(result["output_layer_id"], mode="roads")["repaired_features"], 0)

    def test_crossings_are_split(self):
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y + 33})", f"LINESTRING({X + 50} {Y - 50},{X + 51} {Y + 70})"],
                   rows=[[1, "Main"], [2, "Side"]], fields="fid:integer,name:string")
        self.assertIn("ROAD-UNNODED_INTERSECTION", self.codes(self.audit("roads", preset="jalan")))
        result = self.repair("roads", mode="roads", output_path="roads.gpkg")
        self.assertEqual((result["output_features"], result["crossings_split"]), (4, 1))
        self.assertEqual(sorted(f["name"] for f in self.output.getFeatures()), ["Main", "Main", "Side", "Side"])
        self.assertEqual(set(self.status()), {"split"})
        self.assertEqual(len(set(self.ends())), 5)  # four road ends and exactly one shared node
        self.assertNotIn("ROAD-UNNODED_INTERSECTION", self.codes(self.audit(result["output_layer_id"], preset="jalan")))
        self.assertIn("flyover", " ".join(result["warnings"]).lower())
        pins = self.project.mapLayersByName("QC_Review_roads")[0]
        self.assertEqual([(f["code"], f["severity"]) for f in pins.getFeatures()], [("ROAD-CROSSING_SPLIT", "info")])

    def test_junction_gets_a_node(self):
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y})", f"LINESTRING({X + 50} {Y},{X + 50} {Y + 80})"])
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], result["crossings_split"]), (3, 0))
        self.assertEqual(sorted(self.status()), ["split", "split", "unchanged"])
        self.assertEqual(self.ends().count((X + 50, Y)), 3)

    def test_small_gap_is_closed_and_joined(self):
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y})", f"LINESTRING({X + 50} {Y + 0.4},{X + 50} {Y + 80})"])
        self.repair("roads", mode="roads", road_snap_tolerance=0)
        self.assertEqual(self.status(), ["unchanged", "unchanged"])
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], self.ends().count((X + 50, Y))), (3, 3))
        self.assertNotIn("ROAD-UNDERSHOOT_OVERSHOOT", self.codes(self.audit(result["output_layer_id"], preset="jalan")))

    def test_road_ends_meet_at_the_end_not_next_to_it(self):
        make_layer("roads", [f"LINESTRING({X - 0.4} {Y},{X + 100} {Y})", f"LINESTRING({X} {Y + 0.3},{X} {Y + 80})"])
        self.assertEqual(self.repair("roads", mode="roads")["output_features"], 2)
        self.assertEqual(self.ends().count((X - 0.4, Y)), 2)

    def test_snapping_respects_the_shift_limit(self):
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y})", f"LINESTRING({X + 50} {Y + 4},{X + 50} {Y + 80})"])
        result = self.repair("roads", mode="roads", road_snap_tolerance=5, max_shape_shift=1)
        self.assertEqual((sorted(self.status()), result["flagged_for_human_review"]), (["flagged", "unchanged"], 1))

    def test_self_crossing_road(self):
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y},{X + 100} {Y + 50},{X + 50} {Y + 50},{X + 50} {Y - 50})"])
        result = self.repair("roads", mode="roads")
        self.assertEqual(result["output_features"], 3)
        self.assertEqual(self.ends().count((X + 50, Y)), 4)

    def test_a_node_cuts_every_road_that_passes_there(self):
        # the first road crosses itself on a section that it shares with the second road
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y},{X + 100} {Y + 50},{X + 50} {Y + 50},{X + 50} {Y - 50})",
                             f"LINESTRING({X} {Y},{X + 100} {Y})"])
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], self.ends().count((X + 50, Y))), (6, 6))
        self.assert_complete(result)

    def test_a_stub_behind_a_junction_is_cut_off(self):
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y})", f"LINESTRING({X + 50} {Y - 0.6},{X + 50} {Y + 80})"])
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], result["crossings_split"]), (3, 0))
        self.assert_complete(result)
        result = self.repair("roads", mode="roads", road_snap_tolerance=0)
        self.assertEqual((result["output_features"], result["crossings_split"]), (4, 1))

    def test_a_road_that_moved_can_come_within_reach_of_another_one(self):
        # the first road ends 1.5 m from the second one, until that one moves up to the corner of the third
        make_layer("roads", [f"LINESTRING({X + 90} {Y + 1.5},{X + 90} {Y + 80})", f"LINESTRING({X} {Y},{X + 100} {Y})",
                             f"LINESTRING({X + 95} {Y + 50},{X + 100} {Y + 0.9},{X + 105} {Y + 50})"])
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], len(set(self.ends()))), (5, 6))
        self.assert_complete(result)

    def test_a_tiny_road_is_not_flattened(self):
        # both ends of these two are within reach of the first road; only the end of the first road may move
        tiny = [f"LINESTRING({X + 50} {Y + 0.4},{X + 50.3} {Y + 0.9})", f"LINESTRING({X + 100.2} {Y + 0.3},{X + 100.5} {Y + 0.6})"]
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y})", *tiny])
        self.repair("roads", mode="roads")
        self.assertEqual(self.status()[-2:], ["unchanged"] * 2)

    def test_loose_ends_that_meet_get_one_node(self):
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y})", f"LINESTRING({X + 100.5} {Y + 0.5},{X + 150} {Y + 50})",
                             f"LINESTRING({X + 99.8} {Y - 0.6},{X + 150} {Y - 50})"])
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], len(set(self.ends()))), (3, 4))
        self.assert_complete(result)

    def test_moving_a_road_end_keeps_the_junctions_along_the_road(self):
        # the second road ends next to the first one, and the end of the first road moves to the third one
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 100} {Y})", f"LINESTRING({X + 60} {Y + 0.9},{X + 60} {Y + 80})",
                             f"LINESTRING({X + 100} {Y + 0.9},{X + 150} {Y + 50})"])
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], len(set(self.ends()))), (4, 5))
        self.assert_complete(result)

    def test_a_moved_road_that_is_cut_afterwards_keeps_its_new_junction(self):
        # the end of the first road moves to two identical roads, then the second road is joined to the first one
        make_layer("roads", [f"LINESTRING({X - 100} {Y},{X + 49.1} {Y})", f"LINESTRING({X - 20} {Y + 0.3},{X - 20} {Y + 80})",
                             *[f"LINESTRING({X + 50} {Y - 100},{X + 50} {Y + 100})"] * 2])
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], self.ends().count((X + 50, Y))), (7, 5))
        self.assert_complete(result)

    def test_a_road_moved_onto_another_one_is_cut_at_its_junctions(self):
        # the third road starts 0.8 m beside the end of the first one and runs along it; the second one ends in between
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 39.1} {Y + 57.4},{X + 82.3} {Y + 14.2})", f"LINESTRING({X + 66.5} {Y - 30.2},{X + 66.5} {Y + 29.8})",
                             f"LINESTRING({X + 82.4} {Y + 13.4},{X + 39.1} {Y + 57.4},{X + 29.1} {Y + 137.4})"])
        result = self.repair("roads", mode="roads")
        self.assertEqual(result["output_features"], 7)
        self.assert_complete(result)

    def test_overlapping_roads_are_split_at_the_shared_part(self):
        make_layer("roads", [f"LINESTRING({X} {Y},{X + 30} {Y},{X + 60} {Y},{X + 100} {Y})", f"LINESTRING({X + 20} {Y},{X + 30} {Y},{X + 80} {Y})"])
        self.assertEqual(self.repair("roads", mode="roads")["output_features"], 4)
        make_layer("twins", [f"LINESTRING({X} {Y},{X + 30} {Y},{X + 60} {Y + 9})"] * 2)
        self.assertEqual(self.repair("twins", mode="roads")["output_features"], 2)

    def test_curved_roads_are_left_for_review(self):
        make_layer("roads", [f"COMPOUNDCURVE(CIRCULARSTRING({X} {Y},{X + 50} {Y + 50},{X + 100} {Y}))", f"COMPOUNDCURVE(({X + 50} {Y},{X + 50} {Y + 90}))"],
                   kind="CompoundCurve")
        result = self.repair("roads", mode="roads")
        self.assertEqual((self.status(), result["flagged_for_human_review"]), (["flagged", "unchanged"], 1))
        self.assertIn("curved", " ".join(result["warnings"]))

    def test_heights_are_interpolated_per_road(self):
        make_layer("roads", [f"LINESTRING Z({X} {Y} 0,{X + 100} {Y} 10)", f"LINESTRING Z({X + 50} {Y - 50} 100,{X + 50} {Y + 50} 200)"], kind="LineStringZ")
        self.repair("roads", mode="roads")
        heights = sorted(p.z() for f in self.output.getFeatures() for p in f.geometry().vertices() if (p.x(), p.y()) == (X + 50, Y))
        self.assertEqual(heights, [5, 5, 150, 150])

    def test_crossings_in_degrees(self):
        make_layer("roads", ["LINESTRING(106 -6,106.013 -6.007)", "LINESTRING(106.004 -6.01,106.006 -5.99)"], crs="EPSG:4326")
        result = self.repair("roads", mode="roads")
        self.assertEqual((result["output_features"], len(set(self.ends()))), (4, 5))
        self.assertEqual(self.codes(self.audit(result["output_layer_id"], preset="jalan")), ["CRS-GEOGRAPHIC_METRIC_GUARD", "ROAD-DEAD_END"])


class ReportTests(GeoqcCase):
    def test_rows_and_partial_badge(self):
        make_layer("double", [square(X + (i // 2) * 200, Y) for i in range(400)])
        self.audit("double", report_html_path="report")
        html = (self.folder / "report.html").read_text(encoding="utf-8")
        self.assertEqual(html.count("<tr><td>"), 400)
        make_layer("many", grid(150))
        self.audit("many", max_features=100, report_html_path="partial.html")
        html = (self.folder / "partial.html").read_text(encoding="utf-8")
        self.assertIn("PARTIAL", html)
        self.assertNotIn("No geometry or topology issues found", html)

    def test_long_tables_say_how_many_rows_are_shown(self):
        issue = {"code": "X", "severity": "warning", "message": "m", "recommendation": "r", "feature_id": 1}
        html = self.module.render_geoqc_html_report("T", [{"layer": "a", "verdict": "FAIL", "issues": [issue] * 600, "total_issues": 900}])
        self.assertIn("500 of 900", html)

    def test_report_path_is_checked_first(self):
        make_layer("parcels", grid(2))
        other = self.folder / "index.html"
        other.write_text("<html>my website</html>")
        with mock.patch.object(self.module, "audit_wkt_records", side_effect=AssertionError("computed too early")):
            self.refused(self.call("geoqc_audit_layer", layer="parcels", report_html_path="index.html"), "FILE_EXISTS")
            self.refused(self.call("geoqc_audit_layer", layer="parcels", report_html_path=str(self.tmp / "x.html")), "FOLDER_PERMISSION_DENIED")
            self.refused(self.call("geoqc_audit_folder", folder_path="data", report_html_path="index.html"), "FILE_EXISTS")
        self.assertEqual(other.read_text(), "<html>my website</html>")
        for _ in range(2):  # an older GeoQC report may be refreshed
            self.audit("parcels", report_html_path="qc.html")


if __name__ == "__main__":
    unittest.main()
