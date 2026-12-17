# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

import types
import unittest

from ._support import FakeSettings, load

access_mod = load("core.plugin_access")
hub_mod = load("core.plugin_hub")

OBJ = {"type": "object", "properties": {}}


class Plain:
    pass


def make_plugin(hook=None):
    cls = type("FakePlugin", (), {})
    if hook is not None:
        cls.qcopilot_mcp_tools = lambda self, api: hook(api)
    return cls()


def reg_tool(name="t1", **kw):
    def hook(api):
        base = dict(name=name, description="d", parameters=OBJ, handler=lambda a: {"ok": True})
        base.update(kw)
        api.register_tool(**base)
    return hook


class Env:
    def __init__(self, plugins, adapters=None, levels=None, version="1.0", eligible=None):
        self.plugins = dict(plugins)
        self.settings = FakeSettings()
        self.store = access_mod.PluginAccessStore(self.settings)
        for pid, lvl in (levels or {}).items():
            self.store.set_level(pid, lvl)
        self.version = version
        self.hub = hub_mod.PluginHub(
            self.store, lambda: self.plugins, adapters or {},
            lambda pid: self.version, eligible or (lambda pid: True))


def adapter(plugin_id="kugi", tested=("1.1.1",), register=None, seen=None):
    def _register(api, package_name):
        if seen is not None:
            seen.append(package_name)
        if register is not None:
            register(api, package_name)
        else:
            api.register_tool(name="search_catalog", description="d", parameters=OBJ,
                              handler=lambda a: {"ok": 1})
    return types.SimpleNamespace(PLUGIN_ID=plugin_id, TESTED_VERSIONS=tested, register=_register)


class HubTests(unittest.TestCase):
    def test_hook_registers_on_sync(self):
        env = Env({"p": make_plugin(reg_tool())}, levels={"p": "tools"})
        out = env.hub.list_tools()
        tool = out["plugins"][0]["tools"][0]
        self.assertEqual(tool["name"], "p.t1")
        self.assertEqual(out["plugins"][0]["source"], "plugin")

    def test_hidden_plugin_counted_not_listed(self):
        env = Env({"p": make_plugin(reg_tool())}, levels={"p": "off"})
        out = env.hub.list_tools()
        self.assertEqual(out["plugins"], [])
        self.assertEqual(out["hidden_plugins"], 1)

    def test_hook_exception_is_isolated(self):
        def boom(api):
            raise RuntimeError("boom")
        env = Env({"a": make_plugin(boom), "b": make_plugin(reg_tool())},
                  levels={"a": "tools", "b": "tools"})
        out = env.hub.list_tools()
        self.assertEqual([p["plugin"] for p in out["plugins"]], ["b"])
        self.assertIn("boom", env.hub.status["a"])
        self.assertEqual(env.hub.tool_count("a"), (0, ""))

    def test_bad_tool_in_hook_is_isolated(self):
        env = Env({"a": make_plugin(reg_tool(name="Bad Name"))}, levels={"a": "tools"})
        env.hub.sync()
        self.assertIn("a", env.hub.status)
        self.assertEqual(env.hub.tool_count("a"), (0, ""))

    def test_adapter_used_when_no_own_tools(self):
        seen = []
        plugin = Plain()
        env = Env({"kugi": plugin}, {"kugi": adapter(seen=seen)}, levels={"kugi": "tools"})
        env.hub.sync()
        self.assertEqual(env.hub.tool_count("kugi"), (1, "built-in"))
        self.assertEqual(seen, [type(plugin).__module__.split(".")[0]])

    def test_own_tools_beat_adapter(self):
        seen = []
        env = Env({"kugi": make_plugin(reg_tool())}, {"kugi": adapter(seen=seen)})
        env.hub.sync()
        self.assertEqual(seen, [])
        self.assertEqual(env.hub.tool_count("kugi"), (1, "plugin"))

    def test_adapter_failure_marks_incompatible(self):
        def fail(api, pkg):
            raise ImportError("x")
        env = Env({"kugi": Plain()}, {"kugi": adapter(register=fail)})
        env.hub.sync()
        self.assertTrue(env.hub.status["kugi"].startswith("built-in adapter incompatible"))
        self.assertEqual(env.hub.tool_count("kugi"), (0, ""))

    def test_adapter_failure_removes_partial_tools(self):
        def partial(api, pkg):
            api.register_tool(name="one", description="d", parameters=OBJ, handler=lambda a: {})
            raise ImportError("x")
        env = Env({"kugi": Plain()}, {"kugi": adapter(register=partial)})
        env.hub.sync()
        self.assertEqual(env.hub.tool_count("kugi"), (0, ""))

    def test_adapter_warning_version(self):
        env = Env({"kugi": Plain()}, {"kugi": adapter(tested=("1.1.1",))},
                  levels={"kugi": "tools"}, version="1.2.0")
        out = env.hub.call("kugi.search_catalog", {})
        self.assertIn("_adapter_warning", out)
        self.assertIn("1.1.1", out["_adapter_warning"])
        self.assertIn("1.2.0", out["_adapter_warning"])
        env.version = "1.1.1"
        self.assertNotIn("_adapter_warning", env.hub.call("kugi.search_catalog", {}))

    def test_sync_removes_unloaded_plugin(self):
        env = Env({"p": make_plugin(reg_tool())}, levels={"p": "tools"})
        self.assertNotIn("code", env.hub.call("p.t1", {}))
        env.plugins.pop("p")
        self.assertEqual(env.hub.call("p.t1", {})["code"], "UNKNOWN_TOOL")

    def test_reload_replaces_not_duplicates(self):
        env = Env({"p": make_plugin(reg_tool())}, levels={"p": "tools"})
        env.hub.sync()
        env.plugins["p"] = make_plugin(reg_tool())
        env.hub.sync(force=True)
        self.assertEqual(len(env.hub.registry.tools_for("p")), 1)

    def test_reload_detected_without_force(self):
        calls = []

        def hook(api):
            calls.append(1)
            api.register_tool(name="t1", description="d", parameters=OBJ, handler=lambda a: {})
        env = Env({"p": make_plugin(hook)}, levels={"p": "tools"})
        env.hub.sync()
        env.plugins["p"] = make_plugin(hook)
        env.hub.sync()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(env.hub.registry.tools_for("p")), 1)

    def test_pushed_tools_survive_sync(self):
        env = Env({"p": make_plugin(), "q": make_plugin(reg_tool())}, levels={"p": "tools"})
        env.hub.sync()
        env.hub.api.register_tool(plugin="p", name="pushed", description="d",
                                  parameters=OBJ, handler=lambda a: {})
        env.plugins["q"] = make_plugin(reg_tool())  # changes the signature
        env.hub.sync()
        self.assertEqual(env.hub.call("p.pushed", {}), {})
        env.plugins.pop("p")
        self.assertEqual(env.hub.call("p.pushed", {})["code"], "UNKNOWN_TOOL")

    def test_off_plugin_indistinguishable(self):
        env = Env({"p": make_plugin(reg_tool())}, levels={"p": "off"})
        self.assertEqual(env.hub.call("p.t1", {}), env.hub.call("nope.x", {}))
        self.assertEqual(env.hub.call("p.t1", {})["code"], "UNKNOWN_TOOL")

    def test_ineligible_plugin_not_loaded(self):
        env = Env({"p": make_plugin(reg_tool())}, levels={"p": "tools"},
                  eligible=lambda pid: False)
        self.assertEqual(env.hub.call("p.t1", {})["code"], "UNKNOWN_TOOL")
        self.assertEqual(env.hub.list_tools()["hidden_plugins"], 0)

    def test_danger_for_hidden_is_read(self):
        env = Env({"p": make_plugin(reg_tool(danger="write"))}, levels={"p": "off"})
        self.assertEqual(env.hub.danger_for("p.t1", {}), "read")
        env.store.set_level("p", "tools")
        self.assertEqual(env.hub.danger_for("p.t1", {}), "write")

    def test_call_validates_before_handler(self):
        calls = []
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
        env = Env({"p": make_plugin(reg_tool(parameters=schema, handler=lambda a: calls.append(a)))},
                  levels={"p": "tools"})
        out = env.hub.call("p.t1", {})
        self.assertEqual(out["code"], "BAD_ARGUMENT")
        self.assertTrue(out["facts"]["errors"])
        self.assertEqual(calls, [])

    def test_deep_nesting_is_bad_argument(self):
        schema = {"type": "object", "properties": {"x": {"type": "object"}}}
        env = Env({"p": make_plugin(reg_tool(parameters=schema))}, levels={"p": "tools"})
        deep = {"a": {}}
        original = hub_mod.validate_arguments

        def recurse(*a, **k):
            raise RecursionError("deep")
        hub_mod.validate_arguments = recurse
        try:
            self.assertEqual(env.hub.call("p.t1", {"x": deep})["code"], "BAD_ARGUMENT")
        finally:
            hub_mod.validate_arguments = original

    def test_handler_exception_wrapped(self):
        def bad(a):
            raise ValueError("bad")
        env = Env({"p": make_plugin(reg_tool(handler=bad))}, levels={"p": "tools"})
        out = env.hub.call("p.t1", {})
        self.assertEqual(out["code"], "PLUGIN_TOOL_ERROR")
        self.assertIn("ValueError: bad", out["_error"])

    def test_non_dict_result_wrapped(self):
        env = Env({"p": make_plugin(reg_tool(handler=lambda a: 5))}, levels={"p": "tools"})
        self.assertEqual(env.hub.call("p.t1", {}), {"result": 5})

    def test_reload_detected_when_old_instance_freed(self):
        calls = []

        def hook(api):
            calls.append(1)
        env = Env({"p": make_plugin(hook)}, levels={"p": "tools"})
        env.hub.sync()
        del env.plugins["p"]
        env.plugins["p"] = make_plugin(hook)
        env.hub.sync()
        self.assertEqual(len(calls), 2)

    def test_plugin_getattr_error_does_not_break_sync(self):
        class Bad:
            def __getattr__(self, name):
                raise RuntimeError("wrapper deleted")
        env = Env({"bad": Bad(), "good": make_plugin(reg_tool())},
                  levels={"bad": "tools", "good": "tools"})
        out = env.hub.list_tools()
        self.assertEqual([p["plugin"] for p in out["plugins"]], ["good"])
        self.assertIn("wrapper deleted", env.hub.status["bad"])
        self.assertEqual(env.hub.tool_count("bad"), (0, ""))

    def test_failed_hook_never_falls_back_to_adapter(self):
        def boom(api):
            raise RuntimeError("boom")
        seen = []
        env = Env({"kugi": make_plugin(boom)}, {"kugi": adapter(seen=seen)})
        env.hub.sync()
        self.assertEqual(seen, [])
        self.assertEqual(env.hub.tool_count("kugi"), (0, ""))

    def test_sync_noop_when_unchanged(self):
        calls = []

        def hook(api):
            calls.append(1)
        env = Env({"p": make_plugin(hook)}, levels={"p": "tools"})
        env.hub.list_tools()
        env.hub.list_tools()
        self.assertEqual(len(calls), 1)


class FinalFixHubTests(unittest.TestCase):
    SCHEMA = {"type": "object", "properties": {"overwrite": {"type": "boolean"}},
              "required": ["overwrite"]}

    def _env(self, level="tools", handler=None):
        calls = []

        def _handler(a):
            calls.append(a)
            return {"ok": True}

        hook = reg_tool("export", parameters=self.SCHEMA, handler=handler or _handler,
                        danger="write",
                        dynamic_danger=lambda a: "destructive" if a.get("overwrite") is True else "write")
        return Env({"p": make_plugin(hook)}, levels={"p": level}), calls

    def test_approval_key_depends_on_danger(self):
        env, _ = self._env()
        write_key = env.hub.approval_key("p.export", {"overwrite": False})
        destructive_key = env.hub.approval_key("p.export", {"overwrite": True})
        self.assertEqual(write_key, "call_plugin_tool:p.export:write")
        self.assertEqual(destructive_key, "call_plugin_tool:p.export:destructive")
        self.assertNotEqual(write_key, destructive_key)

    def test_hidden_tool_key_reveals_nothing(self):
        env, _ = self._env(level="off")
        self.assertEqual(env.hub.approval_key("p.export", {"overwrite": True}),
                         env.hub.approval_key("p.export", {"overwrite": False}))
        self.assertEqual(env.hub.approval_key("p.export", {"overwrite": True}),
                         hub_mod.plugin_call_approval_key("p.export", "read"))

    def test_check_hidden_identical_to_missing(self):
        env, calls = self._env(level="off")
        hidden = env.hub.check("p.export", {"overwrite": True})
        missing = env.hub.check("nope.tool", {})
        self.assertEqual(hidden, missing)
        self.assertEqual(hidden["code"], "UNKNOWN_TOOL")
        self.assertEqual(env.hub.danger_for("p.export", {"overwrite": True}), "read")
        self.assertEqual(calls, [])

    def test_check_bad_arguments_before_any_call(self):
        env, calls = self._env()
        self.assertEqual(env.hub.check("p.export", {})["code"], "BAD_ARGUMENT")
        self.assertEqual(env.hub.check("p.export", {"overwrite": "yes"})["code"], "BAD_ARGUMENT")
        self.assertIsNone(env.hub.check("p.export", {"overwrite": False}))
        self.assertEqual(calls, [])

    def test_non_dict_arguments_are_bad_argument(self):
        env, calls = self._env()
        for bad in ([], "", 0, "x", [1]):
            self.assertEqual(env.hub.check("p.export", bad)["code"], "BAD_ARGUMENT", bad)
            self.assertEqual(env.hub.call("p.export", bad)["code"], "BAD_ARGUMENT", bad)
        self.assertEqual(calls, [])

    def test_none_arguments_mean_empty_object(self):
        env = Env({"p": make_plugin(reg_tool("t1"))}, levels={"p": "tools"})
        self.assertIsNone(env.hub.check("p.t1", None))
        self.assertEqual(env.hub.call("p.t1", None), {"ok": True})

    def test_call_still_checks(self):
        env, calls = self._env()
        self.assertEqual(env.hub.call("p.export", {})["code"], "BAD_ARGUMENT")
        self.assertEqual(env.hub.call("p.export", {"overwrite": True}), {"ok": True})
        self.assertEqual(calls, [{"overwrite": True}])

    def test_reset_clears_discovery_state(self):
        env, _ = self._env()
        env.hub.list_tools()
        self.assertTrue(env.hub.registry.plugins())
        env.hub.reset()
        self.assertEqual(env.hub.registry.plugins(), set())
        self.assertEqual(env.hub._seen, {})
        self.assertIsNone(env.hub._signature)
        self.assertEqual(env.hub.list_tools()["plugins"][0]["plugin"], "p")  # rediscovers


if __name__ == "__main__":
    unittest.main()
