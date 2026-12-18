# SPDX-License-Identifier: GPL-2.0-or-later
"""Open data without the internet: OpenStreetMap (C16, D10), DEM tiles (C17), earthquakes (C18), GHSL grid (C19),
geoBoundaries reuse (D5). The network step is replaced by fixed answers."""
from __future__ import annotations

import json
import unittest
from unittest import mock

from ._support import QgisTestCase, load

# a 1 x 1 degree square split into two ways, with a square hole: area 1 - 0.04 = 0.96
_OUTER_A = [{"lat": 0, "lon": 0}, {"lat": 0, "lon": 1}, {"lat": 1, "lon": 1}]
_OUTER_B = [{"lat": 1, "lon": 1}, {"lat": 1, "lon": 0}, {"lat": 0, "lon": 0}]
_HOLE = [{"lat": 0.4, "lon": 0.4}, {"lat": 0.4, "lon": 0.6}, {"lat": 0.6, "lon": 0.6}, {"lat": 0.6, "lon": 0.4}, {"lat": 0.4, "lon": 0.4}]


def _closed_way(osm_id, tags, x=5.0):
    ring = [{"lat": 0, "lon": x}, {"lat": 0, "lon": x + 0.1}, {"lat": 0.1, "lon": x + 0.1}, {"lat": 0, "lon": x}]
    return {"type": "way", "id": osm_id, "tags": tags, "geometry": ring}


def _relation(tags):
    return {"type": "relation", "id": 9, "tags": tags, "members": [
        {"type": "way", "ref": 1, "role": "outer", "geometry": _OUTER_A},
        {"type": "way", "ref": 2, "role": "outer", "geometry": list(reversed(_OUTER_B))},  # drawn the other way round
        {"type": "way", "ref": 3, "role": "inner", "geometry": _HOLE},
        {"type": "node", "ref": 4, "role": "admin_centre", "lat": 0.5, "lon": 0.5},
    ]}


class OpenStreetMapTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.osm = load("tools.open_geodata_tools")
        self.queries = []

    def fetch(self, answer, **args):
        def overpass(query, net_config=None):
            self.queries.append(query)
            return answer

        with mock.patch.object(self.osm, "_overpass_json", overpass):
            return self.call("fetch_osm_overpass", bbox_wgs84=[0, 0, 1, 1], **args)

    def layers(self):
        return {lyr.name(): lyr for lyr in self.project.mapLayers().values()}

    def test_a_boundary_relation_becomes_a_polygon_with_its_hole(self):
        res = self.ok(self.fetch({"elements": [_relation({"type": "boundary", "boundary": "administrative", "name": "Desa"})]},
                                 tag_key="boundary", output_folder=str(self.folder)))
        self.assertEqual(res["features_fetched"], 1)
        layer = self.layers()[res["layers"][0]["name"]]
        feature = next(layer.getFeatures())
        self.assertAlmostEqual(feature.geometry().area(), 0.96, places=6)
        self.assertEqual(feature["name"], "Desa")

    def test_points_and_polygons_of_one_answer_are_separate_layers(self):
        answer = {"elements": [{"type": "node", "id": 1, "lat": 0.5, "lon": 0.5, "tags": {"amenity": "school"}},
                               _closed_way(2, {"amenity": "school"}), _closed_way(3, {"amenity": "school"}, x=6)]}
        res = self.ok(self.fetch(answer, tag_key="amenity", tag_value="school", output_folder=str(self.folder)))
        counts = {row["geometry"]: row["features"] for row in res["layers"]}
        self.assertEqual(counts, {"points": 1, "polygons": 2})
        for row in res["layers"]:
            self.assertIn(row["name"], self.layers())

    def test_osm_area_rules(self):
        elements = [_closed_way(i, tags) for i, tags in enumerate([
            {"tourism": "attraction"}, {"shop": "mall"}, {"boundary": "protected_area"}, {"highway": "pedestrian", "area": "yes"},
            {"natural": "coastline"}, {"highway": "residential"}, {"barrier": "fence"}, {"building": "yes", "area": "no"},
        ])]
        kinds = self.osm.osm_features(elements)
        self.assertEqual(sorted(f["properties"]["osm_id"] for f in kinds["polygons"]), [0, 1, 2, 3])
        self.assertEqual(sorted(f["properties"]["osm_id"] for f in kinds["lines"]), [4, 5, 6, 7])

    def test_a_server_that_ran_out_of_time_is_not_reported_as_no_data(self):
        answer = {"elements": [], "remark": 'runtime error: Query timed out in "query" at line 1 after 31 seconds.'}
        message = self.refused(self.fetch(answer, tag_key="building"), "OVERPASS_INCOMPLETE")
        self.assertIn("timed out", message)

    def test_an_answer_with_nothing_is_still_empty(self):
        self.assertEqual(self.fetch({"elements": []}, tag_key="building").get("status"), "empty")

    def test_saved_in_the_output_folder_with_the_osm_license(self):
        res = self.ok(self.fetch({"elements": [_closed_way(2, {"building": "yes"})]}, tag_key="building", output_folder=str(self.folder)))
        self.assertNotIn("storage_note", res)
        self.assertIn("ODbL", res["license"])
        self.assertTrue(any(name.endswith(".geojson") for name in self.files()))
        layer = self.layers()[res["layers"][0]["name"]]
        self.assertIn("ODbL", " ".join(layer.metadata().licenses()))
        self.assertIn("OpenStreetMap contributors", " ".join(layer.metadata().rights()))

    def test_the_temp_folder_comes_with_a_storage_note(self):
        res = self.ok(self.fetch({"elements": [_closed_way(2, {"building": "yes"})]}, tag_key="building"))
        self.assertIn("output_folder", res["storage_note"])

    def test_an_output_folder_that_is_not_connected_is_refused(self):
        self.refused(self.fetch({"elements": []}, tag_key="building", output_folder=str(self.tmp)), "PATH_NOT_ALLOWED")

    def test_quotes_in_the_tag_cannot_break_the_query(self):
        self.fetch({"elements": []}, tag_key="name", tag_value='Jl. "Merdeka"')
        self.assertIn(r'["name"="Jl. \"Merdeka\""]', self.queries[0])


def _raster(path, x0, y0, cells, size, value=1.0, nodata=None):
    from osgeo import gdal

    ds = gdal.GetDriverByName("GTiff").Create(str(path), cells, cells, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((x0, size, 0, y0, 0, -size))
    ds.SetProjection('GEOGCS["WGS 84",DATUM["WGS_1984",SPHEROID["WGS 84",6378137,298.257223563]],PRIMEM["Greenwich",0],UNIT["degree",0.0174532925199433]]')
    band = ds.GetRasterBand(1)
    if nodata is not None:
        band.SetNoDataValue(nodata)
    band.Fill(value)
    ds = None
    return str(path)


class RasterTileTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.od = load("tools.open_datasets")
        from osgeo import gdal

        self.gdal = gdal
        self.use_exceptions = gdal.GetUseExceptions()
        gdal.UseExceptions()
        self.addCleanup(lambda: None if self.use_exceptions else gdal.DontUseExceptions())

    def values(self, path):
        ds = self.gdal.Open(path)
        band = ds.GetRasterBand(1)
        return ds.GetGeoTransform(), band.ReadAsArray().tolist(), band.GetNoDataValue()

    def test_a_tile_that_fails_to_download_stops_the_download(self):
        good = _raster(self.folder / "n00e000.tif", 0, 1, 10, 0.1, value=100)
        broken = self.folder / "n00e001.tif"
        broken.write_text("<html>proxy error</html>", encoding="utf-8")
        with self.assertRaises(RuntimeError) as caught:
            self.od._warp_tiles(self.gdal, [good, str(broken)], [0.5, 0.2, 1.5, 0.8], str(self.folder / "dem.tif"), nodata=-9999)
        self.assertIn("n00e001.tif", str(caught.exception))
        self.assertFalse((self.folder / "dem.tif").exists())

    def test_a_tile_that_does_not_exist_is_no_data_not_zero(self):
        good = _raster(self.folder / "n00e000.tif", 0, 1, 10, 0.1, value=100)
        used, missing = self.od._warp_tiles(self.gdal, [good, str(self.folder / "n00e001.tif")], [0.5, 0.2, 1.5, 0.8],
                                            str(self.folder / "dem.tif"), nodata=-9999)
        self.assertEqual((used, missing), (1, ["n00e001.tif"]))
        _gt, rows, nodata = self.values(str(self.folder / "dem.tif"))
        self.assertEqual(nodata, -9999)
        self.assertNotIn(0.0, {v for row in rows for v in row})
        self.assertIn(-9999.0, rows[0])

    def test_http_404_means_a_missing_tile_and_other_errors_do_not(self):
        self.assertTrue(self.od._tile_missing("HTTP response code: 404"))
        self.assertFalse(self.od._tile_missing("Could not resolve host: copernicus-dem-30m.s3.amazonaws.com"))
        self.assertFalse(self.od._tile_missing("HTTP response code: 407"))

    def test_the_clip_follows_the_source_grid(self):
        tile = _raster(self.folder / "pop.tif", 0, 1, 10, 0.1, value=1, nodata=-200)
        self.od._warp_tiles(self.gdal, [tile], [0.15, 0.15, 0.35, 0.35], str(self.folder / "pop_clip.tif"))
        gt, rows, _nodata = self.values(str(self.folder / "pop_clip.tif"))
        self.assertAlmostEqual(gt[0], 0.1)
        self.assertAlmostEqual(gt[3], 0.4)
        self.assertAlmostEqual(gt[1], 0.1)
        self.assertEqual(sum(v for row in rows for v in row), 9)  # the 3 x 3 cells the area touches, each counted once


class EarthquakeTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.od = load("tools.open_datasets")
        self.urls = []

    def quakes(self, count, **args):
        feature = {"type": "Feature", "id": "us1", "geometry": {"type": "Point", "coordinates": [106.8, -6.2, 10]},
                   "properties": {"mag": 3.0, "time": 1765800000000, "place": "Java"}}

        def answer(url, net, timeout=60.0):
            self.urls.append(url)
            return {"features": [feature] * count}

        with mock.patch.object(self.od, "_http_json", answer):
            return self.od._usgs_earthquakes({"bbox_wgs84": [95, -11, 141, 6], "_out_dir": str(self.folder), **args}, None)

    def test_the_end_date_counts_the_whole_day(self):
        res = self.quakes(1, start_date="2026-12-15", end_date="2026-12-15")
        self.assertIn("endtime=2026-12-16", self.urls[0])
        self.assertIn("2026-12-15 to 2026-12-15", res["_files"][0]["name"])

    def test_reaching_the_limit_is_reported(self):
        res = self.quakes(5000, start_date="2026-01-01", end_date="2026-12-15")
        self.assertIn("5000", res["note"])
        self.assertTrue(res["limit_reached"])

    def test_below_the_limit_there_is_no_note(self):
        self.assertNotIn("limit_reached", self.quakes(3, start_date="2026-12-01", end_date="2026-12-15"))


class BoundaryReuseTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.od = load("tools.open_datasets")
        self.downloads = 0
        cache = self.tmp / "cache"
        cache.mkdir()
        features = [
            {"type": "Feature", "properties": {"shapeName": "A"}, "geometry": {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}},
            {"type": "Feature", "properties": {"shapeName": "B"}, "geometry": {"type": "Polygon", "coordinates": [[[5, 5], [6, 5], [6, 6], [5, 5]]]}},
        ]

        def download(url, dst, net, timeout=120.0):
            self.downloads += 1
            with open(dst, "w", encoding="utf-8") as fh:
                json.dump({"type": "FeatureCollection", "features": features}, fh)
            return 1

        meta = {"simplifiedGeometryGeoJSON": "https://example.org/zzz.geojson", "boundaryLicense": "CC BY 4.0"}
        for target, value in ((self.od, "_download"), (self.od, "_http_json"), (self.od, "_cache_dir")):
            replacement = {"_download": download, "_http_json": lambda url, net, timeout=60.0: meta,
                           "_cache_dir": lambda: str(cache)}[value]
            patcher = mock.patch.object(target, value, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def boundaries(self, **args):
        return self.od._geoboundaries({"country_iso3": "ZZZ", "admin_level": "ADM1", "_out_dir": str(self.folder), **args}, None)

    def test_the_same_boundaries_twice_while_the_first_is_open(self):
        first = self.boundaries()["_files"][0]["path"]
        self.open_layer(first, "first")
        second = self.boundaries()
        self.assertNotIn("_error", second)
        self.assertEqual(self.downloads, 1)

    def test_two_areas_of_one_country_get_their_own_files(self):
        one = self.boundaries(bbox_wgs84=[0, 0, 2, 2])["_files"][0]["path"]
        self.open_layer(one, "one")
        two = self.boundaries(bbox_wgs84=[4, 4, 7, 7])["_files"][0]["path"]
        self.assertNotEqual(one, two)
        self.assertEqual(self.downloads, 1)
        self.assertEqual([f["properties"]["shapeName"] for f in json.load(open(two, encoding="utf-8"))["features"]], ["B"])


if __name__ == "__main__":
    unittest.main()
