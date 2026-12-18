# SPDX-License-Identifier: GPL-2.0-or-later
"""Unsaved edits, temporary layers and unsaved projects are only thrown away after the user has seen what is lost."""
from __future__ import annotations

import unittest

from ._support import QgisTestCase, load, make_layer, square, start_processing, write_file

approval = load("core.approval")
SQUARES = [square(0, 0), square(200, 0), square(400, 0)]


class LossCase(QgisTestCase):
    def question(self, tool, mode="autopilot", **args):
        """The question to the user before this call; None when it runs right away."""
        spec = self.registry.get_tool(tool)
        checked, error = spec.check(args)
        self.assertIsNone(error)
        return approval.approval_for(spec, checked, mode, set(), notices=spec.collect_notices(checked))

    def asked(self, tool, *parts, **args):
        """The user is asked in Autopilot too, and the question contains all `parts`."""
        question = self.question(tool, **args)
        self.assertIsNotNone(question, "not asked")
        for part in parts:
            self.assertIn(part, "\n".join(question.notices))

    def precheck(self, tool, **args):
        return self.registry.get_tool(tool).run_precheck(args)

    def saved_layer(self, name="Parcels"):
        """A layer on a GeoPackage, so that nothing is lost when it is removed."""
        return self.open_layer(write_file(make_layer(name, SQUARES, add=False), self.folder / f"{name}.gpkg", table=name), name, name)

    def edit(self, layer, label="Deleted one, moved one"):
        """One feature deleted, one changed and two new ones, like a user does it."""
        from qgis.core import QgsFeature, QgsGeometry

        ids = sorted(layer.allFeatureIds())
        if not layer.isEditable():
            layer.startEditing()
        layer.beginEditCommand(label)
        layer.deleteFeature(ids[0])
        layer.changeAttributeValue(ids[1], layer.fields().lookupField("id"), 77)
        layer.changeGeometry(ids[1], QgsGeometry.fromWkt(square(900, 900)))
        for _ in range(2):
            feature = QgsFeature(layer.fields())
            feature.setGeometry(QgsGeometry.fromWkt(square(0, 0)))
            layer.addFeature(feature)
        layer.endEditCommand()


class RemoveLayerTests(LossCase):
    def test_the_step_says_which_layer_is_removed(self):
        for ref, name in (("Parcels", "Parcels"), ("RTRW 2020/2040", "RTRW 2020/2040"), ("Kota/Kab.", "Kota/Kab."),
                          ("https://e.com/a.geojson", "https://e.com/a.geojson"), ("D:/data/roads.shp", "roads.shp"), ("D:\\data\\a.gpkg|layername=Roads", "Roads"), ("/data/roads", "roads")):
            with self.subTest(ref):
                step = load("core.output_guard").humanize_tool_call("manage_layer_tree", self.removal(ref))
                self.assertEqual(step, f"Removing layer {name} from the project")

    def remove(self, ref):
        return self.call("manage_layer_tree", action="remove_layer", layer=ref)

    def removal(self, ref):
        return {"action": "remove_layer", "layer": ref}

    def test_a_temporary_layer_of_the_user(self):
        make_layer("Digitasi", SQUARES)
        self.asked("manage_layer_tree", "Digitasi", "3 features", **self.removal("Digitasi"))
        self.assertIn("3 features", str(self.ok(self.remove("Digitasi"))["lost"]))
        self.assertEqual(len(self.project.mapLayers()), 0)

    def test_unsaved_edits_are_counted(self):
        self.edit(self.saved_layer())
        self.asked("manage_layer_tree", "Parcels", "2 new", "1 changed", "1 deleted", **self.removal("Parcels"))

    def test_changed_fields_are_counted(self):
        from qgis.core import QgsField

        layer = self.saved_layer()
        layer.startEditing()
        layer.addAttribute(QgsField("extra", layer.fields().field("id").type()))
        self.asked("manage_layer_tree", "1 field", **self.removal("Parcels"))

    def test_nothing_to_lose(self):
        self.saved_layer()
        make_layer("Empty", [None], kind="Point")
        self.project.mapLayersByName("Empty")[0].dataProvider().truncate()
        make_layer("Scratch", SQUARES).setCustomProperty("skipMemoryLayersCheck", 1)
        for name in ("Parcels", "Empty", "Scratch"):
            with self.subTest(name):
                self.assertIsNone(self.question("manage_layer_tree", **self.removal(name)))
                question = self.question("manage_layer_tree", "careful", **self.removal(name))
                self.assertEqual((question.danger, question.session_key, question.notices), ("destructive", None, ()))
                self.assertNotIn("lost", self.ok(self.remove(name)))

    @unittest.skipUnless(start_processing(), "needs the Processing plugin")
    def test_a_result_of_the_tools_is_shown_but_not_asked_in_autopilot(self):
        self.saved_layer()
        result = self.ok(self.call("run_processing", algorithm="native:centroids", parameters={"INPUT": "Parcels"}))
        layer = next(lyr for lyr in self.project.mapLayers().values() if lyr.providerType() == "memory")
        self.assertIsNone(self.question("manage_layer_tree", **self.removal(layer.id())), result)
        self.assertIn("3 features", self.question("manage_layer_tree", "careful", **self.removal(layer.id())).notices[0])
        copy = layer.clone()
        self.project.addMapLayer(copy)
        self.asked("manage_layer_tree", "3 features", **self.removal(copy.id()))
        layer.startEditing()
        layer.commitChanges()
        self.asked("manage_layer_tree", "3 features", **self.removal(layer.id()))

    def test_annotations(self):
        from qgis.core import QgsAnnotationLayer, QgsAnnotationMarkerItem, QgsPoint

        layer = QgsAnnotationLayer("Catatan", QgsAnnotationLayer.LayerOptions(self.project.transformContext()))
        layer.addItem(QgsAnnotationMarkerItem(QgsPoint(1, 1)))
        self.project.addMapLayer(layer)
        self.asked("manage_layer_tree", "Catatan", "1 annotation", **self.removal("Catatan"))

    def test_two_layers_with_the_same_name(self):
        first, second = make_layer("Jalan", SQUARES), make_layer("Jalan", SQUARES)
        error = self.precheck("manage_layer_tree", **self.removal("Jalan"))
        self.assertEqual(error["code"], "AMBIGUOUS_LAYER")
        for layer in (first, second):
            self.assertIn(layer.id(), str(error))
        self.refused(self.remove("jalan"), "AMBIGUOUS_LAYER")
        self.assertEqual(len(self.project.mapLayers()), 2)
        keep = first.id()
        self.ok(self.remove(second.id()))
        self.assertEqual(list(self.project.mapLayers()), [keep])
        self.assertEqual(self.precheck("manage_layer_tree", **self.removal("Sungai"))["code"], "LAYER_NOT_FOUND")

    def test_other_actions_stay_a_normal_change(self):
        make_layer("Digitasi", SQUARES)
        for args in ({"action": "create_group", "group_name": "G"}, {"action": "duplicate_layer", "layer": "Digitasi"},
                     {"action": "move_to_group", "layer": "Digitasi", "group_name": "G"}):
            with self.subTest(args):
                self.assertEqual(self.danger("manage_layer_tree", **args), "write")
                self.assertIsNone(self.precheck("manage_layer_tree", **args))
                self.assertIsNone(self.question("manage_layer_tree", **args))


class ProjectTests(LossCase):
    def setUp(self):
        super().setUp()
        self.project.write(str(self.folder / "other.qgz"))
        self.project.setFileName("")

    def calls(self, **more):
        return ("new_project", more), ("open_project", {"path": "other.qgz", **more})

    def save(self, name="mine.qgz"):
        self.assertTrue(self.project.write(str(self.folder / name)))
        self.assertFalse(self.project.isDirty())

    def test_unsaved_work_is_listed_and_kept(self):
        self.edit(self.saved_layer())
        make_layer("Digitasi", SQUARES)
        for tool, args in self.calls():
            with self.subTest(tool):
                error = self.precheck(tool, **args)
                self.assertEqual(error["code"], "UNSAVED_CHANGES")
                for part in ("Parcels", "2 new", "Digitasi", "3 features", "never been saved"):
                    self.assertIn(part, error["_error"])
                self.refused(self.call(tool, **args), "UNSAVED_CHANGES")
                self.refused(self.call(tool, discard_unsaved_changes=False, **args), "UNSAVED_CHANGES")
        self.assertEqual(len(self.project.mapLayers()), 2)
        self.assertTrue(self.project.mapLayersByName("Parcels")[0].isModified())

    def test_discarding_is_asked_in_every_mode(self):
        self.edit(self.saved_layer())
        make_layer("Digitasi", SQUARES)
        for tool, args in self.calls(discard_unsaved_changes=True):
            with self.subTest(tool):
                self.assertIsNone(self.precheck(tool, **args))
                self.asked(tool, "Parcels", "2 new", "Digitasi", "3 features", "never been saved", **args)
        self.ok(self.call("new_project", discard_unsaved_changes=True, title="New"))
        self.assertEqual((len(self.project.mapLayers()), self.project.title()), (0, "New"))

    def test_changes_of_a_saved_project(self):
        self.saved_layer()
        self.save()
        self.project.setTitle("changed")
        self.asked("new_project", "project 'mine'", discard_unsaved_changes=True)

    def test_a_saved_project_is_not_asked(self):
        self.saved_layer()
        self.save()
        for tool, args in self.calls():
            with self.subTest(tool):
                self.assertIsNone(self.precheck(tool, **args))
                self.assertIsNone(self.question(tool, **args))
                self.assertEqual(self.question(tool, "careful", **args).danger, "destructive")
        self.ok(self.call("open_project", path="other.qgz"))
        self.assertEqual(len(self.project.mapLayers()), 0)

    def test_temporary_layers_are_not_in_a_saved_project(self):
        make_layer("Digitasi", SQUARES)
        result = self.ok(self.call("save_project", path="mine.qgz"))
        self.assertIn("Digitasi", result["note"])
        for tool, args in self.calls():
            with self.subTest(tool):
                self.assertIn("Digitasi", self.precheck(tool, **args)["_error"])

    def test_an_empty_project_has_nothing_to_lose(self):
        from qgis.core import QgsCoordinateReferenceSystem, QgsPrintLayout

        self.project.clear()
        self.project.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        self.assertTrue(self.project.isDirty())
        self.assertIsNone(self.precheck("new_project"))
        layout = QgsPrintLayout(self.project)
        layout.setName("Peta")
        self.project.layoutManager().addLayout(layout)
        self.assertEqual(self.precheck("new_project")["code"], "UNSAVED_CHANGES")

    def test_a_project_that_cannot_be_opened_keeps_the_current_one(self):
        (self.folder / "broken.qgz").write_bytes(b"not a project")
        layer = self.saved_layer()
        self.edit(layer)
        self.refused(self.call("open_project", path="broken.qgz", discard_unsaved_changes=True), "OPEN_FAILED")
        self.assertTrue(layer.isModified())
        self.assertEqual(self.precheck("open_project", path="missing.qgz")["code"], "FILE_NOT_FOUND")
        self.assertEqual(self.precheck("open_project", path=str(self.tmp / "x.qgz"))["code"], "PATH_NOT_ALLOWED")
        self.assertEqual(self.precheck("new_project", crs="EPSG:99999999")["code"], "BAD_CRS")


class RollbackTests(LossCase):
    def test_edits_of_the_user_are_asked_in_every_mode(self):
        self.edit(self.saved_layer("Parcels"))
        self.edit(self.saved_layer("Roads"))
        self.saved_layer("Rivers").startEditing()
        self.asked("manage_layer_editing", "Parcels", "2 new", action="rollback", layer="Parcels")
        self.asked("manage_layer_editing", "Parcels", "Roads", action="rollback", all_layers=True)
        self.assertNotIn("Rivers", str(self.question("manage_layer_editing", action="rollback", all_layers=True)))
        self.assertIsNone(self.question("manage_layer_editing", action="rollback", layer="Rivers"))
        self.assertIsNone(self.question("manage_layer_editing", action="save", layer="Parcels"))

    def test_edits_of_the_tools_are_shown_but_not_asked_in_autopilot(self):
        layer = self.saved_layer()
        rollback = {"action": "rollback", "layer": "Parcels"}
        self.ok(self.call("edit_features", layer="Parcels", action="update", where="id = 1", attributes={"id": 5}))
        self.ok(self.call("calculate_field", layer="Parcels", field="area", expression="$area"))
        self.assertIsNone(self.question("manage_layer_editing", **rollback))
        self.assertIn("Parcels", self.question("manage_layer_editing", "careful", **rollback).notices[0])
        self.edit(layer, "Q-Copilot looks like a tool")
        self.asked("manage_layer_editing", "2 new", **rollback)
        layer.undoStack().undo()
        self.assertIsNone(self.question("manage_layer_editing", **rollback), "the edit of the user is undone")


if __name__ == "__main__":
    unittest.main()
