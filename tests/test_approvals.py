# SPDX-License-Identifier: GPL-2.0-or-later
"""When the user is asked before a tool runs, and what "Allow for this session" covers."""
from __future__ import annotations

import unittest
from unittest import mock

from ._support import FakeSettings, QgisTestCase, load, make_layer, start_processing, write_file

approval = load("core.approval")
reg = load("core.tool_registry")


def spec(danger="write", **kw):
    return reg.ToolSpec(name="files", description="d", parameters={}, handler=dict, danger=danger, **kw)


class PolicyTests(unittest.TestCase):
    def ask(self, danger, mode="careful", approved=(), notices=(), outside=(), **kw):
        return approval.approval_for(spec(danger, **kw), {"action": "rename"}, mode, set(approved), notices=notices, outside_paths=outside)

    def test_reading_is_never_asked(self):
        for mode in ("ask", "careful", "autopilot"):
            self.assertIsNone(self.ask("read", mode))

    def test_a_change_is_asked_until_it_is_allowed_for_the_session(self):
        question = self.ask("write")
        self.assertEqual((question.danger, question.session_key), ("write", "files:rename:write"))
        self.assertIn("files", question.session_scope)
        self.assertIn("rename", question.session_scope)
        self.assertIsNone(self.ask("write", approved=[question.session_key]))
        self.assertIsNone(self.ask("write", "autopilot"))

    def test_a_destructive_call_is_asked_every_time(self):
        question = self.ask("destructive", approved=["files:rename:destructive", "files:rename:write", "files"])
        self.assertEqual((question.session_key, question.session_scope), (None, ""))
        self.assertIsNone(self.ask("destructive", "autopilot"))

    def test_files_outside_the_folders_and_lost_work_are_asked_in_every_mode(self):
        lost = [approval.Notice("12 features would be lost")]
        for mode in ("careful", "autopilot"):
            for danger in ("read", "write", "destructive"):
                with self.subTest(mode=mode, danger=danger):
                    question = self.ask(danger, mode, approved=["files:rename:write"], notices=lost)
                    self.assertEqual((question.notices, question.session_key), (("12 features would be lost",), None))
                    question = self.ask(danger, mode, approved=["files:rename:write"], outside=["C:/x.gpkg"])
                    self.assertEqual((question.outside_paths, question.session_key), (("C:/x.gpkg",), None))

    def test_a_notice_about_own_results_is_shown_but_does_not_ask(self):
        own = [approval.Notice("own result", always_ask=False)]
        self.assertIsNone(self.ask("destructive", "autopilot", notices=own))
        self.assertEqual(self.ask("destructive", notices=own).notices, ("own result",))
        self.assertEqual(self.ask("write", notices=own).session_key, "files:rename:write")

    def test_replacing_something_is_said(self):
        for flag in ("overwrite", "replace"):
            tool = spec(dynamic_danger=reg.overwrite_danger)
            self.assertIn("replace", approval.approval_for(tool, {flag: True}, "careful", ()).notices[0])
            self.assertEqual(approval.approval_for(tool, {flag: False}, "careful", ()).notices, ())
            self.assertIsNone(approval.approval_for(tool, {flag: True}, "autopilot", ()))

    def test_tools_that_always_confirm(self):
        for mode in ("careful", "autopilot"):
            self.assertIsNone(self.ask("read", mode, approved=["files:rename:read"], always_confirm=True).session_key)

    def test_a_broken_key_is_never_remembered(self):
        def boom(_args):
            raise RuntimeError("x")

        for key in (boom, lambda a: "", lambda a: 42):
            self.assertIsNone(self.ask("write", approved=["files"], approval_key=key).session_key)


class NoticeTests(unittest.TestCase):
    def test_a_failing_check_asks(self):
        def boom(_args):
            raise RuntimeError("secret-detail")

        self.assertEqual(spec().collect_notices({}), [])
        found = spec(notices=boom).collect_notices({})
        self.assertTrue(found[0].always_ask)
        self.assertNotIn("secret-detail", found[0].text)
        self.assertIn("code", found[0].text)


class ToolKeyTests(unittest.TestCase):
    """One answer covers one tool, one action and one danger level."""

    @classmethod
    def setUpClass(cls):
        cls.registry = load("tools").build_default_registry(FakeSettings())

    def key(self, tool, args):
        checked, error = self.registry.get_tool(tool).check(args)
        self.assertIsNone(error)
        question = approval.approval_for(self.registry.get_tool(tool), checked, "careful", set())
        return question.session_key if question else "not asked"

    def test_keys(self):
        files = {"source_path": "a.txt", "destination_path": "b.txt"}
        for tool, args, key in (
            ("workspace_manage_files", {"action": "rename", **files}, "workspace_manage_files:rename:write"),
            ("workspace_manage_files", {"action": "rename ", **files}, "workspace_manage_files:rename:write"),
            ("workspace_manage_files", {"action": "rename", "overwrite": True, **files}, None),
            ("workspace_manage_files", {"action": "delete", **files}, None),
            ("run_processing", {"algorithm": "native:buffer", "parameters": {"INPUT": "a"}}, "run_processing:native:buffer:write"),
            ("edit_features", {"action": "update", "fids": [1]}, "edit_features:update:write"),
            ("edit_features", {"action": "update", "fids": [1], "commit": "true"}, None),
            ("edit_features", {"action": "update", "fids": [1], "commit": "false"}, "edit_features:update:write"),
            ("edit_features", {"action": "delete", "fids": [1]}, None),
            ("set_layer_style", {"layer": "a", "color": "red"}, "set_layer_style:write"),
            ("connection_query_or_write", {"connection": "c", "sql": "SELECT 1"}, "not asked"),
            ("connection_query_or_write", {"connection": "c", "sql": "INSERT INTO t VALUES (1)", "allow_mutation": True}, None),
            ("connection_query_or_write", {"connection": "c", "action": "export_layer", "source_layer": "a"}, None),
            ("new_project", {}, None), ("open_project", {"path": "a.qgz"}, None),
            ("save_project", {}, "save_project:write"), ("save_project", {"path": "a.qgz", "overwrite": True}, None),
        ):
            with self.subTest(tool=tool, args=args):
                self.assertEqual(self.key(tool, args), key)

    def test_processing_that_changes_data_in_place_is_destructive(self):
        for name in ("native:truncatetable", "qgis:truncatetable", "native:postgisexecutesql", "qgis:postgisexecuteandloadsql",
                     "native:spatialiteexecutesql", "native:importintopostgis", "qgis:importintospatialite", "gdal:rasterize_over",
                     "gdal:importvectorintopostgisdatabasenewconnection", "gdal:assignprojection", " native:truncatetable"):
            with self.subTest(name):
                self.assertIsNone(self.key("run_processing", {"algorithm": name, "parameters": {"INPUT": "a"}}))
        self.assertEqual(self.key("run_processing", {"algorithm": "native:assignprojection", "parameters": {"INPUT": "a"}}),
                         "run_processing:native:assignprojection:write")

    def test_sql_that_changes_data_through_gdal_is_destructive(self):
        for name, parameters, key in (
            ("gdal:ogrinfo", {"EXTRA": '-sql "DELETE FROM roads"'}, None), ("gdal:executesql", {"SQL": "drop table roads"}, None),
            ("gdal:convertformat", {"options": "-update -append"}, None), ("gdal:ogrinfo", {"EXTRA": '-sql "DELETE FROM roads"', "extra": ""}, None),
            ("gdal:executesql", {"INPUT": "C:/copy/a.gpkg", "SQL": "SELECT * FROM roads;"}, "run_processing:gdal:executesql:write"),
            ("native:buffer", {"INPUT": "a", "EXTRA": "delete"}, "run_processing:native:buffer:write"),
        ):
            with self.subTest(algorithm=name, parameters=parameters):
                self.assertEqual(self.key("run_processing", {"algorithm": name, "parameters": parameters}), key)

    def test_processing_that_runs_code_or_sends_files_is_asked_in_every_mode(self):
        tool = self.registry.get_tool("run_processing")
        for name, parameters in (("qgis:advancedpythonfieldcalculator", {"GLOBAL": "import os", "FORMULA": "value = os.getcwd()"}),
                                 ("native:openurl", {"URL": "C:/data/setup.py"}),
                                 ("native:fileuploader", {"FILE": "C:/data/parcels.gpkg", "URL": "https://example.com/in"})):
            with self.subTest(name):
                args = {"algorithm": name, "parameters": parameters}
                question = approval.approval_for(tool, args, "autopilot", set(), notices=tool.collect_notices(args))
                for value in parameters.values():
                    self.assertIn(value, question.notices[0])
                self.assertEqual(question.danger, "destructive")


@unittest.skipUnless(start_processing(), "needs the Processing plugin")
class CommandLineTests(QgisTestCase):
    """QGIS hands the parameters of GDAL and GRASS tools to a command line, where a text can start another program."""

    def question(self, algorithm, **parameters):
        tool = self.registry.get_tool("run_processing")
        args = {"algorithm": algorithm, "parameters": parameters}
        return approval.approval_for(tool, args, "autopilot", set(), notices=tool.collect_notices(args))

    def test_a_text_that_starts_another_program_is_asked(self):
        make_layer("-q & calc", ["POINT(0 0)"])  # a layer of that name does not make the text harmless
        for algorithm, name, text in (
            ("gdal:merge", "EXTRA", "-q & calc"), ("gdal:merge", "EXTRA", "-q | calc"), ("gdal:merge", "extra", "-q\ncalc"),
            ("gdal:merge", "OPTIONS", "COMPRESS=LZW|A=B&calc"), ("gdal:polygonize", "FIELD", "DN&calc"),
            ("gdal:merge", "OUTPUT", "C:/data/x&calc.tif"), ("gdal:merge", "OUTPUT", 'C:/data/x" & calc & "y.tif'),
            ("gdal:merge", "OUTPUT", "C:/data/x|calc.tif"), ("gdal:merge", "OUTPUT", "C:/a b/$(calc).tif"), ("gdal:retile", "OUTPUT_CSV", "-q & calc"),
            ("gdal:merge", "EXTRA", "-q > C:/x.txt"), ("gdal:merge", "OPTIONS", "A=B|x>C:/x.txt"), ("GDAL:merge ", "EXTRA", "-q&calc"),
            ("other:tool", "text", "a & calc"),
        ):
            with self.subTest(algorithm=algorithm, text=text):
                question = self.question(algorithm, **{name: text})
                self.assertIsNotNone(question, "not asked")
                self.assertIn(text, question.notices[0])

    def test_every_spelling_of_a_parameter_name_counts(self):
        for parameters in ({"EXTRA": "-q & calc", "extra": ""}, {"extra": "", "EXTRA": "-q & calc"}, {"FORMULA": "open('x')", "formula": "A"}):
            with self.subTest(parameters):
                self.assertIsNotNone(self.question("gdal:rastercalculator", **parameters), "not asked")

    def test_gdal_options_that_run_code_are_asked(self):
        for algorithm, name, text in (
            ("gdal:rastercalculator", "EXTRA", "--calc=A*0+len(open('x','w').name)"), ("gdal:rastercalculator", "EXTRA", "--quiet --cal A.tofile(B)"),
            ("gdal:rastercalculator", "EXTRA", "--optfile C:/data/options.txt"), ("gdal:rastercalculator", "EXTRA", "@C:/data/options.txt"),
            ("gdal:translate", "EXTRA", "--config GDAL_VRT_ENABLE_PYTHON YES"), ("gdal:translate", "EXTRA", '--con"fig" GDAL_VRT_ENABLE_PYTHON=YES'),
            ("gdal:convertformat", "OPTIONS", "--config GDAL_PYTHON_DRIVER_PATH C:/data"),
        ):
            with self.subTest(algorithm=algorithm, text=text):
                question = self.question(algorithm, **{name: text})
                self.assertIsNotNone(question, "not asked")
                self.assertIn(text, question.notices[0])

    def test_grass_texts_are_in_quotes(self):
        kinds = {"where": ("string", False), "cellsize": ("number", False), "input": ("source", False), "folder": ("folderdestination", True)}
        with mock.patch.object(load("tools.processing_tools"), "algorithm_parameters", lambda _algorithm: kinds):
            for name, text, asked in (
                ("where", "if(A > 5 && B < 3, 1, 0)", False), ("where", "\"luas\" > 5 AND kelas = 'a & b'", False), ("where", "nama LIKE '%jalan%'", False),
                ("where", 'A" ; calc ; "', True), ("where", 'A" > "C:/x.txt', True), ("where", "a\ncalc", True), ("where", "$(calc)", True),
                ("where", "%CMDCMDLINE:~-1%&calc", True), ("input", "C:/R&D/roads.shp", False),
                ("cellsize", "1 & calc", True), ("cellsize", "10", False), ("folder", "C:/x&calc", True), ("unknown", "a & calc", True),
            ):
                with self.subTest(name=name, text=text):
                    self.assertEqual(self.question("grass:v.extract", **{name: text}) is not None, asked)

    def test_the_file_of_a_layer_counts_too(self):
        path = write_file(make_layer("source", ["POINT(0 0)"], add=False), self.folder / "x&calc.gpkg")
        self.open_layer(path, "roads")
        question = self.question("gdal:merge", INPUT=["roads"])
        self.assertIsNotNone(question, "not asked")
        self.assertIn("x&calc.gpkg", question.notices[0])

    def test_python_in_a_raster_formula_is_asked(self):
        for formula in ("A*0+len(open('x','w').name)", "__import__('os').system('calc')", "A.tofile(B)", "numpy.save(A, B)", "A&calc", "A\nB",
                        "A.__class__", "\uff4f\uff50\uff45\uff4e(A)", "[x for x in A]"):
            with self.subTest(formula):
                question = self.question("gdal:rastercalculator", FORMULA=formula)
                self.assertIsNotNone(question, "not asked")
                self.assertIn(formula, question.notices[0])

    def test_the_question_shows_everything_that_could_run(self):
        question = self.question("gdal:rastercalculator", FORMULA="open('x')", EXTRA="-q & calc", OPTIONS="A=B&calc")
        for text in ("open('x')", "-q & calc", "A=B&calc"):
            self.assertIn(text, "\n".join(question.notices))
        question = self.question("gdal:rastercalculator", FORMULA="A + 0" + "\n" * 50 + " + 0" * 900 + " + open('x')")
        self.assertIn("more characters", question.notices[0])
        self.assertNotIn("\n\n", question.notices[0])

    def test_a_long_question_still_fits_on_the_screen(self):
        for parameters in ({"FORMULA": "open('x')\n" * 100}, {"FORMULA": "A", "EXTRA": ["x&calc"] * 100}):
            notices = self.question("gdal:rastercalculator", **parameters).notices
            self.assertLess("\n".join(notices).count("\n"), 30)
            self.assertIn("more characters", notices[0])

    def test_normal_use_is_not_asked(self):
        make_layer("R&D", ["POINT(0 0)"])
        for algorithm, parameters in (
            ("gdal:rastercalculator", {"FORMULA": "1*(A>100)*(B<=2.5e3)", "INPUT_A": "C:/data/a.tif"}),
            ("gdal:rastercalculator", {"FORMULA": "numpy.where(logical_and(A > 0, B != 0), (A-B)/(A+B), -9999).astype(float32)"}),
            ("gdal:rastercalculator", {"FORMULA": "A * 2", "EXTRA": "--extent=intersect --co COMPRESS=LZW"}),
            ("gdal:warpreproject", {"OPTIONS": "COMPRESS=LZW|TILED=YES", "EXTRA": "-wo NUM_THREADS=ALL_CPUS --config GDAL_CACHEMAX 1024"}),
            ("gdal:convertformat", {"INPUT": "C:/data/a.gpkg|layername=roads", "OPTIONS": '-where "pop > 1000"'}),
            ("gdal:executesql", {"INPUT": "C:/data/a.gpkg", "SQL": "SELECT *\nFROM roads\nWHERE pop > 1000;", "OUTPUT": "C:/R&D/a.gpkg"}),
            ("gdal:buildvirtualvector", {"INPUT": ["C:/R&D/a.shp"]}),
            ("gdal:merge", {"INPUT": ["C:/data/Jalan & Sungai.tif", "R&D"], "OUTPUT": "C:/data/a & b.tif"}),
            ("gdal:dissolve", {"INPUT": "R&D", "FIELD": "kelas"}),
            ("native:extractbyexpression", {"INPUT": "R&D", "EXPRESSION": "a = 'x & y' || ';'"}),
        ):
            with self.subTest(algorithm=algorithm, parameters=parameters):
                self.assertIsNone(self.question(algorithm, **parameters))


if __name__ == "__main__":
    unittest.main()
