# SPDX-License-Identifier: GPL-2.0-or-later
"""Exports write only the table or file that was asked for, and never replace anything without overwrite=true."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from ._support import QgisTestCase, load, make_layer, square, start_processing, tables, write_file

GPKG_TOOLS = ("export_layer", "workspace_export_to_folder", "export_ogc_geopackage_bundle")


def export_args(tool, layer, path, **extra):
    return {"output_path": path, **({"layer": layer} if tool == "export_layer" else {"layers": [layer]}), **extra}


def fingerprint(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def squares(n, y=9200000):
    return [square(700000 + i * 200, y) for i in range(n)]


class ExportCase(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.gpkg = self.folder / "project.gpkg"
        self.new_package()

    def new_package(self):
        self.project.removeAllMapLayers()
        if self.gpkg.exists():
            self.gpkg.unlink()
        for name, n in (("parcels", 3), ("rivers", 5), ("roads", 4)):
            write_file(make_layer(name, squares(n), add=False), self.gpkg)


class GeoPackageExportTests(ExportCase):
    def test_other_tables_survive(self):
        for tool in GPKG_TOOLS:
            for extra in ({}, {"overwrite": True}, {"overwrite": False}):
                with self.subTest(tool=tool, **extra):
                    self.new_package()
                    make_layer("survey", squares(2))
                    self.ok(self.call(tool, **export_args(tool, "survey", "project.gpkg", **extra)))
                    self.assertEqual(tables(self.gpkg), {"parcels": 3, "rivers": 5, "roads": 4, "survey": 2})
                    self.assertEqual(self.files(), ["project.gpkg"])

    def test_existing_table_needs_overwrite(self):
        for tool in GPKG_TOOLS:
            with self.subTest(tool=tool):
                self.new_package()
                make_layer("Roads", squares(2))
                before = fingerprint(self.gpkg)
                message = self.refused(self.call(tool, **export_args(tool, "Roads", "project.gpkg")), "FILE_EXISTS")
                self.assertIn("roads", message)
                self.assertEqual(fingerprint(self.gpkg), before)
                self.ok(self.call(tool, **export_args(tool, "Roads", "project.gpkg", overwrite=True)))
                self.assertEqual(tables(self.gpkg), {"parcels": 3, "rivers": 5, "roads": 2})

    def test_wrong_layer_name_or_crs_changes_nothing(self):
        make_layer("survey", squares(2))
        before = fingerprint(self.gpkg)
        for tool in GPKG_TOOLS:
            args = export_args(tool, "survey", "project.gpkg", overwrite=True)
            with self.subTest(tool=tool, problem="layer"):
                bad = {**args, **({"layer": "surwey"} if tool == "export_layer" else {"layers": ["survey", "surwey"]})}
                self.assertIn("surwey", self.refused(self.call(tool, **bad), "LAYER_NOT_FOUND"))
            with self.subTest(tool=tool, problem="crs"):
                self.assertIn("EPSG:99999", self.refused(self.call(tool, **args, target_crs="EPSG:99999"), "INVALID_CRS"))
        self.assertEqual(fingerprint(self.gpkg), before)
        self.assertEqual(self.files(), ["project.gpkg"])

    def test_target_crs_is_written(self):
        make_layer("survey", squares(2))
        for tool in GPKG_TOOLS:
            with self.subTest(tool=tool):
                self.ok(self.call(tool, **export_args(tool, "survey", f"{tool}.gpkg", target_crs="4326")))
                layer = self.open_layer(self.folder / f"{tool}.gpkg", "check", "survey")
                self.assertEqual(layer.crs().authid(), "EPSG:4326")
                self.assertAlmostEqual(layer.extent().xMinimum(), 106.811, places=2)

    def test_layer_stored_in_the_same_file(self):
        for tool in GPKG_TOOLS:
            with self.subTest(tool=tool):
                self.new_package()
                layer = self.open_layer(self.gpkg, "parcels", "parcels")
                layer_id = layer.id()
                message = self.refused(
                    self.call(tool, **export_args(tool, "parcels", "project.gpkg", overwrite=True)), "SOURCE_IS_TARGET")
                self.assertIn("parcels", message)
                layer.setName("parcels copy")
                self.ok(self.call(tool, **export_args(tool, "parcels copy", "project.gpkg")))
                counts = tables(self.gpkg)
                self.assertEqual([counts.pop(k) for k in ("parcels", "rivers", "roads")], [3, 5, 4])
                self.assertEqual(list(counts.values()), [3])
                self.assertIs(self.project.mapLayer(layer_id), layer)
                self.assertTrue(layer.isValid())

    def test_whole_file_without_table_name_is_also_the_source(self):
        layer = self.open_layer(self.gpkg, "parcels")  # no |layername=: QGIS reads the first table
        self.refused(self.call("export_layer", layer=layer.id(), output_path="project.gpkg", overwrite=True), "SOURCE_IS_TARGET")

    def test_layers_with_the_same_name_get_their_own_table(self):
        make_layer("Zone", squares(1))
        make_layer("zone", squares(2))
        self.ok(self.call("workspace_export_to_folder", output_path="new.gpkg"))
        self.assertEqual(sorted(tables(self.folder / "new.gpkg").values()), [1, 2])

    def test_replaced_table_stays_loaded(self):
        from qgis.core import QgsFillSymbol, QgsSingleSymbolRenderer

        loaded = self.open_layer(self.gpkg, "Main roads", "roads")
        loaded.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "255,0,0"})))
        layer_id = loaded.id()
        make_layer("roads", squares(2, y=9300000))
        new_id = next(i for i in self.project.mapLayers() if i != layer_id)
        self.ok(self.call("export_layer", layer=new_id, output_path="project.gpkg", overwrite=True))
        self.assertIs(self.project.mapLayer(layer_id), loaded)
        self.assertEqual((loaded.isValid(), loaded.name(), loaded.featureCount()), (True, "Main roads", 2))
        self.assertEqual(loaded.renderer().symbol().color().name(), "#ff0000")
        self.assertAlmostEqual(loaded.extent().yMinimum(), 9300000)

    def test_unsaved_edits_block_the_replacement(self):
        loaded = self.open_layer(self.gpkg, "Main roads", "roads")
        loaded.startEditing()
        loaded.changeAttributeValue(1, loaded.fields().indexOf("id"), 99)
        make_layer("roads", squares(2))
        new_id = next(i for i in self.project.mapLayers() if i != loaded.id())
        message = self.refused(self.call("export_layer", layer=new_id, output_path="project.gpkg", overwrite=True), "UNSAVED_EDITS")
        self.assertIn("Main roads", message)
        self.assertTrue(loaded.isModified())
        self.assertEqual(tables(self.gpkg)["roads"], 4)

    def test_a_failed_write_keeps_the_old_file(self):
        make_layer("roads", squares(2), rows=[[7, 1], [7, 2]], fields="fid:integer,id:integer")
        before = fingerprint(self.gpkg)
        for tool in GPKG_TOOLS:
            with self.subTest(tool=tool):
                message = self.refused(self.call(tool, **export_args(tool, "roads", "project.gpkg", overwrite=True)), "EXPORT_FAILED")
                self.assertIn("fid", message)
                self.assertEqual(fingerprint(self.gpkg), before)
                self.assertEqual(self.files(), ["project.gpkg"])

    def test_a_locked_file_gives_a_clear_error(self):
        make_layer("roads", squares(2))
        with closing(sqlite3.connect(self.gpkg, isolation_level=None)) as other_program:
            other_program.execute("BEGIN IMMEDIATE")
            result = self.call("export_layer", layer="roads", output_path="project.gpkg", overwrite=True)
            other_program.execute("ROLLBACK")
        self.assertIn("project.gpkg", self.refused(result, "EXPORT_FAILED"))
        self.assertEqual(tables(self.gpkg), {"parcels": 3, "rivers": 5, "roads": 4})

    def test_bundle_adds_style_and_metadata_to_an_existing_package(self):
        make_layer("survey", squares(2))
        result = self.ok(self.call("export_ogc_geopackage_bundle", layers=["survey"], output_path="project.gpkg"))
        self.assertTrue(result["tables_exported"][0]["embedded_qml_and_ogc_sld"])
        with closing(sqlite3.connect(self.gpkg)) as con:
            self.assertEqual(con.execute("SELECT f_table_name FROM layer_styles").fetchall(), [("survey",)])
            self.assertEqual(con.execute("SELECT count(*) FROM gpkg_metadata").fetchone(), (1,))


class FileFormatTests(QgisTestCase):
    def test_format_follows_the_file_name(self):
        make_layer("survey", squares(2))
        for tool in ("export_layer", "workspace_export_to_folder"):
            for name, driver in (("a.geojson", "GeoJSON"), ("a.fgb", "FlatGeobuf"), ("a.shp", "ESRI Shapefile"), ("a.csv", "CSV")):
                with self.subTest(tool=tool, name=name):
                    result = self.ok(self.call(tool, **export_args(tool, "survey", f"{tool}/{name}")))
                    self.assertTrue((self.folder / tool / name).is_file(), result)
                    layer = self.open_layer(self.folder / tool / name, "check")
                    self.assertEqual((layer.featureCount(), layer.storageType()), (2, driver))
                    self.project.removeMapLayer(layer.id())

    def test_kml_and_xlsx(self):
        make_layer("points", ["POINT(700000 9200000)", "POINT(700100 9200000)"])
        for tool in ("export_layer", "workspace_export_to_folder"):
            for ext in ("kml", "xlsx"):
                with self.subTest(tool=tool, ext=ext):
                    path = self.folder / tool / f"a.{ext}"
                    self.ok(self.call(tool, **export_args(tool, "points", str(path))))
                    layer = self.open_layer(path, "check")
                    self.assertEqual(layer.featureCount(), 2)
                    if ext == "kml":
                        self.assertAlmostEqual(layer.extent().xMinimum(), 106.811, places=2)
                    self.project.removeMapLayer(layer.id())
        self.assertEqual([f for f in self.files() if f.endswith(".gpkg")], [])

    def test_unknown_type_and_conflicting_format_are_refused(self):
        make_layer("survey", squares(2))
        for tool in ("export_layer", "workspace_export_to_folder"):
            with self.subTest(tool=tool):
                self.assertIn(".geojson", self.refused(self.call(tool, **export_args(tool, "survey", "a.dxf")), "UNSUPPORTED_FORMAT"))
        self.refused(self.call("workspace_export_to_folder", layers=["survey"], output_path="a.geojson", format="gpkg"), "UNSUPPORTED_FORMAT")
        self.refused(self.call("export_ogc_geopackage_bundle", layers=["survey"], output_path="a.geojson"), "UNSUPPORTED_FORMAT")
        self.assertEqual(self.files(), [])

    def test_nothing_is_written_into_a_file_geodatabase(self):
        (self.folder / "a.gdb").mkdir()
        make_layer("survey", squares(2))
        for tool in GPKG_TOOLS:
            for path in ("a.gdb", "a.gdb/survey", "a.gdb/survey.gpkg", "new.gdb", "new.gdb/survey", "new.gdb/survey.gpkg"):
                with self.subTest(tool=tool, path=path):
                    self.refused(self.call(tool, **export_args(tool, "survey", path)), "UNSUPPORTED_FORMAT")
        self.refused(self.call("workspace_export_to_folder", layers=["survey"], output_path="a.gdb", format="geojson"), "UNSUPPORTED_FORMAT")
        self.assertEqual((os.listdir(self.folder), self.files()), (["a.gdb"], []))

    def test_several_layers_need_a_folder_or_a_geopackage(self):
        make_layer("a", squares(1))
        make_layer("b", squares(2))
        self.refused(self.call("workspace_export_to_folder", output_path="all.geojson"), "UNSUPPORTED_FORMAT")
        self.assertEqual(self.files(), [])
        self.ok(self.call("workspace_export_to_folder", output_path="out", format="geojson", save_qml_style=False))
        self.assertEqual(self.files(), ["out/a.geojson", "out/b.geojson"])
        self.ok(self.call("workspace_export_to_folder", output_path="out"))
        self.assertEqual(tables(self.folder / "out" / "exported_layers.gpkg"), {"a": 1, "b": 2})

    def test_existing_file_needs_overwrite(self):
        make_layer("survey", squares(2))
        for tool in ("export_layer", "workspace_export_to_folder"):
            for ext in ("geojson", "shp", "csv"):
                with self.subTest(tool=tool, ext=ext):
                    path = self.folder / tool / f"a.{ext}"
                    path.parent.mkdir(exist_ok=True)
                    path.write_text("mine")
                    args = export_args(tool, "survey", str(path))
                    self.assertIn(path.name, self.refused(self.call(tool, **args), "FILE_EXISTS"))
                    self.assertEqual(path.read_text(), "mine")
                    self.ok(self.call(tool, **args, overwrite=True))
                    layer = self.open_layer(path, "check")
                    self.assertEqual(layer.featureCount(), 2)
                    self.project.removeMapLayer(layer.id())

    def test_replacing_a_shapefile_leaves_no_old_parts(self):
        make_layer("survey", squares(2))
        write_file(make_layer("old", squares(5), add=False), self.folder / "a.shp", "ESRI Shapefile")
        write_file(make_layer("other", squares(3), add=False), self.folder / "a.old.shp", "ESRI Shapefile")
        (self.folder / "a.qix").write_bytes(b"index of the old file")
        self.ok(self.call("export_layer", layer="survey", output_path="a.shp", overwrite=True))
        self.assertNotIn("a.qix", self.files())
        self.assertEqual(self.open_layer(self.folder / "a.shp", "new").featureCount(), 2)
        self.assertEqual(self.open_layer(self.folder / "a.old.shp", "other").featureCount(), 3)
        self.assertFalse([f for f in self.files() if not f.startswith(("a.old.", "a."))])

    def test_existing_style_file_is_kept(self):
        make_layer("survey", squares(2))
        (self.folder / "a.qml").write_text("my style")
        self.ok(self.call("workspace_export_to_folder", layers=["survey"], output_path="a.geojson"))
        self.assertEqual((self.folder / "a.qml").read_text(), "my style")
        self.ok(self.call("workspace_export_to_folder", layers=["survey"], output_path="a.geojson", overwrite=True))
        self.assertIn("<qgis", (self.folder / "a.qml").read_text(encoding="utf-8"))

    def test_selected_only_needs_a_selection(self):
        layer = make_layer("survey", squares(3))
        args = {"layers": ["survey"], "output_path": "a.gpkg", "selected_only": True}
        self.assertIn("survey", self.refused(self.call("workspace_export_to_folder", **args), "EMPTY_SELECTION"))
        self.assertEqual(self.files(), [])
        layer.selectByIds([1, 2])
        self.ok(self.call("workspace_export_to_folder", **args))
        self.assertEqual(tables(self.folder / "a.gpkg"), {"survey": 2})

    def test_layer_that_cannot_become_the_file_type(self):
        make_layer("codes", [None, None], kind="None")
        message = self.refused(self.call("export_layer", layer="codes", output_path="codes.shp"), "EXPORT_FAILED")
        self.assertIn("codes", message)
        self.assertEqual(self.files(), [])

    def test_the_layer_file_itself_is_refused(self):
        write_file(make_layer("old", squares(5), add=False), self.folder / "a.shp", "ESRI Shapefile")
        self.open_layer(self.folder / "a.shp", "a")
        before = fingerprint(self.folder / "a.shp")
        self.refused(self.call("export_layer", layer="a", output_path="a.shp", overwrite=True), "SOURCE_IS_TARGET")
        self.assertEqual(fingerprint(self.folder / "a.shp"), before)

    def test_replacing_counts_as_destructive(self):
        for tool in (*GPKG_TOOLS, "run_processing", "geoqc_repair_safely"):
            with self.subTest(tool=tool):
                self.assertEqual(self.danger(tool), "write")
                self.assertEqual(self.danger(tool, overwrite=False), "write")
                self.assertEqual(self.danger(tool, overwrite="false"), "write")
                self.assertEqual(self.danger(tool, overwrite=True), "destructive")
                self.assertIn("overwrite", self.registry.get_tool(tool).parameters["properties"])


class ProcessingOutputTests(ExportCase):
    def setUp(self):
        super().setUp()
        if not start_processing():
            self.skipTest("needs the Processing plugin")
        make_layer("survey", squares(2))

    def run_centroids(self, output, **extra):
        return self.call("run_processing", algorithm="native:centroids", parameters={"INPUT": "survey", "OUTPUT": str(output)}, **extra)

    def test_existing_package_is_never_replaced_as_a_whole(self):
        before = fingerprint(self.gpkg)
        self.assertIn("project.gpkg", self.refused(self.run_centroids(self.gpkg), "FILE_EXISTS"))
        self.assertIn("parcels", self.refused(self.run_centroids(self.gpkg, overwrite=True), "FILE_EXISTS"))
        self.assertEqual(fingerprint(self.gpkg), before)

    def test_existing_table_in_a_database_destination(self):
        target = f"ogr:dbname='{self.gpkg}' table=\"roads\" (geom)"
        self.assertIn("roads", self.refused(self.run_centroids(target), "FILE_EXISTS"))
        self.assertEqual(tables(self.gpkg)["roads"], 4)
        self.ok(self.run_centroids(target.replace("roads", "centers")))
        self.assertEqual(tables(self.gpkg), {"parcels": 3, "rivers": 5, "roads": 4, "centers": 2})

    def test_single_file_can_be_replaced_when_asked(self):
        path = self.folder / "c.gpkg"
        self.ok(self.run_centroids(path, add_to_project=False))
        self.refused(self.run_centroids(path, add_to_project=False), "FILE_EXISTS")
        self.ok(self.run_centroids(path, add_to_project=False, overwrite=True))
        self.ok(self.run_centroids("TEMPORARY_OUTPUT"))

    def test_file_used_by_a_layer_is_not_replaced(self):
        path = self.folder / "c.gpkg"
        self.ok(self.run_centroids(path, output_name="Centers"))
        self.assertIn("Centers", self.refused(self.run_centroids(path, overwrite=True), "FILE_IN_USE"))


class ConnectionExportTests(ExportCase):
    """`connection_query_or_write` with action export_layer."""

    def setUp(self):
        super().setUp()
        self.module = load("tools.browser_connection_tools")
        make_layer("survey", squares(2))

    def export(self, path, provider="ogr", **args):
        from qgis.core import QgsProviderRegistry

        uri = str(path) if provider == "ogr" else f"dbname='{path}'"
        conn = QgsProviderRegistry.instance().providerMetadata(provider).createConnection(uri, {})
        entry = load("core.connected_sources").BrowserConnectionEntry(
            key=f"{provider}::db", provider=provider, name="db", enabled=True, writable=True, supports_write=True)
        with mock.patch.object(self.module.ConnectedSourceStore, "resolve_active", lambda *_a, **_k: (entry, None)), \
                mock.patch.object(self.module, "_open_db_connection", lambda _e: conn):
            return self.call("connection_query_or_write", **{"connection": "db", "action": "export_layer", "source_layer": "survey", **args})

    def test_geopackage_connection(self):
        self.ok(self.export(self.gpkg, target_table="survey"))
        self.assertEqual(tables(self.gpkg), {"parcels": 3, "rivers": 5, "roads": 4, "survey": 2})
        self.assertIn("roads", self.refused(self.export(self.gpkg, target_table="roads"), "FILE_EXISTS"))
        self.assertEqual(tables(self.gpkg)["roads"], 4)
        self.ok(self.export(self.gpkg, target_table="roads", overwrite=True))
        self.assertEqual(tables(self.gpkg), {"parcels": 3, "rivers": 5, "roads": 2, "survey": 2})

    def test_own_table_is_refused(self):
        self.open_layer(self.gpkg, "Main roads", "roads")
        result = self.export(self.gpkg, source_layer="Main roads", target_table="roads", overwrite=True)
        self.refused(result, "SOURCE_IS_TARGET")
        self.assertEqual(tables(self.gpkg)["roads"], 4)

    def test_spatialite_connection(self):
        from qgis.core import QgsProject, QgsVectorFileWriter

        path = self.folder / "db.sqlite"
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName, opts.datasourceOptions, opts.layerName = "SQLite", ["SPATIALITE=YES"], "wells"
        QgsVectorFileWriter.writeAsVectorFormatV3(
            make_layer("wells", squares(3), add=False), str(path), QgsProject.instance().transformContext(), opts)

        self.ok(self.export(path, "spatialite", target_table="survey"))
        self.assertEqual((tables(path)["survey"], tables(path)["wells"]), (2, 3))
        self.refused(self.export(path, "spatialite", target_table="wells"), "FILE_EXISTS")
        self.assertEqual(tables(path)["wells"], 3)

    def test_wrong_layer(self):
        self.refused(self.export(self.gpkg, source_layer="surwey"), "LAYER_NOT_FOUND")

    def test_database_address(self):
        from qgis.core import QgsDataSourceUri

        base = "dbname='gis' host=db.example port=5432 authcfg=abc1234 sslmode=require"
        for provider, schema, expected in (("postgres", "", "public"), ("mssql", "", "dbo"), ("oracle", "", ""), ("postgres", "work", "work")):
            with self.subTest(provider=provider, schema=schema):
                uri = QgsDataSourceUri(self.module.build_export_uri(base, provider, schema, "new table", has_geometry=True))
                self.assertEqual((uri.schema(), uri.table(), uri.geometryColumn()), (expected, "new table", "geom"))
                self.assertEqual((uri.host(), uri.database(), uri.authConfigId()), ("db.example", "gis", "abc1234"))
        flat = QgsDataSourceUri(self.module.build_export_uri(base, "postgres", "", "codes", has_geometry=False))
        self.assertEqual(flat.geometryColumn(), "")

    def test_spaces_do_not_hide_the_danger(self):
        for action in ("export_layer", " export_layer ", "EXPORT_LAYER\n"):
            with self.subTest(action=action):
                self.assertEqual(self.danger("connection_query_or_write", action=action), "destructive")


if __name__ == "__main__":
    unittest.main()
