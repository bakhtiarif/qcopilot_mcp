# SPDX-License-Identifier: GPL-2.0-or-later
"""B4 and B5: SQL that is called "read" must not change a database, and Processing must not write into a
Read-Only connection or folder."""
from __future__ import annotations

import unittest
from unittest import mock

from ._support import QgisTestCase, load, make_layer, square, tables, write_file

conn_tools = load("tools.browser_connection_tools")
sources = load("core.connected_sources")
folders = load("core.connected_folders")

ATTACKS = (
    "WITH a AS (SELECT '--' AS z) DELETE FROM kota WHERE nama='k0'",
    "SELECT '/*' AS a; DELETE FROM kota --*/",
    "WITH a AS (DELETE FROM kota RETURNING *) SELECT * FROM a",
    "WITH a AS (SELECT 1) REPLACE INTO kota (fid) VALUES (1)",
    "WITH a AS (SELECT 1) INSERT INTO kota (fid) VALUES (9)",
    "SELECT DropGeoTable('kota')",
    "SELECT DropTable(NULL, 'kota')",
    "SELECT pg_terminate_backend(42)",
    "SELECT pg_read_file('/etc/passwd')",
    "SELECT setval('kota_fid_seq', 1)",
    "SELECT load_extension('evil')",
    "SELECT writefile('a.txt', 'x')",
    "SELECT query_to_xml('DELETE FROM kota', true, true, '')",
    "SELECT lo_export(1, '/tmp/x')",
    "SELECT * FROM dblink('host=x', 'DELETE FROM kota') AS t(a int)",
    "SELECT ExportSHP('kota', 'geom', 'x', 'UTF-8')",
    "EXPLAIN ANALYZE SELECT 1",
    "SELECT E'\\'' AS a; DELETE FROM kota",
    "SELECT $$ ' $$ AS a; DELETE FROM kota",
    "SELECT 'unclosed",
)
SAFE = (
    "SELECT replace(nama, 'a', 'b') FROM kota",
    'SELECT "update", "delete" FROM kota',
    "SELECT 'DELETE FROM kota' AS words",
    "SELECT nama -- DELETE FROM kota\nFROM kota",
    "SELECT nama /* DROP TABLE kota */ FROM kota",
    "WITH a AS (SELECT 1 AS x) SELECT * FROM a",
    "SELECT [update] FROM kota",
    "SELECT count(*) FROM kota;",
    "EXPLAIN SELECT 1",
    "SELECT 'it''s' AS a",
)


class SqlFilterTests(unittest.TestCase):
    def test_every_attack_from_the_review_is_refused(self):
        for sql in ATTACKS:
            with self.subTest(sql):
                self.assertFalse(conn_tools.is_readonly_sql_safe(sql)[0])

    def test_safe_queries_are_not_refused(self):
        for sql in SAFE:
            with self.subTest(sql):
                self.assertEqual(conn_tools.is_readonly_sql_safe(sql), (True, ""))

    def test_postgres_runs_a_query_as_a_subquery(self):
        """PostgreSQL refuses a DELETE, also one in a WITH, inside a subquery: this holds even if the filter misses one."""
        wrapped = conn_tools.readonly_sql_for("postgres", "SELECT 1 -- note")
        self.assertTrue(wrapped.startswith("SELECT * FROM (\n"))
        self.assertIn("SELECT 1 -- note\n) AS", wrapped)
        self.assertEqual(conn_tools.readonly_sql_for("postgres", "SELECT 1;"), "SELECT * FROM (\nSELECT 1\n) AS q_copilot_read")
        self.assertEqual(conn_tools.readonly_sql_for("postgres", "EXPLAIN SELECT 1"), "EXPLAIN SELECT 1")
        self.assertEqual(conn_tools.readonly_sql_for("mssql", "WITH a AS (SELECT 1 AS x) SELECT * FROM a"),
                         "WITH a AS (SELECT 1 AS x) SELECT * FROM a")


class ReadOnlyFileTests(QgisTestCase):
    """A query without allow_mutation runs on a read-only opened GeoPackage or SpatiaLite file."""

    def setUp(self):
        super().setUp()
        self.gpkg = write_file(make_layer("kota", [square(0, 0), square(200, 0)], rows=[[1, "k0"], [2, "k1"]],
                                          fields="id:integer,nama:string", add=False), self.folder / "kota.gpkg", table="kota")

    def query(self, path, sql, provider="ogr", writable=True, **args):
        from qgis.core import QgsProviderRegistry

        uri = str(path) if provider == "ogr" else f"dbname='{path}'"
        conn = QgsProviderRegistry.instance().providerMetadata(provider).createConnection(uri, {})
        entry = sources.BrowserConnectionEntry(key=f"{provider}::db", provider=provider, name="db", enabled=True,
                                               writable=writable, supports_write=True)
        with mock.patch.object(conn_tools.ConnectedSourceStore, "resolve_active", lambda *_a, **_k: (entry, None)), \
                mock.patch.object(conn_tools, "_open_db_connection", lambda _e: conn):
            return self.call("connection_query_or_write", connection="db", sql=sql, **args)

    def test_a_select_returns_rows(self):
        result = self.ok(self.query(self.gpkg, "SELECT id, nama FROM kota ORDER BY id"))
        self.assertEqual((result["columns"][:2], result["rows"]), (["id", "nama"], [[1, "k0"], [2, "k1"]]))

    def test_spatial_functions_still_work(self):
        result = self.ok(self.query(self.gpkg, "SELECT ST_MinX(geom) AS x FROM kota ORDER BY id"))
        self.assertEqual(result["rows"], [[0.0], [200.0]])

    def test_the_review_attack_is_refused_on_a_read_only_connection(self):
        self.refused(self.query(self.gpkg, ATTACKS[0], writable=False), "READONLY_SQL_BLOCKED")
        self.assertEqual(tables(self.gpkg)["kota"], 2)

    def test_the_database_itself_refuses_a_write_that_the_filter_missed(self):
        with mock.patch.object(conn_tools, "is_readonly_sql_safe", lambda _sql: (True, "")):
            for writable in (False, True):
                with self.subTest(writable=writable):
                    self.assertIn("_error", self.query(self.gpkg, "DELETE FROM kota", writable=writable))
                    self.assertEqual(tables(self.gpkg)["kota"], 2)

    def test_spatialite_file_is_read_only_too(self):
        from qgis.core import QgsProject, QgsVectorFileWriter

        path = self.folder / "db.sqlite"
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName, opts.datasourceOptions, opts.layerName = "SQLite", ["SPATIALITE=YES"], "wells"
        QgsVectorFileWriter.writeAsVectorFormatV3(
            make_layer("wells", [square(0, 0)] * 3, add=False), str(path), QgsProject.instance().transformContext(), opts)
        self.assertEqual(self.ok(self.query(path, "SELECT count(*) FROM wells", "spatialite"))["rows"], [[3]])
        with mock.patch.object(conn_tools, "is_readonly_sql_safe", lambda _sql: (True, "")):
            self.assertIn("_error", self.query(path, "DELETE FROM wells", "spatialite"))
        self.assertEqual(tables(path)["wells"], 3)

    def test_mutation_on_a_read_write_connection_still_works_when_asked(self):
        self.ok(self.query(self.gpkg, "DELETE FROM kota WHERE nama = 'k0'", allow_mutation=True))
        self.assertEqual(tables(self.gpkg)["kota"], 1)


class ProcessingTargetTests(QgisTestCase):
    """B5: SQL and database import algorithms are refused before anybody is asked when the target is Read-Only."""

    def setUp(self):
        super().setUp()
        self.ro = self.tmp / "ro"
        self.ro.mkdir()
        folders.ConnectedFolderStore(self.settings).upsert_folder(str(self.ro), label="ro", writable=False)
        self.ro_gpkg = write_file(make_layer("roads", [square(0, 0)], add=False), self.ro / "roads.gpkg")
        self.rw_gpkg = write_file(make_layer("roads", [square(0, 0)], add=False), self.folder / "roads.gpkg")
        self.connections = [
            sources.BrowserConnectionEntry(key="postgres::kantor", provider="postgres", name="kantor", enabled=True,
                                           writable=False, supports_write=True),
            sources.BrowserConnectionEntry(key="postgres::kerja", provider="postgres", name="kerja", enabled=True,
                                           writable=True, supports_write=True),
            sources.BrowserConnectionEntry(key="postgres::mati", provider="postgres", name="mati", enabled=False,
                                           writable=True, supports_write=True),
        ]
        patcher = mock.patch.object(sources.ConnectedSourceStore, "list_merged_connections", lambda *_a, **_k: self.connections)
        patcher.start()
        self.addCleanup(patcher.stop)

    def precheck(self, algorithm, **parameters):
        spec = self.registry.get_tool("run_processing")
        return spec.run_precheck({"algorithm": algorithm, "parameters": parameters})

    def test_sql_on_a_file_in_a_read_only_folder_is_refused(self):
        for algorithm, params in (("native:spatialiteexecutesql", {"DATABASE": self.ro_gpkg, "SQL": "DELETE FROM roads"}),
                                  ("qgis:spatialiteexecutesql", {"DATABASE": self.ro_gpkg, "SQL": "DELETE FROM roads"}),
                                  ("native:importintospatialite", {"DATABASE": self.ro_gpkg, "INPUT": "x"}),
                                  ("native:truncatetable", {"INPUT": self.ro_gpkg + "|layername=roads"}),
                                  ("gdal:ogrinfo", {"INPUT": self.ro_gpkg, "EXTRA": "-sql \"DELETE FROM roads\""})):
            with self.subTest(algorithm):
                self.assertEqual(self.precheck(algorithm, **params)["code"], "READ_ONLY_TARGET")

    def test_a_layer_from_a_read_only_folder_is_found_too(self):
        layer = self.open_layer(self.ro_gpkg, "Jalan RO", "roads")
        self.assertEqual(self.precheck("native:truncatetable", INPUT=layer.id())["code"], "READ_ONLY_TARGET")
        self.assertEqual(self.precheck("native:truncatetable", INPUT="Jalan RO")["code"], "READ_ONLY_TARGET")

    def test_a_read_and_write_folder_is_not_refused(self):
        self.assertIsNone(self.precheck("native:spatialiteexecutesql", DATABASE=self.rw_gpkg, SQL="DELETE FROM roads"))
        self.assertIsNone(self.precheck("gdal:ogrinfo", INPUT=self.ro_gpkg, EXTRA="-so"))  # only reads

    def test_database_connections(self):
        refused = self.precheck("native:postgisexecutesql", DATABASE="kantor", SQL="DELETE FROM x")
        self.assertEqual(refused["code"], "READ_ONLY_TARGET")
        self.assertIn("kantor", refused["_error"])
        self.assertIsNone(self.precheck("native:postgisexecutesql", DATABASE="kerja", SQL="DELETE FROM x"))
        for name in ("mati", "unknown"):
            with self.subTest(name):
                self.assertEqual(self.precheck("native:importintopostgis", DATABASE=name, INPUT="a")["code"], "READ_ONLY_TARGET")
        self.assertEqual(self.precheck("gdal:importvectorintopostgisdatabaseavailableconnections", DATABASE="kantor", INPUT="a")["code"],
                         "READ_ONLY_TARGET")

    def test_reading_sql_on_a_read_only_connection_may_load(self):
        self.assertIsNone(self.precheck("native:postgisexecuteandloadsql", DATABASE="kantor", SQL="SELECT * FROM x"))
        self.assertEqual(self.precheck("native:postgisexecuteandloadsql", DATABASE="kantor", SQL="DELETE FROM x")["code"],
                         "READ_ONLY_TARGET")

    def test_other_algorithms_are_not_affected(self):
        self.assertIsNone(self.precheck("native:buffer", INPUT=self.ro_gpkg, DISTANCE=1, OUTPUT="TEMPORARY_OUTPUT"))


if __name__ == "__main__":
    unittest.main()
