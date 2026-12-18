# SPDX-License-Identifier: GPL-2.0-or-later
"""Arguments are checked against the tool's schema before the danger level is computed and before the tool runs."""
from __future__ import annotations

import ast
import inspect
import unittest
from pathlib import Path

from ._support import REPO, FakeSettings, load

arguments = load("core.arguments")
reg = load("core.tool_registry")

SCHEMA = {"type": "object", "properties": {
    "layer": {"type": "string"},
    "action": {"type": "string", "enum": ["copy", "delete", "sql_query"]},
    "paper": {"type": "string", "enum": ["A4", "A3"]},
    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
    "size": {"type": "number", "minimum": 0},
    "overwrite": {"type": "boolean"},
    "names": {"type": "array", "items": {"type": "string"}},
    "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
    "options": {"type": "object"},
    "fields": {"type": "array", "items": {"type": "object", "required": ["name"], "properties": {
        "name": {"type": "string"}, "length": {"type": "integer"}}}},
    "visible": {"anyOf": [{"type": "boolean"}, {"type": "object", "properties": {"minimum_scale": {"type": "number"}}}]},
    "content": {"type": "string", "accepts_json": True},
}, "required": ["layer"]}


def check(args, schema=SCHEMA, **kw):
    return arguments.check_arguments(schema, args, **kw)


class CheckArgumentsTests(unittest.TestCase):
    def test_harmless_spelling_is_corrected(self):
        for name, given, expected in (
            ("action", "delete ", "delete"), ("action", "DELETE", "delete"), ("action", "sql query", "sql_query"),
            ("paper", "a4", "A4"),
            ("overwrite", "false", False), ("overwrite", "True", True), ("overwrite", 0, False), ("overwrite", "yes", True),
            ("limit", "12", 12), ("limit", 12.0, 12), ("limit", " 12.0 ", 12),
            ("size", "0.5", 0.5), ("size", 2, 2),
            ("layer", 32748, "32748"), ("layer", 32748.0, "32748"), ("layer", 1.5, "1.5"), ("layer", "", ""),
            ("names", "Roads", ["Roads"]), ("names", "Roads, main", ["Roads, main"]), ("names", '["a", "b"]', ["a", "b"]),
            ("names", ("a", 7), ["a", "7"]),
            ("bbox", "106.7,-6.3,106.9,-6.1", [106.7, -6.3, 106.9, -6.1]), ("bbox", ["106.7", -6.3, "106.9", -6], [106.7, -6.3, 106.9, -6]),
            ("options", '{"INPUT": "Roads"}', {"INPUT": "Roads"}), ("options", {"a": None}, {"a": None}),
            ("fields", {"name": "area", "length": "10"}, [{"name": "area", "length": 10}]),
            ("visible", "false", False), ("visible", '{"minimum_scale": "5"}', {"minimum_scale": 5}),
            ("content", {"a": ["ä"]}, '{\n  "a": [\n    "ä"\n  ]\n}'),
        ):
            with self.subTest(name=name, given=given):
                clean, problems = check({"layer": "x", name: given})
                self.assertEqual(problems, [])
                self.assertEqual(clean[name], expected)
                self.assertIs(type(clean[name]), type(expected))
                self.assertEqual(check(clean), (clean, []), "checking twice must not change anything")

    def test_wrong_values_are_refused(self):
        for name, given, message in (
            ("action", "drop", "`action` must be one of copy, delete, sql_query"),
            ("action", ["copy"], "`action` must be one of"),
            ("overwrite", "maybe", "`overwrite` must be true or false"), ("overwrite", 2, "`overwrite` must be true or false"),
            ("limit", 0, "`limit` must be between 1 and 50"), ("limit", 51, "`limit` must be between 1 and 50"),
            ("limit", 1.5, "`limit` must be a whole number"), ("limit", True, "`limit` must be a whole number"),
            ("limit", "many", "`limit` must be a whole number"),
            ("size", -1, "`size` must be at least 0"), ("size", "0,5", "`size` must be a number"),
            ("size", float("nan"), "`size` must be a number"), ("size", "1e999", "`size` must be a number"), ("size", 10 ** 400, "`size` must be a number"),
            ("layer", True, "`layer` must be text"), ("layer", ["Roads"], "`layer` must be text"),
            ("bbox", [1, 2, 3], "`bbox` must have 4 items, not 3"), ("bbox", [1, 2, 3, "x"], "`bbox[3]` must be a number"),
            ("bbox", [1, 2, 3, None], "`bbox[3]` must be a number"),
            ("names", "[broken", "`names` must be a list"),
            ("options", "INPUT=Roads", "`options` must be an object"), ("options", [1], "`options` must be an object"),
            ("fields", [{"name": "a", "type": "text"}], "unknown argument `fields[0].type`"), ("fields", [{"length": 3}], "`fields[0].name` is required"),
            ("visible", 7, "`visible` must be true or false, or an object"),
            ("visible", {"min_scale": 5}, "unknown argument `visible.min_scale` (did you mean `visible.minimum_scale`?)"),
        ):
            with self.subTest(name=name, given=str(given)[:40]):
                _clean, problems = check({"layer": "x", name: given})
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(message, problems[0])
                self.assertLess(len(problems[0]), 200)

    def test_unknown_names_are_refused_with_a_hint(self):
        for name, hint in (("layer_name", "`layer`"), ("overwite", "`overwrite`"), ("max_limit", "`limit`"), ("zzz", "")):
            with self.subTest(name=name):
                given = {"layer": "x"} if hint != "`layer`" else {}
                _clean, problems = check({**given, name: 1})
                self.assertIn(f"unknown argument `{name}`", problems[0])
                self.assertEqual(f"did you mean {hint}?" in problems[0], bool(hint), problems[0])

    def test_empty_means_not_given(self):
        clean, problems = check({"layer": "x", "action": "", "limit": None, "size": " ", "overwrite": "", "names": "", "options": "", "content": ""})
        self.assertEqual((clean, problems), ({"layer": "x", "content": ""}, []))
        self.assertIn("`layer` is required", check({"layer": None})[1][0])
        self.assertIn("one of copy, delete", check({}, {"properties": {"a": {"type": "string", "enum": ["copy", "delete"]}}, "required": ["a"]})[1][0])

    def test_the_given_arguments_are_not_changed(self):
        given = {"layer": 5, "fields": [{"name": "a", "length": "3"}]}
        check(given)
        self.assertEqual(given, {"layer": 5, "fields": [{"name": "a", "length": "3"}]})

    def test_arguments_must_be_an_object(self):
        self.assertEqual(check(None, {"properties": {"a": {"type": "string"}}}), ({}, []))
        self.assertIn("JSON object", check(["x"])[1][0])

    def test_internal_arguments_only_come_from_the_plugin(self):
        self.assertEqual(check({"layer": "x", "_out_dir": "C:/"}), ({"layer": "x"}, []))
        self.assertEqual(check({"layer": "x", "_out_dir": "C:/"}, internal=True), ({"layer": "x", "_out_dir": "C:/"}, []))

    def test_details_of_the_call_added_by_a_client_are_ignored(self):
        for name in ("step_label", "toolCallId", "sessionId", "toolSummary"):
            self.assertEqual(check({"layer": "x", name: "y"}), ({"layer": "x"}, []))
        declared = {"properties": {"step_label": {"type": "string"}}}
        self.assertEqual(check({"step_label": "y"}, declared), ({"step_label": "y"}, []))

    def test_tools_without_arguments_ignore_them_and_tools_without_schema_get_them(self):
        self.assertEqual(check({"random_string": "x", "a": 1}, {"type": "object", "properties": {}}), ({}, []))
        self.assertEqual(check({"a": " 1 "}, {}), ({"a": " 1 "}, []))


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.ran = []
        self.registry = reg.ToolRegistry()
        self.spec = reg.ToolSpec(name="files", description="d", parameters=SCHEMA, handler=lambda a: self.ran.append(a) or {"status": "ok"},
                                 dynamic_danger=lambda a: "destructive" if a.get("action") == "delete" else "write")
        self.registry.register(self.spec)

    def test_the_tool_gets_clean_arguments(self):
        self.assertEqual(self.registry.execute("files", {"layer": 5, "action": "delete ", "overwrite": "false", "_x": 1}), {"status": "ok"})
        self.assertEqual(self.ran, [{"layer": "5", "action": "delete", "overwrite": False, "_x": 1}])

    def test_the_tool_does_not_run_with_wrong_arguments(self):
        result = self.registry.execute("files", {"layer": "x", "overwite": True, "limit": 99})
        self.assertEqual((result["code"], self.ran), ("BAD_ARGUMENT", []))
        for text in ("`files`", "`overwite`", "`overwrite`", "`limit`", "Nothing was run"):
            self.assertIn(text, result["_error"])
        self.assertIn("layer", result["suggestion"])

    def test_the_danger_level_is_computed_from_checked_arguments(self):
        args, error = self.spec.check({"layer": "x", "action": " Delete "})
        self.assertIsNone(error)
        self.assertEqual(self.spec.effective_danger(args), "destructive")

    def test_an_unclear_danger_level_counts_as_destructive(self):
        def boom(_args):
            raise ValueError("x")

        for dynamic in (boom, lambda a: "", lambda a: None, lambda a: "safe"):
            spec = reg.ToolSpec(name="t", description="d", parameters={}, handler=dict, danger="read", dynamic_danger=dynamic)
            self.assertEqual(spec.effective_danger({}), "destructive")


def _names_read(tree):
    """Names that the code reads from `args` (`a` in a lambda): args.get("x"), args["x"], "x" in args, helper(args, "x")."""
    in_lambda = {id(n) for part in ast.walk(tree) if isinstance(part, ast.Lambda) and [p.arg for p in part.args.args] == ["a"]
                 for n in ast.walk(part)}

    def is_args(node):
        return isinstance(node, ast.Name) and (node.id == "args" or (node.id == "a" and id(node) in in_lambda))

    def text(node):
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    for node in ast.walk(tree):
        name = None
        if isinstance(node, ast.Call) and node.args:
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "pop") and is_args(node.func.value):
                name = text(node.args[0])
            elif isinstance(node.func, ast.Name) and len(node.args) > 1 and is_args(node.args[0]):
                name = text(node.args[1])
        elif isinstance(node, ast.Subscript) and is_args(node.value):
            name = text(node.slice)
        elif isinstance(node, ast.Compare) and any(is_args(c) for c in node.comparators):
            name = text(node.left)
        if name:
            yield name, node.lineno


class AllToolsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = load("tools").build_default_registry(FakeSettings())
        cls.specs = [cls.registry.get_tool(n) for n in cls.registry.tool_names]
        cls.ran = []
        for spec in cls.specs:
            spec.file = Path(inspect.unwrap(spec.handler).__code__.co_filename)
            spec.handler = lambda _args, name=spec.name: cls.ran.append(name) or {"status": "ok"}

    def setUp(self):
        self.ran.clear()

    def refused(self, spec, args, text):
        result = self.registry.execute(spec.name, args)
        self.assertEqual(result.get("code"), "BAD_ARGUMENT", result)
        self.assertIn(text, result["_error"])
        self.assertEqual(self.ran, [], "the tool ran with a wrong argument")

    def test_every_tool_refuses_an_unknown_argument(self):
        for spec in self.specs:
            if spec.parameters["properties"]:
                with self.subTest(tool=spec.name):
                    self.refused(spec, {"no_such_argument": 1}, "unknown argument `no_such_argument`")

    def test_every_tool_refuses_an_unknown_choice(self):
        for spec in self.specs:
            for name, schema in spec.parameters["properties"].items():
                if "enum" in schema:
                    with self.subTest(tool=spec.name, argument=name):
                        self.refused(spec, {name: "no such choice"}, f"`{name}` must be one of")

    def test_every_argument_that_a_tool_reads_is_declared(self):
        declared = {}
        for spec in self.specs:
            declared.setdefault(spec.file.name, set()).update(spec.parameters["properties"])
        found = []
        for path in sorted((REPO / "tools").glob("*.py")):
            for name, line in _names_read(ast.parse(path.read_text(encoding="utf-8"))):
                if path.name in declared and not name.startswith("_") and name not in declared[path.name]:
                    found.append(f"{path.name}:{line} {name}")
        self.assertEqual(found, [], "no model can pass these: the schema does not name them")


if __name__ == "__main__":
    unittest.main()
