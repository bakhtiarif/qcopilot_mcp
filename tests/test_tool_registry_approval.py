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
        self.assertEqual(_spec().approval_name({"tool": "kugi.export"}), "call_plugin_tool")

    def test_approval_name_custom(self):
        spec = _spec(approval_key=lambda a: f"call_plugin_tool:{a.get('tool')}")
        self.assertEqual(spec.approval_name({"tool": "kugi.export"}), "call_plugin_tool:kugi.export")

    def test_approval_name_raising_falls_back(self):
        def boom(a):
            raise RuntimeError("x")

        self.assertEqual(_spec(approval_key=boom).approval_name({}), "call_plugin_tool")

    def test_approval_name_empty_falls_back(self):
        self.assertEqual(_spec(approval_key=lambda a: "").approval_name({}), "call_plugin_tool")


class HumanizeTests(unittest.TestCase):
    def test_humanize_plugin_tools(self):
        self.assertIn("kugi.export", guard.humanize_tool_call("call_plugin_tool", {"tool": "kugi.export"}, lang="en"))
        text = guard.humanize_tool_call("trigger_plugin_action", {"id": "kugi:Vector/KUGI/KUGI"}, lang="en")
        self.assertIn("Vector/KUGI/KUGI", text)
        self.assertNotIn("kugi:", text)

    def test_humanize_plugin_tools_id(self):
        self.assertEqual(guard.humanize_tool_call("call_plugin_tool", {"tool": "a.b"}, lang="id"), "Panggil tool plugin a.b")
        self.assertEqual(guard.humanize_tool_call("trigger_plugin_action", {"id": "k:M/N"}, lang="id"), "Buka menu plugin M/N")


if __name__ == "__main__":
    unittest.main()
