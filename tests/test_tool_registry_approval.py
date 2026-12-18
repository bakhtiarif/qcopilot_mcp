# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

import unittest

from ._support import load

reg = load("core.tool_registry")
guard = load("core.output_guard")


def _spec(**kw):
    base = dict(name="call_plugin_tool", description="d", parameters={}, handler=lambda a: {})
    base.update(kw)
    return reg.ToolSpec(**base)


class ApprovalNameTests(unittest.TestCase):
    def test_approval_name_default(self):
        self.assertEqual(_spec().approval_name({"tool": "kugi.export"}), "call_plugin_tool:read")
        self.assertEqual(_spec(danger="write").approval_name({"action": "rename"}), "call_plugin_tool:rename:write")

    def test_approval_name_custom(self):
        spec = _spec(approval_key=lambda a: f"call_plugin_tool:{a.get('tool')}")
        self.assertEqual(spec.approval_name({"tool": "kugi.export"}), "call_plugin_tool:kugi.export")


class PrecheckTests(unittest.TestCase):
    def test_no_precheck_returns_none(self):
        self.assertIsNone(_spec().run_precheck({}))

    def test_error_dict_is_returned(self):
        err = reg.tool_error("nope", code="X")
        self.assertEqual(_spec(precheck=lambda a: err).run_precheck({}), err)

    def test_none_or_non_error_dict_returns_none(self):
        self.assertIsNone(_spec(precheck=lambda a: None).run_precheck({}))
        self.assertIsNone(_spec(precheck=lambda a: {"ok": True}).run_precheck({}))

    def test_raising_precheck_fails_closed_without_message(self):
        def boom(a):
            raise RuntimeError("secret-detail")

        res = _spec(precheck=boom).run_precheck({})
        self.assertEqual(res["code"], "PRECHECK_FAILED")
        self.assertNotIn("secret-detail", str(res))


class HumanizeTests(unittest.TestCase):
    def test_humanize_plugin_tools(self):
        self.assertIn("kugi.export", guard.humanize_tool_call("call_plugin_tool", {"tool": "kugi.export"}))
        text = guard.humanize_tool_call("trigger_plugin_action", {"id": "kugi:Vector/KUGI/KUGI"})
        self.assertIn("Vector/KUGI/KUGI", text)
        self.assertNotIn("kugi:", text)

    def test_humanize_plugin_tools_exact(self):
        self.assertEqual(guard.humanize_tool_call("call_plugin_tool", {"tool": "a.b"}), "Call plugin tool a.b")
        self.assertEqual(guard.humanize_tool_call("trigger_plugin_action", {"id": "k:M/N"}), "Open plugin menu M/N")


class ApprovalNameFailClosedTests(unittest.TestCase):
    def test_raising_key_is_not_session_approvable(self):
        def boom(a):
            raise RuntimeError("x")

        self.assertIsNone(_spec(approval_key=boom).approval_name({}))

    def test_empty_or_non_str_key_is_not_session_approvable(self):
        self.assertIsNone(_spec(approval_key=lambda a: "").approval_name({}))
        self.assertIsNone(_spec(approval_key=lambda a: 42).approval_name({}))


if __name__ == "__main__":
    unittest.main()
