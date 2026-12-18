# SPDX-License-Identifier: GPL-2.0-or-later
"""C1-C4 and C9: the unit guard, the CRS advice, overlays of layers that do not meet, and areas."""
from __future__ import annotations

import unittest

from ._support import QgisTestCase, load, make_layer, square, start_processing, write_file

harness = load("core.spatial_harness")


def guard(algorithm, **parameters):
    return harness.preflight_check_tool_call("run_processing", {"algorithm": algorithm, "parameters": parameters})


@unittest.skipUnless(start_processing(), "needs the QGIS Processing plugin")
class UnitGuardTests(QgisTestCase):
    """C1: a distance in degrees is caught however it is given."""

    def setUp(self):
        super().setUp()
        self.geo = make_layer("geo", [square(106.8, -6.2, 0.01)], crs="EPSG:4326")
        self.line = make_layer("jalan", ["LINESTRING(106.8 -6.2, 106.81 -6.2)"], crs="EPSG:4326")
        self.utm = make_layer("utm", [square(700000, 9300000, 100)], crs="EPSG:32748")

    def blocked(self, algorithm, **parameters):
        result = guard(algorithm, **parameters)
        self.assertEqual(result.get("code"), "CRS_GUARD", (algorithm, result))
        return result

    def test_distances_in_degrees_are_blocked(self):
        gpkg = write_file(self.geo, self.folder / "geo.gpkg", table="geo")
        for algorithm, params in (
            ("native:buffer", {"INPUT": self.geo.id(), "DISTANCE": "100"}),
            ("native:buffer", {"INPUT": gpkg, "DISTANCE": 100}),
            ("native:buffer", {"INPUT": gpkg + "|layername=geo", "DISTANCE": 100}),
            ("native:multiringconstantbuffer", {"INPUT": self.geo.id(), "RINGS": 2, "DISTANCE": 100}),
            ("native:singlesidedbuffer", {"INPUT": self.line.id(), "DISTANCE": 100}),
            ("native:offsetline", {"INPUT": self.line.id(), "DISTANCE": 100}),
            ("native:extractwithindistance", {"INPUT": self.geo.id(), "REFERENCE": self.line.id(), "DISTANCE": 100}),
            ("native:translategeometry", {"INPUT": self.geo.id(), "DELTA_X": 100}),
            ("native:taperedbuffer", {"INPUT": self.line.id(), "START_WIDTH": 100, "END_WIDTH": 50}),
            ("native:creategrid", {"TYPE": 2, "EXTENT": "106,107,-7,-6 [EPSG:4326]", "HSPACING": 100, "VSPACING": 100,
                                   "CRS": "EPSG:4326"}),
            ("qgis:buffer", {"INPUT": self.geo.name(), "DISTANCE": 100}),
        ):
            with self.subTest(algorithm, params=params):
                self.blocked(algorithm, **params)

    def test_small_degrees_and_metres_are_not_blocked(self):
        self.assertTrue(guard("native:buffer", INPUT=self.geo.id(), DISTANCE=0.001)["ok"])
        self.assertTrue(guard("native:buffer", INPUT=self.utm.id(), DISTANCE="100")["ok"])
        self.assertTrue(guard("native:creategrid", TYPE=2, EXTENT="0,1,0,1 [EPSG:32748]", HSPACING=100, VSPACING=100,
                              CRS="EPSG:32748")["ok"])

    def test_one_point_gets_its_own_utm_zone(self):
        """C3: a layer of one point has an extent without width, which used to give EPSG:3857."""
        berlin = make_layer("titik", ["POINT(13.4 52.5)"], crs="EPSG:4326")
        self.assertIsNotNone(harness.layer_wgs84_bounds(berlin))
        result = self.blocked("native:buffer", INPUT=berlin.id(), DISTANCE=100)
        self.assertEqual(result["facts"]["recommended_epsg"], "EPSG:32633")


class CrsAdviceTests(unittest.TestCase):
    """C2: data across many UTM zones gets a warning, and an equal-area CRS for areas."""

    def test_indonesia_wide_data_gets_a_warning(self):
        advice = harness.recommend_projected_crs(95.0, -11.0, 141.0, 6.0)
        self.assertIn("warning", advice)
        self.assertIn("zones", advice["warning"])
        self.assertRegex(advice["warning"], r"1[0-9]%")  # Aceh in the zone of the centre: about 15 percent in area
        self.assertEqual(harness.recommend_projected_crs(95.0, -11.0, 141.0, 6.0, purpose="area")["recommended_epsg"], "EPSG:6933")

    def test_one_zone_has_no_warning(self):
        self.assertNotIn("warning", harness.recommend_projected_crs(106.5, -6.5, 107.0, -6.0))


@unittest.skipUnless(start_processing(), "needs the QGIS Processing plugin")
class OverlayTests(QgisTestCase):
    """C4: overlays of layers that do not meet are fine for some algorithms."""

    def setUp(self):
        super().setUp()
        self.a = make_layer("a", [square(700000, 9300000)], crs="EPSG:32748")
        self.b = make_layer("b", [square(800000, 9400000)], crs="EPSG:32748")

    def test_results_that_stay_valid_get_a_warning(self):
        for algorithm, params in (("native:difference", {"INPUT": "a", "OVERLAY": "b"}),
                                  ("native:symmetricaldifference", {"INPUT": "a", "OVERLAY": "b"}),
                                  ("native:joinattributesbylocation", {"INPUT": "a", "JOIN": "b"}),
                                  ("native:extractbylocation", {"INPUT": "a", "INTERSECT": "b", "PREDICATE": [2]})):
            with self.subTest(algorithm):
                result = guard(algorithm, **params)
                self.assertTrue(result["ok"])
                self.assertTrue(any("overlap" in w for w in result["warnings"]))

    def test_an_empty_result_is_still_blocked(self):
        for algorithm, params in (("native:clip", {"INPUT": "a", "OVERLAY": "b"}),
                                  ("native:intersection", {"INPUT": "a", "OVERLAY": "b"}),
                                  ("native:extractbylocation", {"INPUT": "a", "INTERSECT": "b", "PREDICATE": [0]})):
            with self.subTest(algorithm):
                self.assertEqual(guard(algorithm, **params)["code"], "SPATIAL_DISJOINT_UNSOLVABLE")


@unittest.skipUnless(start_processing(), "needs the QGIS Processing plugin")
class PrepareCleanLayerTests(QgisTestCase):
    def test_area_is_ellipsoidal_even_without_a_project_ellipsoid(self):
        """C9: a project ellipsoid of NONE gave planar areas, 178.4 instead of 86.1 ha."""
        self.project.setEllipsoid("NONE")
        make_layer("persil", [square(106.8, -6.2, 0.01)], crs="EPSG:4326")
        out = self.ok(self.call("prepare_clean_layer", layer="persil", target_crs="keep"))
        layer = self.project.mapLayer(out["output_layer_id"])
        area = next(layer.getFeatures())["area_ha"]
        self.assertAlmostEqual(area, 1.1132 * 1.1056 * 100, delta=1.5)

    def test_an_existing_area_field_is_kept(self):
        make_layer("persil", [square(700000, 9300000)], rows=[[1, 5.0]], fields="id:integer,area_ha:double", crs="EPSG:32748")
        out = self.ok(self.call("prepare_clean_layer", layer="persil", target_crs="keep"))
        layer = self.project.mapLayer(out["output_layer_id"])
        self.assertEqual(next(layer.getFeatures())["area_ha"], 5.0)
        self.assertNotIn("area_ha", out["added_geodesic_fields"])

    def test_wide_data_gets_the_warning(self):
        make_layer("nasional", [square(95.0, -6.0, 1.0), square(140.0, -6.0, 1.0)], crs="EPSG:4326")
        out = self.ok(self.call("prepare_clean_layer", layer="nasional"))
        self.assertTrue(any("zones" in w for w in out.get("warnings", [])))


if __name__ == "__main__":
    unittest.main()
