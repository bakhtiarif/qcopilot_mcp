# SPDX-License-Identifier: GPL-2.0-or-later
"""D3: a filter on a GeoPackage connection; D4: an Esri File Geodatabase (.gdb) folder is loaded with all its layers."""
from __future__ import annotations

import unittest
from unittest import mock

from ._support import QgisTestCase, load, make_layer, square, write_file

conn_tools = load("tools.browser_connection_tools")
sources = load("core.connected_sources")


class ConnectionFilterTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.gpkg = write_file(make_layer("kota", [square(0, 0), square(200, 0), square(400, 0)],
                                          rows=[[1, "a"], [2, "b"], [3, "c"]], fields="id:integer,nama:string", add=False),
                               self.folder / "kota.gpkg", table="kota")

    def load_table(self, **args):
        from qgis.core import QgsProviderRegistry

        conn = QgsProviderRegistry.instance().providerMetadata("ogr").createConnection(self.gpkg, {})
        entry = sources.BrowserConnectionEntry(key="ogr::db", provider="ogr", name="db", enabled=True,
                                               writable=False, supports_write=True)
        with mock.patch.object(conn_tools.ConnectedSourceStore, "resolve_active", lambda *_a, **_k: (entry, None)), \
                mock.patch.object(conn_tools, "_open_db_connection", lambda _e: conn):
            return self.call("connection_load_to_canvas", connection="db", layer_or_table="kota", **args)

    def layer(self, name):
        return next(lyr for lyr in self.project.mapLayers().values() if lyr.name() == name)

    def test_a_filter_on_a_geopackage_table(self):
        self.ok(self.load_table(filter='"id" >= 2', output_name="kota_filter"))
        layer = self.layer("kota_filter")
        self.assertEqual(layer.featureCount(), 2)
        self.assertEqual(layer.subsetString(), '"id" >= 2')

    def test_a_filter_with_an_unknown_column_is_an_error_not_an_empty_layer(self):
        self.refused(self.load_table(filter='"tidak_ada" = 1', output_name="salah"), "BAD_FILTER")
        self.assertFalse([lyr for lyr in self.project.mapLayers().values() if lyr.name() == "salah"])

    def test_an_unsafe_filter_is_still_refused(self):
        self.assertIn("_error", self.load_table(filter="1=1; DROP TABLE kota"))


class FileGeodatabaseTests(QgisTestCase):
    def setUp(self):
        super().setUp()
        from osgeo import ogr, osr

        self.gdb = self.folder / "rbi.gdb"
        use_exceptions = ogr.GetUseExceptions()
        ogr.UseExceptions()
        try:
            data = ogr.GetDriverByName("OpenFileGDB").CreateDataSource(str(self.gdb))
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(32748)
            for name, kind in (("jalan", ogr.wkbLineString), ("bangunan", ogr.wkbPolygon)):
                table = data.CreateLayer(name, srs, kind)
                feature = ogr.Feature(table.GetLayerDefn())
                wkt = "LINESTRING (0 0,10 10)" if kind == ogr.wkbLineString else square(0, 0)
                feature.SetGeometry(ogr.CreateGeometryFromWkt(wkt))
                table.CreateFeature(feature)
            data = None
        finally:
            if not use_exceptions:
                ogr.DontUseExceptions()

    def test_the_geodatabase_folder_loads_all_its_layers(self):
        res = self.ok(self.call("workspace_load_to_canvas", source_path=str(self.gdb)))
        self.assertEqual(sorted(row["name"] for row in res["layers"]), ["bangunan", "jalan"])

    def test_a_folder_with_a_geodatabase_in_it(self):
        res = self.ok(self.call("workspace_load_to_canvas", source_path=str(self.folder)))
        self.assertEqual(sorted(row["name"] for row in res["layers"]), ["bangunan", "jalan"])

    def test_nothing_loaded_is_not_reported_as_ok(self):
        (self.folder / "rusak.geojson").write_text("not json", encoding="utf-8")
        res = self.call("workspace_load_to_canvas", source_path=str(self.folder / "rusak.geojson"))
        self.assertEqual(res.get("code"), "NOTHING_LOADED")
        self.assertIn("rusak", str(res["facts"]["not_loaded"]))


if __name__ == "__main__":
    unittest.main()
