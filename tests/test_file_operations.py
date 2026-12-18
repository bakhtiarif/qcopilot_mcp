# SPDX-License-Identifier: GPL-2.0-or-later
"""Workspace file tools: deletes go to the Recycle Bin, nothing is replaced unasked, loaded layers stay loaded."""
from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from ._support import QgisTestCase, load, make_layer, square, tables, write_file


def squares(n):
    return [square(700000 + i * 200, 9200000) for i in range(n)]


class FileCase(QgisTestCase):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "recycle bin"
        self.bin.mkdir()
        self.module = load("tools.workspace_folder_tools")
        patcher = mock.patch.object(self.module, "move_to_trash", self.fake_trash, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_trash(self, path):
        shutil.move(path, self.bin / Path(path).name)
        return True

    def manage(self, action, source="", destination=None, **extra):
        args = {"action": action, "source_path": source, **extra}
        if destination is not None:
            args["destination_path"] = destination
        return self.call("workspace_manage_files", **args)

    def text(self, name, content="x"):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def shapefile(self, name, n=2):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return Path(write_file(make_layer("x", squares(n), add=False), path, "ESRI Shapefile"))

    def package(self, name, table="parcels", n=2):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return Path(write_file(make_layer(table, squares(n), add=False), path, table=table))


class DeleteTests(FileCase):
    def test_a_connected_folder_is_never_deleted(self):
        self.text("notes.txt")
        for source in ("", "  ", "data", "data/", ".", str(self.folder), str(self.folder) + "/sub/..", str(self.tmp)):
            with self.subTest(source=source):
                self.assertIn("_error", self.manage("delete", source))
                self.assertEqual((self.files(), self.files(self.bin)), (["notes.txt"], []))

    def test_a_folder_around_another_connected_folder_is_kept(self):
        self.text("group/inner/a.txt")
        folders = load("core.connected_folders")
        folders.ConnectedFolderStore(self.settings).upsert_folder(str(self.folder / "group" / "inner"), label="inner", enabled=False)
        self.refused(self.manage("delete", "data/group"), "PROTECTED_FOLDER")
        self.refused(self.manage("rename", "data/group", "other"), "PROTECTED_FOLDER")
        self.assertEqual(self.files(), ["group/inner/a.txt"])

    def test_delete_goes_to_the_recycle_bin(self):
        self.text("notes.txt")
        self.text("sub/a.txt")
        self.assertTrue(self.ok(self.manage("delete", "notes.txt"))["in_recycle_bin"])
        self.ok(self.manage("delete", "sub"))
        self.assertEqual(self.files(), [])
        self.assertEqual(self.files(self.bin), ["notes.txt", "sub/a.txt"])

    def test_only_the_parts_of_this_shapefile(self):
        self.shapefile("roads.shp")
        self.shapefile("roads.main.shp")
        self.text("roads.txt")
        self.ok(self.manage("delete", "roads.shp"))
        kept = self.files()
        self.assertEqual([f for f in kept if not f.startswith("roads.main.")], ["roads.txt"])
        self.assertIn("roads.main.dbf", kept)
        self.assertIn("roads.dbf", self.files(self.bin))

    def test_layers_of_a_deleted_file_leave_the_project(self):
        path = self.package("a.gpkg")
        gone, kept = self.open_layer(path, "Parcels", "parcels").id(), make_layer("other", squares(1)).id()
        result = self.ok(self.manage("delete", "a.gpkg"))
        self.assertEqual(result["removed_layers"], ["Parcels"])
        self.assertEqual(list(self.project.mapLayers()), [kept])
        self.assertNotIn(gone, self.project.mapLayers())
        self.assertEqual(self.files(self.bin), ["a.gpkg"])

    def test_failed_delete_changes_nothing(self):
        layer = self.open_layer(self.package("a.gpkg"), "Parcels", "parcels")
        with mock.patch.object(self.module, "move_to_trash", lambda _p: False, create=True):
            message = self.refused(self.manage("delete", "a.gpkg"), "DELETE_FAILED")
        self.assertIn("Recycle Bin", message)
        self.assertEqual(self.files(), ["a.gpkg"])
        self.assertIs(self.project.mapLayer(layer.id()), layer)
        self.assertEqual((layer.isValid(), layer.featureCount()), (True, 2))

    def test_checking_a_file_never_gives_it_another_name(self):
        self.shapefile("roads.shp")
        before, real, calls = self.files(), os.rename, []

        def taken_after_the_first_rename(source, target):
            calls.append(source)
            if len(calls) > 1:
                raise PermissionError(13, "in use")
            real(source, target)

        with mock.patch.object(os, "rename", taken_after_the_first_rename):
            self.refused(self.manage("delete", "roads.shp"), "DELETE_FAILED")
        self.assertEqual((self.files(), self.files(self.bin)), (before, []))

    @unittest.skipUnless(os.name == "nt", "only Windows locks open files")
    def test_a_dataset_in_use_is_not_half_deleted(self):
        self.shapefile("a.shp")
        self.text("b/1.txt")
        self.text("b/2.txt")
        before = self.files()
        for source, used in (("a.shp", "a.shx"), ("b", "b/2.txt")):
            with self.subTest(source=source), open(self.folder / used):
                self.assertIn("Nothing was deleted", self.refused(self.manage("delete", source), "DELETE_FAILED"))
                self.assertEqual((self.files(), self.files(self.bin)), (before, []))

    def test_unsaved_edits_block_delete_and_rename(self):
        layer = self.open_layer(self.package("a.gpkg"), "Parcels", "parcels")
        layer.startEditing()
        layer.deleteFeature(1)
        for action, destination in (("delete", None), ("rename", "b.gpkg"), ("move", "sub/b.gpkg")):
            with self.subTest(action=action):
                self.assertIn("Parcels", self.refused(self.manage(action, "a.gpkg", destination), "UNSAVED_EDITS"))
        self.assertTrue(layer.isModified())
        self.assertEqual(self.files()[0], "a.gpkg")

    def test_spaces_do_not_hide_the_danger(self):
        for action in ("delete", " delete ", "DELETE\n"):
            with self.subTest(action=action):
                self.assertEqual(self.danger("workspace_manage_files", action=action), "destructive")
        self.assertEqual(self.danger("workspace_manage_files", action="copy"), "write")
        self.assertEqual(self.danger("workspace_manage_files", action="copy", overwrite=True), "destructive")


class CopyMoveTests(FileCase):
    def test_unknown_action_is_refused(self):
        self.text("a.txt")
        for action in ("archive", "", "remove"):
            with self.subTest(action=action):
                message = self.refused(self.manage(action, "a.txt", "b.txt"), "BAD_ARGUMENT")
                self.assertIn("rename", message)
        self.assertEqual(self.files(), ["a.txt"])

    def test_same_name_in_the_target_folder_needs_overwrite(self):
        for action in ("copy", "move"):
            with self.subTest(action=action):
                self.text("a.txt", "new")
                self.text("b/a.txt", "mine")
                self.assertIn("a.txt", self.refused(self.manage(action, "a.txt", "b"), "FILE_EXISTS"))
                self.assertEqual((self.folder / "b" / "a.txt").read_text(), "mine")
                self.assertEqual((self.folder / "a.txt").read_text(), "new")
                self.ok(self.manage(action, "a.txt", "b", overwrite=True))
                self.assertEqual((self.folder / "b" / "a.txt").read_text(), "new")
                self.assertEqual((self.folder / "a.txt").exists(), action == "copy")

    def test_a_table_next_to_the_target_is_not_replaced(self):
        self.shapefile("a.shp")
        self.text("b.dbf", "my own table")
        self.assertIn("b.dbf", self.refused(self.manage("copy", "a.shp", "b.shp"), "FILE_EXISTS"))
        self.assertEqual((self.folder / "b.dbf").read_text(), "my own table")

    def test_overwriting_a_dataset_replaces_all_its_parts(self):
        self.shapefile("a.shp", 3)
        self.shapefile("b.shp", 1)
        self.text("b.qix", "index of the old file")
        self.ok(self.manage("copy", "a.shp", "b.shp", overwrite=True))
        self.assertNotIn("b.qix", self.files())
        self.assertEqual(self.open_layer(self.folder / "b.shp", "b").featureCount(), 3)

    def test_parts_with_other_names_follow_the_dataset(self):
        self.shapefile("a.shp")
        self.text("a.shp.xml")
        self.text("dem.tif")
        self.text("dem.tfw")
        self.text("dem.tif.aux.xml")
        self.ok(self.manage("rename", "a.shp", "b.shp"))
        self.ok(self.manage("move", "dem.tif", "height/dtm.tif"))
        left = self.files()
        self.assertFalse([f for f in left if f.startswith(("a.", "dem."))], left)
        self.assertLessEqual({"b.shp", "b.dbf", "b.shp.xml", "height/dtm.tif", "height/dtm.tfw", "height/dtm.tif.aux.xml"}, set(left))

    def test_rename_stays_in_its_own_folder(self):
        self.text("sub/a.txt")
        result = self.ok(self.manage("rename", "sub/a.txt", "b.txt"))
        self.assertEqual(self.files(), ["sub/b.txt"])
        self.assertEqual(Path(result["path"]), self.folder / "sub" / "b.txt")

    def test_extension_rules(self):
        self.package("a.gpkg")
        self.text("notes.txt")
        self.refused(self.manage("rename", "a.gpkg", "a.shp"), "NOT_A_CONVERSION")
        self.ok(self.manage("rename", "a.gpkg", "parcels v1.2"))
        self.ok(self.manage("rename", "notes.txt", "notes.md"))
        self.assertEqual(self.files(), ["notes.md", "parcels v1.2.gpkg"])

    def test_change_of_letter_case_only(self):
        self.text("Notes.txt")
        self.ok(self.manage("rename", "Notes.txt", "notes.txt"))
        self.assertEqual(os.listdir(self.folder), ["notes.txt"])

    def test_source_and_target_must_differ(self):
        self.text("a.txt", "mine")
        for action in ("copy", "move", "rename"):
            with self.subTest(action=action):
                self.assertIn("_error", self.manage(action, "a.txt", "a.txt", overwrite=True))
                self.assertEqual((self.folder / "a.txt").read_text(), "mine")

    def test_destination_is_required(self):
        self.text("sub/a.txt")
        for action in ("copy", "move", "rename"):
            with self.subTest(action=action):
                self.refused(self.manage(action, "sub/a.txt"), "MISSING_PATH")
        self.assertEqual(self.files(), ["sub/a.txt"])

    def test_folders_are_not_merged_or_put_into_themselves(self):
        self.text("a/1.txt")
        self.text("b/a/mine.txt")
        for overwrite in (False, True):
            with self.subTest(overwrite=overwrite):
                self.refused(self.manage("copy", "a", "b", overwrite=overwrite), "FILE_EXISTS")
                self.assertIn("_error", self.manage("move", "a", "a/inside", overwrite=overwrite))
                self.assertIn("_error", self.manage("copy", "a", "a/inside", overwrite=overwrite))
        self.assertEqual(self.files(), ["a/1.txt", "b/a/mine.txt"])
        self.ok(self.manage("copy", "a", "c"))
        self.assertIn("c/1.txt", self.files())

    def test_nothing_is_put_into_a_file_geodatabase(self):
        for name in ("a.gdb/a1.gdbtable", "b.gdb/a1.gdbtable", "notes.txt", "a.kml"):
            self.text(name)
        before = self.files()
        for action in ("copy", "move"):
            for overwrite in (False, True):
                with self.subTest(action=action, overwrite=overwrite):
                    self.refused(self.manage(action, "a.gdb", "b.gdb", overwrite=overwrite), "FILE_EXISTS")
                    self.refused(self.manage(action, "a.kml", "b.gdb", overwrite=overwrite), "NOT_A_CONVERSION")
                    for target in ("b.gdb/", "b.gdb/notes.txt", "new.gdb/notes.txt", "b.gdb/sub/"):
                        self.assertIn("_error", self.manage(action, "notes.txt", target, overwrite=overwrite), target)
                    self.assertEqual(self.files(), before)
        self.assertEqual(sorted(os.listdir(self.folder)), ["a.gdb", "a.kml", "b.gdb", "notes.txt"])
        self.ok(self.manage("copy", "a.gdb", "copies/"))
        self.assertIn("copies/a.gdb/a1.gdbtable", self.files())

    def test_failed_move_puts_everything_back(self):
        self.shapefile("a.shp", 3)
        self.shapefile("b.shp", 1)
        before = self.files()
        real = os.rename

        def fails_on_dbf(source, target, **kwargs):
            if str(source).endswith("a.dbf"):
                raise PermissionError(13, "in use")
            return real(source, target, **kwargs)

        layer = self.open_layer(self.folder / "a.shp", "A")
        with mock.patch.object(os, "rename", fails_on_dbf):
            self.refused(self.manage("move", "a.shp", "b.shp", overwrite=True), "FILE_IN_USE")
        self.assertEqual(self.files(), before)
        self.assertEqual((layer.isValid(), layer.featureCount()), (True, 3))
        self.assertEqual(self.open_layer(self.folder / "b.shp", "B").featureCount(), 1)

    @unittest.skipUnless(os.name == "nt", "only Windows locks open files")
    def test_a_folder_with_an_open_file_is_not_half_moved(self):
        for name in ("a/1.txt", "a/2.txt", "a/3.txt"):
            self.text(name)
        with open(self.folder / "a" / "2.txt"):
            for action, target in (("move", "b"), ("rename", "c")):
                with self.subTest(action=action):
                    self.refused(self.manage(action, "a", target), "FILE_IN_USE")
                    self.assertEqual(self.files(), ["a/1.txt", "a/2.txt", "a/3.txt"])


class OtherDriveTests(FileCase):
    """The folder 'usb' behaves like another drive: nothing can be renamed into it or out of it."""

    def setUp(self):
        super().setUp()
        self.text("group/1.txt")
        self.text("group/sub/2.txt")
        real, usb = os.rename, str(self.folder / "usb")
        os.mkdir(usb)

        def rename(source, target, **kwargs):
            if str(source).startswith(usb) != str(target).startswith(usb):
                raise OSError(errno.EXDEV, "another drive")
            return real(source, target, **kwargs)

        patcher = mock.patch.object(os, "rename", rename)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_move(self):
        layer = self.open_layer(self.shapefile("a.shp", 3), "A")
        parts = [f for f in self.files() if f.startswith("a.")]
        self.ok(self.manage("move", "a.shp", "usb"))
        self.assertNotIn("note", self.ok(self.manage("move", "group", "usb")))
        self.assertEqual(self.files(), sorted([*(f"usb/{p}" for p in parts), "usb/group/1.txt", "usb/group/sub/2.txt"]))
        self.assertEqual((layer.isValid(), layer.featureCount()), (True, 3))

    def test_failed_move_changes_nothing(self):
        before = self.files()

        def disk_full(_source, target, **_options):
            os.mkdir(target)
            Path(target, "1.txt").write_text("x")
            raise OSError(errno.ENOSPC, "disk full")

        with mock.patch.object(shutil, "copytree", disk_full):
            self.assertIn("Nothing was changed", self.refused(self.manage("move", "group", "usb"), "FILE_OPERATION_FAILED"))
        self.assertEqual(self.files(), before)
        self.assertEqual(os.listdir(self.folder / "usb"), [])

    def blocked(self, function, part):
        """This function fails for paths that contain `part`, like for a file that another program opened."""
        real = getattr(shutil, function, None) or getattr(os, function)

        def run(path, *args, **kwargs):
            if part in str(path):
                raise PermissionError(13, "in use")
            return real(path, *args, **kwargs)

        return mock.patch.object(shutil if hasattr(shutil, function) else os, function, run)

    def test_original_that_cannot_be_removed_is_named(self):
        with self.blocked("rmtree", "group.qcopilot_"):
            note = self.ok(self.manage("move", "group", "usb"))["note"]
        left = [n for n in os.listdir(self.folder) if n.startswith("group")]
        self.assertEqual(len(left), 1)
        self.assertIn(left[0], note)
        self.assertEqual([f for f in self.files() if f.startswith("usb/")], ["usb/group/1.txt", "usb/group/sub/2.txt"])

    def test_original_that_cannot_get_its_name_back_is_named(self):
        with mock.patch.object(shutil, "copytree", side_effect=OSError(errno.ENOSPC, "disk full")), self.blocked("rename", "group.qcopilot_"):
            message = self.refused(self.manage("move", "group", "usb"), "FILE_OPERATION_FAILED")
        left = [n for n in os.listdir(self.folder) if n.startswith("group")]
        self.assertEqual(len(left), 1)
        self.assertIn(left[0], message)
        self.assertNotIn("Nothing was changed", message)


class LoadedLayerTests(FileCase):
    def styled(self, layer):
        from qgis.core import QgsCoordinateReferenceSystem, QgsFillSymbol, QgsSingleSymbolRenderer, QgsVectorLayerJoinInfo

        table = make_layer("codes", [None, None], rows=[[1, 10], [2, 20]], fields="id:integer,value:integer", kind="None")
        join = QgsVectorLayerJoinInfo()
        join.setJoinFieldName("id")
        join.setTargetFieldName("id")
        join.setJoinLayer(table)
        join.setUsingMemoryCache(True)
        layer.addJoin(join)
        layer.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "255,0,0"})))
        layer.setCrs(QgsCoordinateReferenceSystem("EPSG:32749"))
        layer.setOpacity(0.4)
        layer.setSubsetString('"id" > 1')
        layer.selectByIds([2])
        return layer

    def check(self, layer, layer_id, path):
        self.assertIs(self.project.mapLayer(layer_id), layer)
        self.assertTrue(layer.isValid())
        self.assertEqual(Path(layer.source().split("|")[0]), path)
        self.assertEqual([f["codes_value"] for f in layer.getFeatures()], [20])
        self.assertEqual((layer.renderer().symbol().color().name(), round(layer.opacity(), 2)), ("#ff0000", 0.4))
        self.assertEqual((layer.crs().authid(), layer.subsetString()), ("EPSG:32749", '"id" > 1'))

    def test_rename_keeps_the_layer(self):
        for name, new, table, make in (("a.gpkg", "b.gpkg", "parcels", self.package), ("c.shp", "d.shp", "", self.shapefile)):
            with self.subTest(name=name):
                layer = self.styled(self.open_layer(make(name), "My layer", table))
                layer_id = layer.id()
                result = self.ok(self.manage("rename", name, new))
                self.check(layer, layer_id, self.folder / new)
                self.assertEqual(layer.selectedFeatureIds(), [2])
                self.assertEqual(result["relinked_layers"], ["My layer"])
                self.assertNotIn(name, self.files())

    def test_moving_a_folder_keeps_its_layers(self):
        path = self.package("in/deep/a.gpkg")
        layer = self.styled(self.open_layer(path, "My layer", "parcels"))
        layer_id = layer.id()
        self.ok(self.manage("move", "in", "out/new"))
        self.check(layer, layer_id, self.folder / "out" / "new" / "deep" / "a.gpkg")

    def test_rename_keeps_csv_and_raster_layers(self):
        from osgeo import gdal
        from qgis.PyQt.QtCore import QUrl

        csv = self.text("my points.csv", "x,y,n\n1,2,a\n")
        raster = self.folder / "dem.tif"
        ds = gdal.GetDriverByName("GTiff").Create(str(raster), 4, 4, 1)
        ds.SetGeoTransform((700000, 10, 0, 9200000, 0, -10))
        ds = None
        points = self.open_layer(QUrl.fromLocalFile(str(csv)).toString() + "?delimiter=,&xField=x&yField=y", "Points", provider="delimitedtext")
        dem = self.open_layer(raster, "DEM", provider="gdal")
        dem.setOpacity(0.3)
        ids = (points.id(), dem.id())
        self.ok(self.manage("rename", "my points.csv", "points 2.csv"))
        self.ok(self.manage("rename", "dem.tif", "dtm.tif"))
        self.assertEqual((points.isValid(), points.featureCount(), dem.isValid(), round(dem.opacity(), 2)), (True, 1, True, 0.3))
        self.assertEqual((self.project.mapLayer(ids[0]), self.project.mapLayer(ids[1])), (points, dem))
        self.assertLessEqual({"dtm.tif", "points 2.csv"}, set(self.files()))
        self.assertFalse([f for f in self.files() if f.startswith(("dem", "my points"))])

    def test_edit_mode_without_changes_survives_a_rename(self):
        layer = self.open_layer(self.package("a.gpkg"), "Parcels", "parcels")
        layer.startEditing()
        self.ok(self.manage("rename", "a.gpkg", "b.gpkg"))
        self.assertTrue(layer.isValid() and layer.isEditable())
        layer.rollBack()

    def test_copy_leaves_an_edited_layer_alone(self):
        layer = self.open_layer(self.package("a.gpkg"), "Parcels", "parcels")
        layer_id = layer.id()
        layer.startEditing()
        layer.deleteFeature(1)
        result = self.ok(self.manage("copy", "a.gpkg", "b.gpkg"))
        self.assertIs(self.project.mapLayer(layer_id), layer)
        self.assertEqual((layer.isEditable(), layer.isModified(), layer.featureCount()), (True, True, 1))
        self.assertEqual(tables(self.folder / "b.gpkg"), {"parcels": 2})
        self.assertIn("Parcels", result["note"])
        layer.rollBack()

    def test_copy_of_a_package_in_use_is_complete(self):
        path = self.package("a.gpkg")
        with closing(sqlite3.connect(path, isolation_level=None)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("CREATE TABLE notes (t TEXT)")
            con.execute("INSERT INTO notes VALUES ('saved a moment ago')")
            self.ok(self.manage("copy", "a.gpkg", "b.gpkg"))
            self.ok(self.manage("copy", "a.gpkg", "sub/c.gpkg"))
        for name in ("b.gpkg", "sub/c.gpkg"):
            with closing(sqlite3.connect(self.folder / name)) as copy:
                self.assertEqual(copy.execute("SELECT t FROM notes").fetchall(), [("saved a moment ago",)])

    def test_open_attribute_table_neither_locks_the_file_nor_loses_its_rows(self):
        from qgis.core import QgsFeatureRequest
        from qgis.gui import QgsAttributeEditorContext, QgsDualView, QgsMapCanvas
        from qgis.PyQt import sip

        self.package("new.gpkg", n=4)
        layer = self.open_layer(self.package("a.gpkg"), "Parcels", "parcels")
        canvas, table = QgsMapCanvas(), QgsDualView()
        table.init(layer, canvas, QgsFeatureRequest(), QgsAttributeEditorContext())
        try:
            self.assertEqual(table.featureCount(), 2)
            self.ok(self.manage("rename", "a.gpkg", "b.gpkg"))
            self.assertEqual(table.featureCount(), 2)
            self.ok(self.manage("copy", "new.gpkg", "b.gpkg", overwrite=True))
            self.assertEqual(table.featureCount(), 4)
            make_layer("survey", squares(3))
            self.ok(self.call("export_layer", layer="survey", output_path="b.gpkg", table_name="parcels", overwrite=True))
            self.assertEqual(table.featureCount(), 3)
        finally:
            sip.delete(table)
            sip.delete(canvas)
        self.ok(self.manage("delete", "b.gpkg"))

    def test_layer_without_data_in_the_new_file_is_reported(self):
        self.package("new.gpkg", "other")
        layer = self.open_layer(self.package("a.gpkg"), "Parcels", "parcels")
        seen = []
        layer.isValidChanged.connect(lambda: seen.append(layer.isValid()))
        result = self.ok(self.manage("copy", "new.gpkg", "a.gpkg", overwrite=True))
        self.assertFalse(layer.isValid())
        self.assertEqual(seen, [False], "the layer panel must show the layer as unavailable")
        self.assertEqual(result["relinked_layers"], [])
        self.assertIn("Parcels", result["note"])

    def test_replaced_file_stays_loaded(self):
        self.package("new.gpkg", n=4)
        layer = self.open_layer(self.package("a.gpkg"), "Parcels", "parcels")
        self.ok(self.manage("copy", "new.gpkg", "a.gpkg", overwrite=True))
        self.assertIs(self.project.mapLayer(layer.id()), layer)
        self.assertEqual((layer.isValid(), layer.featureCount()), (True, 4))


class WriteFileTests(FileCase):
    def write(self, path, **args):
        return self.call("workspace_write_file", file_path=path, **args)

    def test_only_text_files(self):
        before = self.package("a.gpkg").read_bytes()
        for name in ("a.gpkg", "new.tif", "run.exe", "run.bat", "a.shp"):
            with self.subTest(name=name):
                self.refused(self.write(name, content="hello"), "NOT_A_TEXT_FILE")
        self.assertEqual((self.folder / "a.gpkg").read_bytes(), before)
        self.assertEqual(self.files(), ["a.gpkg"])

    def test_binary_or_other_encoding_behind_a_text_name(self):
        for content in (b"PK\x03\x04\x00\x00", "caf\xe9;1\n".encode("cp1252")):
            for args in ({"mode": "append", "content": "x"}, {"mode": "replace_text", "old_text": "1", "new_text": "2"}):
                with self.subTest(content=content, mode=args["mode"]):
                    path = self.folder / "a.csv"
                    path.write_bytes(content)
                    self.refused(self.write("a.csv", **args), "NOT_A_TEXT_FILE")
                    self.assertEqual(path.read_bytes(), content)

    def test_unknown_mode_or_missing_content_keeps_the_file(self):
        path = self.text("a.txt", "mine")
        self.refused(self.write("a.txt", mode="replace", old_text="mine", new_text="yours"), "BAD_ARGUMENT")
        self.refused(self.write("a.txt"), "MISSING_CONTENT")
        self.refused(self.write("a.txt", mode="append"), "MISSING_CONTENT")
        self.assertEqual(path.read_text(), "mine")

    def test_empty_old_text_is_refused(self):
        path = self.text("a.txt", "mine")
        self.refused(self.write("a.txt", mode="replace_text", old_text="", new_text="Z"), "MISSING_CONTENT")
        self.assertEqual(path.read_text(), "mine")

    def test_line_endings(self):
        path = self.folder / "a.txt"
        self.ok(self.write("a.txt", content="x\r\ny\n"))
        self.assertEqual(path.read_bytes(), b"x\r\ny\n")
        path.write_bytes(b"one\r\ntwo\r\nthree\r\n")
        self.ok(self.write("a.txt", mode="replace_text", old_text="one\ntwo", new_text="1\n2"))
        self.assertEqual(path.read_bytes(), b"1\r\n2\r\nthree\r\n")
        self.ok(self.write("a.txt", mode="replace_text", old_text="three", new_text="3\n4"))
        self.ok(self.write("a.txt", mode="append", content="5\n"))
        self.assertEqual(path.read_bytes(), b"1\r\n2\r\n3\r\n4\r\n5\r\n")
        path.write_bytes(b"one\ntwo\n")
        self.ok(self.write("a.txt", mode="replace_text", old_text="one\r\ntwo", new_text="1\r\n2"))
        self.assertEqual(path.read_bytes(), b"1\n2\n")

    def test_failed_write_leaves_no_temporary_file(self):
        self.text("a.txt", "mine")
        with mock.patch.object(self.module.os, "replace", side_effect=PermissionError(13, "in use")):
            self.refused(self.write("a.txt", content="new", overwrite=True), "FILE_IN_USE")
        self.assertEqual(self.files(), ["a.txt"])
        self.assertEqual((self.folder / "a.txt").read_text(), "mine")

    def test_normal_use(self):
        self.ok(self.write("notes/a.md", content="# One\n"))
        self.ok(self.write("notes/a.md", mode="append", content="two\n"))
        result = self.ok(self.write("notes/a.md", mode="replace_text", old_text="o", new_text="0"))
        self.assertEqual((self.folder / "notes" / "a.md").read_text(), "# One\ntw0\n")
        self.assertEqual(result["matches_found"], 1)
        self.ok(self.write("README", content="x"))
        self.ok(self.write("style.json", content={"name": "Jalan", "width": 2}))  # some models send the JSON itself
        self.assertEqual((self.folder / "style.json").read_text(), '{\n  "name": "Jalan",\n  "width": 2\n}')
        self.assertEqual(self.files(), ["README", "notes/a.md", "style.json"])


if __name__ == "__main__":
    unittest.main()
