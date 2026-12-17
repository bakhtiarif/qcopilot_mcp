# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

import os
import unittest

from ._support import load

kugi = load("adapters.kugi")


class FakeApi:
    def __init__(self):
        self.calls = []

    def register_tool(self, **kwargs):
        self.calls.append(kwargs)
        return "kugi." + kwargs.get("name", "")


class KugiAdapterPureTests(unittest.TestCase):
    def test_planned_files_shp_gpkg(self):
        got = kugi.planned_output_files("D:/o", "jalan", ["shp", "gpkg"], True)
        want = [os.path.join("D:/o", "jalan" + ext)
                for ext in (".shp", ".shx", ".dbf", ".prj", ".cpg", ".qml", ".gpkg")]
        self.assertEqual(got, want)

    def test_planned_files_no_qml(self):
        got = kugi.planned_output_files("D:/o", "jalan", ["gpkg"], False)
        self.assertEqual(got, [os.path.join("D:/o", "jalan.gpkg")])

    def test_existing_outputs_partial(self):
        paths = kugi.planned_output_files("D:/o", "jalan", ["shp"], True)
        qml = os.path.join("D:/o", "jalan.qml")
        got = kugi.existing_outputs(paths, exists=lambda p: p == qml)
        self.assertEqual(got, [qml])

    def test_export_danger(self):
        self.assertEqual(kugi.export_danger({"overwrite": True}), "destructive")
        self.assertEqual(kugi.export_danger({"overwrite": "true"}), "write")
        self.assertEqual(kugi.export_danger({}), "write")

    LOCKED = {"FCODE", "OBJECTID"}
    AUTO = {"FCODE", "OBJECTID", "SRS_ID"}

    def test_field_action_constant_on_locked_is_ignored(self):
        action, issue = kugi.field_action("OBJECTID", {"mode": "constant", "constant": "1"},
                                          self.LOCKED, self.AUTO)
        self.assertEqual(action, "ignore")
        self.assertIn("OBJECTID", issue)

    def test_field_action_empty_on_auto_is_ignored(self):
        action, issue = kugi.field_action("SRS_ID", {"mode": "empty"}, self.LOCKED, self.AUTO)
        self.assertEqual(action, "ignore")
        self.assertIn("auto-filled by KUGI", issue)

    def test_field_action_constant_on_normal_field_applies(self):
        action, issue = kugi.field_action("NAMOBJ", {"mode": "constant", "constant": "x"},
                                          self.LOCKED, self.AUTO)
        self.assertEqual((action, issue), ("constant", ""))

    def test_register_fails_cleanly_without_package(self):
        api = FakeApi()
        with self.assertRaises(ImportError):
            kugi.register(api, "no_such_pkg_xyz")
        self.assertEqual(api.calls, [])


if __name__ == "__main__":
    unittest.main()
