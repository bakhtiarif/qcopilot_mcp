# SPDX-License-Identifier: GPL-2.0-or-later
"""What the MCP bridge asks the user before a tool runs, and what it remembers."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from ._support import FakeSettings, load, start_qgis

approval = load("core.approval")
bridge_mod = load("core.mcp_bridge")
reg = load("core.tool_registry")

OUTSIDE = os.path.join(tempfile.gettempdir(), "elsewhere", "a.gpkg")
TEXT = {"type": "string"}


class BridgeTestCase(unittest.TestCase):
    """A bridge with two tools: `files` (action rename or delete) and `add_data` (uri)."""

    def setUp(self):
        self.settings = FakeSettings()
        self.settings.permission_mode = "careful"
        self.ran: list[dict] = []
        self.notices: list = []
        registry = reg.ToolRegistry()
        files = {"action": {"type": "string", "enum": ["rename", "delete"]}, "path": TEXT}
        registry.register(reg.ToolSpec(
            name="files", description="d", danger="write", handler=self.run_tool,
            parameters={"type": "object", "properties": files, "required": ["action"]},
            dynamic_danger=lambda a: "destructive" if a["action"] == "delete" else "write",
            notices=lambda a: self.notices))
        registry.register(reg.ToolSpec(name="add_data", description="d", danger="write", handler=self.run_tool,
                                       parameters={"type": "object", "properties": {"uri": TEXT}}))
        self.bridge = bridge_mod.McpBridge(self.settings, registry)
        self.asked: list = []
        self.answer = "allow_once"
        self.bridge._ask_approval = self.ask

    def run_tool(self, args):
        self.ran.append(args)
        return {"status": "done"}

    def ask(self, _name, _args, question):
        self.asked.append(question)
        return self.answer

    def call(self, name, session="s", **args):
        return json.loads(self.bridge.call_tool(session, name, args)["content"][0]["text"])



class SwitchedOffTests(BridgeTestCase):
    def test_calls_after_off_are_refused(self):
        self.bridge.set_accepting(False)
        self.assertEqual(self.call("files", action="rename")["code"], "SERVER_OFF")
        self.assertEqual((self.asked, self.ran), ([], []))

    def test_a_call_still_waiting_when_off_is_clicked_does_not_run(self):
        def ask_then_switch_off(_name, _args, question):
            self.asked.append(question)
            self.bridge.set_accepting(False)
            return "allow_once"
        self.bridge._ask_approval = ask_then_switch_off
        self.assertEqual(self.call("files", action="rename")["code"], "SERVER_OFF")
        self.assertEqual(self.ran, [])

    def test_on_again_works_and_session_approvals_are_forgotten(self):
        self.answer = "allow_session"
        self.call("files", action="rename")
        self.bridge.set_accepting(False)
        self.bridge.set_accepting(True)
        self.assertEqual(self.call("files", action="rename"), {"status": "done"})
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(len(self.ran), 2)


class FlowTests(BridgeTestCase):
    def test_wrong_arguments_are_refused_before_anybody_is_asked(self):
        for args in ({"action": "rename", "file": "a"}, {"action": "copy"}, {"path": "a"}):
            with self.subTest(args):
                self.assertEqual(self.call("files", **args)["code"], "BAD_ARGUMENT")
        self.assertEqual((self.asked, self.ran), ([], []))

    def test_internal_arguments_of_a_client_are_dropped(self):
        self.call("files", action="rename", _prefetched={"x": 1}, _allow=True)
        self.assertEqual(self.ran, [{"action": "rename"}])

    def test_allow_for_this_session_covers_one_action(self):
        self.answer = "allow_session"
        self.call("files", action="rename", path="a")
        self.call("files", action=" Rename", path="b")
        self.assertEqual(len(self.asked), 1)
        for _ in range(2):
            self.call("files", action="delete", path="a")
        self.assertEqual([q.danger for q in self.asked[1:]], ["destructive", "destructive"])
        self.call("files", action="rename", path="a", session="another client")
        self.assertEqual(len(self.asked), 4)

    def test_lost_work_is_asked_in_autopilot_and_after_allow_for_session(self):
        self.answer = "allow_session"
        self.call("files", action="rename")
        self.answer = "allow_once"
        self.notices = [approval.Notice("12 features would be lost")]
        self.call("files", action="rename")
        self.settings.permission_mode = "autopilot"
        self.call("files", action="rename")
        self.assertEqual([q.notices for q in self.asked], [(), *[("12 features would be lost",)] * 2])
        self.answer = "deny"
        self.assertEqual(self.call("files", action="rename")["code"], "USER_DENIED")
        self.assertEqual(len(self.ran), 3)
        self.notices = []
        self.call("files", action="delete")
        self.assertEqual(len(self.ran), 4)


class InstructionTests(unittest.TestCase):
    def test_claude_code_shows_all_of_it(self):
        self.assertLessEqual(len(bridge_mod.MCP_INSTRUCTIONS), 4096)


class OutsideFolderTests(BridgeTestCase):
    """Files outside the Connected Folders are asked in every mode, every time."""

    def test_autopilot_asks_every_time_and_shows_the_path(self):
        self.settings.permission_mode = "autopilot"
        for _ in range(2):
            self.assertNotIn("_error", self.call("add_data", uri=OUTSIDE))
        self.assertEqual([(q.outside_paths, q.session_key) for q in self.asked], [((OUTSIDE,), None)] * 2)

    def test_session_approval_does_not_cover_outside_files(self):
        self.answer = "allow_session"
        self.call("add_data", uri="https://example.com/a.geojson")
        self.call("add_data", uri="https://example.com/b.geojson")
        self.assertEqual(len(self.asked), 1)
        self.call("add_data", uri=OUTSIDE)
        self.assertEqual(len(self.asked), 2)

    def test_deny_and_ask_mode_block(self):
        self.settings.permission_mode = "autopilot"
        self.answer = "deny"
        self.assertEqual(self.call("add_data", uri=OUTSIDE)["code"], "USER_DENIED")
        self.settings.permission_mode = "ask"
        self.assertEqual(self.call("add_data", uri=OUTSIDE)["code"], "READ_ONLY_MODE")
        self.assertEqual((len(self.asked), self.ran), (1, []))

    def test_autopilot_does_not_ask_for_online_data(self):
        self.settings.permission_mode = "autopilot"
        self.call("add_data", uri="https://example.com/a.geojson")
        self.assertEqual(self.asked, [])


@unittest.skipIf(start_qgis() is None, "needs a headless QGIS (python-qgis)")
class DialogTests(unittest.TestCase):
    def setUp(self):
        self.bridge = bridge_mod.McpBridge(FakeSettings(), reg.ToolRegistry())

    def ask(self, question, click):
        """(answer, text, button names) of the real dialog, where the user clicks the button called `click`."""
        seen = {}

        def user(box):
            buttons = {b.text(): b for b in box.buttons()}
            seen.update(text=box.text() + box.informativeText(), buttons=sorted(b for b in buttons if "Details" not in b))
            buttons[click].click()

        with mock.patch.object(bridge_mod, "exec_dialog", user):
            answer = self.bridge._ask_approval("files", {"action": "rename"}, question)
        return answer, seen["text"], seen["buttons"]

    def test_session_button_says_what_it_covers(self):
        question = approval.Approval("write", "files:rename:write")
        answer, text, buttons = self.ask(question, "Allow for this session")
        self.assertEqual((answer, buttons), ("allow_session", ["Allow for this session", "Allow once", "Deny"]))
        self.assertIn("files (rename)", text)
        self.assertEqual(self.ask(question, "Allow once")[0], "allow_once")
        self.assertEqual(self.ask(question, "Deny")[0], "deny")

    def test_no_session_button_when_every_call_is_asked(self):
        answer, text, buttons = self.ask(approval.Approval("destructive", None), "Allow once")
        self.assertEqual((answer, buttons), ("allow_once", ["Allow once", "Deny"]))
        self.assertNotIn("this session", text)

    def test_notices_and_paths_are_shown_escaped_and_without_passwords(self):
        question = approval.Approval("write", None, ("lost: <b>x</b>\nsecond line",), ("<i>y</i>", "host=h password=hunter2"))
        text = self.ask(question, "Deny")[1]
        for part in ("lost: &lt;b&gt;x&lt;/b&gt;", "second line", "&lt;i&gt;y&lt;/i&gt;"):
            self.assertIn(part, text)
        self.assertNotIn("hunter2", text)


if __name__ == "__main__":
    unittest.main()
