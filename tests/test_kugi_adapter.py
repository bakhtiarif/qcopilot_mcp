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


class KugiFinalFixTests(unittest.TestCase):
    def test_normalize_code(self):
        self.assertEqual(kugi.normalize_code(" ba02020040 "), "BA02020040")
        self.assertEqual(kugi.normalize_code("CA02040160"), "CA02040160")
        for bad in ("", "A", "BA0202&x=1", "../x", "BA 02", "BA_02", "X" * 33, None, "BA\n02"):
            self.assertEqual(kugi.normalize_code(bad), "", bad)

    def test_schema_rejects_bad_code_before_calling_kugi(self):
        called = []

        class Err(Exception):
            pass

        fake_api = type("A", (), {"KugiApiError": Err,
                                  "fetch_schema": staticmethod(lambda c: called.append(c))})
        tools = kugi._KugiTools({"kugi_api": fake_api, "mapping": None, "builder": None,
                                 "validator": None})
        schema, err = tools._schema("x&force=1")
        self.assertIsNone(schema)
        self.assertEqual(err["code"], "BAD_ARGUMENT")
        self.assertEqual(called, [])
        tools._schema(" ab12 ")
        self.assertEqual(called, ["AB12"])

    def test_standardize_danger(self):
        self.assertEqual(kugi.standardize_danger({"dry_run": True}), "read")
        self.assertEqual(kugi.standardize_danger({"dry_run": "true"}), "write")
        self.assertEqual(kugi.standardize_danger({}), "write")

    def test_standardize_registered_with_dynamic_danger(self):
        fake = FakeApi()
        tools = {c["name"]: c for c in self._register(fake)}
        self.assertIs(tools["standardize_layer"]["dynamic_danger"], kugi.standardize_danger)

    def _register(self, fake):
        orig = kugi._load
        kugi._load = lambda pkg: {"kugi_api": None, "mapping": None, "builder": None,
                                  "validator": None}
        try:
            kugi.register(fake, "kugi")
        finally:
            kugi._load = orig
        return fake.calls

    def test_basename_problem(self):
        self.assertEqual(kugi.basename_problem("jalan_ln"), "")
        for bad in ("", ".", "..", "a/b", "a\\b", "a:b", "a<b", "a>b", 'a"b', "a|b", "a?b",
                    "a*b", "a\x01b"):
            self.assertTrue(kugi.basename_problem(bad), bad)


if __name__ == "__main__":
    unittest.main()
