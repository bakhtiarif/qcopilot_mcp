# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

import unittest

from ._support import load

api = load("core.plugin_api")

OBJ = {"type": "object", "properties": {}}


def _reg(reg, **kw):
    base = dict(plugin="p", name="tool_a", description="d", parameters=OBJ, handler=lambda a: {})
    base.update(kw)
    return reg.register(**base)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.reg = api.PluginToolRegistry()

    def test_register_full_name(self):
        full = _reg(self.reg, plugin="kugi", name="validate_layer")
        self.assertEqual(full, "kugi.validate_layer")
        self.assertEqual(self.reg.get("kugi.validate_layer").source, "plugin")

    def test_bad_names(self):
        for bad in ("Validate", "v", "1abc", "a-b", "a" * 49):
            with self.assertRaises(ValueError, msg=bad):
                _reg(self.reg, name=bad)
        _reg(self.reg, name="ab")
        _reg(self.reg, name="a" * 48)

    def test_description_bounds(self):
        for bad in ("", "x" * 1025):
            with self.assertRaises(ValueError):
                _reg(self.reg, description=bad)
        _reg(self.reg, description="bad\x00desc")
        self.assertEqual(self.reg.get("p.tool_a").description, "baddesc")

    def test_parameters_must_be_object_schema(self):
        with self.assertRaises(ValueError):
            _reg(self.reg, parameters={"type": "array"})
        _reg(self.reg, parameters={"properties": {}})
        self.assertEqual(self.reg.get("p.tool_a").parameters["type"], "object")

    def test_schema_sanitized(self):
        _reg(self.reg, parameters={"type": "object", "properties": {
            "a": {"type": "string", "format": "uri", "$ref": "#/x", "enum": ["x"]},
        }})
        props = self.reg.get("p.tool_a").parameters["properties"]
        self.assertNotIn("format", props["a"])
        self.assertEqual(props["a"]["enum"], ["x"])
        self.assertNotIn("$ref", props["a"])

    def test_bad_danger_and_handler(self):
        with self.assertRaises(ValueError):
            _reg(self.reg, danger="admin")
        with self.assertRaises(ValueError):
            _reg(self.reg, handler=None)

    def test_reregister_replaces(self):
        _reg(self.reg, description="first")
        _reg(self.reg, description="second")
        self.assertEqual(len(self.reg.tools_for("p")), 1)
        self.assertEqual(self.reg.get("p.tool_a").description, "second")

    def test_unregister_by_origin(self):
        _reg(self.reg, plugin="p", name="h1", origin="hook")
        _reg(self.reg, plugin="p", name="p1", origin="push")
        self.assertEqual(self.reg.unregister_plugin("p", {"hook"}), 1)
        self.assertEqual([t.name for t in self.reg.tools_for("p")], ["p1"])
        self.assertEqual(self.reg.unregister_plugin("p"), 1)
        self.assertEqual(self.reg.plugins(), set())

    def test_tools_for_sorted_and_plugins(self):
        _reg(self.reg, plugin="p", name="zz")
        _reg(self.reg, plugin="p", name="aa")
        _reg(self.reg, plugin="q", name="mm")
        self.assertEqual([t.name for t in self.reg.tools_for("p")], ["aa", "zz"])
        self.assertEqual(self.reg.plugins(), {"p", "q"})
        self.assertIsNone(self.reg.get("p.nope"))

    def test_clear(self):
        _reg(self.reg)
        self.reg.clear()
        self.assertEqual(self.reg.plugins(), set())
        self.assertIsNone(self.reg.get("p.tool_a"))

    def test_effective_danger(self):
        _reg(self.reg, danger="write",
             dynamic_danger=lambda a: "destructive" if a.get("overwrite") else "write")
        spec = self.reg.get("p.tool_a")
        self.assertEqual(spec.effective_danger({"overwrite": True}), "destructive")
        self.assertEqual(spec.effective_danger({}), "write")

        def boom(a):
            raise RuntimeError("x")

        _reg(self.reg, name="tool_b", danger="write", dynamic_danger=boom)
        self.assertEqual(self.reg.get("p.tool_b").effective_danger({}), "write")
        _reg(self.reg, name="tool_c", danger="write", dynamic_danger=lambda a: "admin")
        self.assertEqual(self.reg.get("p.tool_c").effective_danger({}), "write")


class ValidatorTests(unittest.TestCase):
    SCHEMA = {
        "type": "object",
        "properties": {
            "layer": {"type": "string"},
            "n": {"type": "integer", "minimum": 1, "maximum": 5},
            "fmt": {"type": "array", "items": {"type": "string", "enum": ["shp", "gpkg"]}},
        },
        "required": ["layer"],
    }

    def test_validate_ok(self):
        self.assertEqual(
            api.validate_arguments(self.SCHEMA, {"layer": "a", "n": 3, "fmt": ["shp"]}), [])

    def test_validate_reports_path(self):
        errs = api.validate_arguments(self.SCHEMA, {"n": 9, "fmt": ["kml"]})
        self.assertIn("arguments.layer: required", errs)
        self.assertIn("arguments.n: must be <= 5", errs)
        self.assertIn("arguments.fmt[0]: must be one of shp, gpkg", errs)

    def test_validate_minimum(self):
        errs = api.validate_arguments(self.SCHEMA, {"layer": "a", "n": 0})
        self.assertEqual(errs, ["arguments.n: must be >= 1"])

    def test_validate_bool_is_not_integer(self):
        errs = api.validate_arguments(self.SCHEMA, {"layer": "a", "n": True})
        self.assertTrue(any(e.startswith("arguments.n:") for e in errs))
        num = {"type": "object", "properties": {"x": {"type": "number"}}}
        self.assertEqual(api.validate_arguments(num, {"x": 1}), [])
        self.assertEqual(api.validate_arguments(num, {"x": 1.5}), [])
        self.assertNotEqual(api.validate_arguments(num, {"x": True}), [])

    def test_validate_wrong_type(self):
        errs = api.validate_arguments(self.SCHEMA, {"layer": 5})
        self.assertEqual(errs, ["arguments.layer: must be string"])

    def test_validate_non_object_args(self):
        self.assertEqual(api.validate_arguments(self.SCHEMA, "x"),
                         ["arguments: must be an object"])

    def test_validate_nested_object(self):
        schema = {"type": "object", "properties": {
            "opts": {"type": "object", "properties": {"k": {"type": "boolean"}}, "required": ["k"]}}}
        self.assertEqual(api.validate_arguments(schema, {"opts": {}}), ["arguments.opts.k: required"])
        self.assertEqual(api.validate_arguments(schema, {"opts": {"k": "no"}}),
                         ["arguments.opts.k: must be boolean"])

    def test_unknown_properties_allowed(self):
        self.assertEqual(api.validate_arguments(self.SCHEMA, {"layer": "a", "extra": 1}), [])


class PublicApiTests(unittest.TestCase):
    def test_api_push_requires_loaded(self):
        reg = api.PluginToolRegistry()
        pub = api.QCopilotMcpApi(reg, is_loaded=lambda p: p == "kugi")
        kw = dict(name="t1", description="d", parameters=OBJ, handler=lambda a: {})
        with self.assertRaises(ValueError):
            pub.register_tool(plugin="ghost", **kw)
        self.assertEqual(pub.register_tool(plugin="kugi", **kw), "kugi.t1")
        self.assertEqual(reg.get("kugi.t1").origin, "push")
        self.assertEqual(pub.API_VERSION, "1.0")
        pub.unregister_plugin("kugi")
        self.assertIsNone(reg.get("kugi.t1"))

    def test_bound_api_sets_plugin_and_origin(self):
        reg = api.PluginToolRegistry()
        bound = api.BoundPluginApi(reg, "kugi", "adapter")
        bound.register_tool(name="x1", description="d", parameters=OBJ, handler=lambda a: {})
        self.assertEqual(reg.get("kugi.x1").source, "built-in")
        self.assertEqual(bound.API_VERSION, "1.0")


class FinalFixApiTests(unittest.TestCase):
    def test_public_unregister_removes_only_pushed_tools(self):
        reg = api.PluginToolRegistry()
        pub = api.QCopilotMcpApi(reg, is_loaded=lambda p: True)
        _reg(reg, plugin="kugi", name="from_hook", origin="hook")
        _reg(reg, plugin="kugi", name="from_adapter", origin="adapter")
        pub.register_tool(plugin="kugi", name="pushed", description="d", parameters=OBJ,
                          handler=lambda a: {})
        pub.unregister_plugin("kugi")
        self.assertIsNone(reg.get("kugi.pushed"))
        self.assertIsNotNone(reg.get("kugi.from_hook"))
        self.assertIsNotNone(reg.get("kugi.from_adapter"))

    def test_enum_keeps_bool_and_int_apart(self):
        ints = {"type": "object", "properties": {"n": {"enum": [0, 1]}}}
        self.assertEqual(api.validate_arguments(ints, {"n": 1}), [])
        self.assertTrue(api.validate_arguments(ints, {"n": True}))
        self.assertTrue(api.validate_arguments(ints, {"n": False}))
        bools = {"type": "object", "properties": {"b": {"enum": [True]}}}
        self.assertEqual(api.validate_arguments(bools, {"b": True}), [])
        self.assertTrue(api.validate_arguments(bools, {"b": 1}))
        mixed = {"type": "object", "properties": {"x": {"enum": [1.0, "a"]}}}
        self.assertEqual(api.validate_arguments(mixed, {"x": 1}), [])


if __name__ == "__main__":
    unittest.main()
