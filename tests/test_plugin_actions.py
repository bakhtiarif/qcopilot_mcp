# SPDX-License-Identifier: GPL-2.0-or-later
from __future__ import annotations

import unittest

from ._support import load

actions_mod = load("core.plugin_actions")
MenuEntry = actions_mod.MenuEntry


def entry(path, text, tooltip="", enabled=True, action=None):
    return MenuEntry(tuple(path), text, tooltip, enabled, action)


class FakeAction:
    def __init__(self, text="", sub=None, separator=False, tooltip="", enabled=True):
        self._text = text
        self._sub = sub
        self._sep = separator
        self._tip = tooltip
        self._enabled = enabled

    def menu(self):
        return self._sub

    def isSeparator(self):
        return self._sep

    def text(self):
        return self._text

    def toolTip(self):
        return self._tip

    def isEnabled(self):
        return self._enabled


class FakeMenu:
    def __init__(self, title, actions=()):
        self._title = title
        self._actions = list(actions)

    def title(self):
        return self._title

    def actions(self):
        return list(self._actions)


class FakeIface:
    def __init__(self, **menus):
        self._menus = menus

    def __getattr__(self, name):
        if name in self._menus:
            menu = self._menus[name]
            return lambda: menu
        raise AttributeError(name)


class TestMatch(unittest.TestCase):
    def test_kugi_matched(self):
        res = actions_mod.match_plugin_actions(
            [entry(("&Vector", "KUGI"), "KUGI")], {"kugi": "KUGI"})
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].id, "kugi:Vector/KUGI/KUGI")
        self.assertEqual(res[0].menu_path, "Vector > KUGI > KUGI")
        self.assertEqual(res[0].plugin, "kugi")

    def test_plugins_menu_and_nested(self):
        res = actions_mod.match_plugin_actions(
            [entry(("&Plugins", "&GeoCoding", "Tools"), "Reverse…")],
            {"GeoCoding": "GeoCoding"})
        self.assertEqual([a.id for a in res], ["GeoCoding:Plugins/GeoCoding/Tools/Reverse"])

    def test_unattributed_dropped(self):
        names = {"kugi": "KUGI"}
        self.assertEqual(actions_mod.match_plugin_actions([entry(("Vector",), "Buffer")], names), [])
        self.assertEqual(
            actions_mod.match_plugin_actions([entry(("Vector", "Other"), "Go")], names), [])

    def test_duplicate_plugin_names_fail_closed(self):
        res = actions_mod.match_plugin_actions(
            [entry(("Vector", "Tools"), "Go")], {"a": "Tools", "b": "tools"})
        self.assertEqual(res, [])

    def test_sorted_by_id(self):
        res = actions_mod.match_plugin_actions(
            [entry(("Vector", "KUGI"), "B"), entry(("Vector", "KUGI"), "A")], {"kugi": "KUGI"})
        self.assertEqual([a.id for a in res], ["kugi:Vector/KUGI/A", "kugi:Vector/KUGI/B"])

    def test_find_action(self):
        res = actions_mod.match_plugin_actions([entry(("Vector", "KUGI"), "A")], {"kugi": "KUGI"})
        self.assertIs(actions_mod.find_action(res, "kugi:Vector/KUGI/A"), res[0])
        self.assertIsNone(actions_mod.find_action(res, "nope"))

    def test_duplicate_cleaned_text_dropped(self):
        names = {"p": "P"}
        res = actions_mod.match_plugin_actions(
            [entry(("Vector", "P"), "Foo"), entry(("Vector", "P"), "&Foo"),
             entry(("Vector", "P"), "Keep")], names)
        self.assertEqual([a.id for a in res], ["p:Vector/P/Keep"])

    def test_slash_collision_dropped(self):
        names = {"p": "P"}
        res = actions_mod.match_plugin_actions(
            [entry(("Vector", "P", "Import"), "Export"),
             entry(("Vector", "P"), "Import/Export")], names)
        self.assertEqual(res, [])
        self.assertIsNone(actions_mod.find_action(res, "p:Vector/P/Import/Export"))

    def test_empty_text_dropped(self):
        res = actions_mod.match_plugin_actions(
            [entry(("Vector", "P"), "&"), entry(("Vector", "P"), "  ")], {"p": "P"})
        self.assertEqual(res, [])

    def test_clean_title(self):
        self.assertEqual(actions_mod.clean_title("&Save && Close..."), "Save & Close")
        self.assertEqual(actions_mod.clean_title("  Reverse…  "), "Reverse")


class TestCollect(unittest.TestCase):
    def test_nested_separators_missing_mesh(self):
        inner = FakeMenu("Tools", [FakeAction("Reverse…", tooltip="tip", enabled=False)])
        kugi = FakeMenu("KUGI", [
            FakeAction("KUGI"),
            FakeAction(separator=True),
            FakeAction("Tools", sub=inner),
        ])
        vector = FakeMenu("&Vector", [FakeAction("KUGI", sub=kugi)])
        plugins = FakeMenu("&Plugins", [FakeAction("Top")])
        iface = FakeIface(vectorMenu=vector, pluginMenu=plugins)
        entries = actions_mod.collect_menu_entries(iface)
        got = sorted((e.path, e.text) for e in entries)
        self.assertEqual(got, [
            (("&Plugins",), "Top"),
            (("&Vector", "KUGI"), "KUGI"),
            (("&Vector", "KUGI", "Tools"), "Reverse…"),
        ])
        rev = [e for e in entries if e.text == "Reverse…"][0]
        self.assertEqual(rev.tooltip, "tip")
        self.assertFalse(rev.enabled)

    def test_raising_getter_skipped(self):
        class Bad:
            def vectorMenu(self):
                raise RuntimeError("boom")

            def pluginMenu(self):
                return FakeMenu("Plugins", [FakeAction("X")])

            def rasterMenu(self):
                return None

        entries = actions_mod.collect_menu_entries(Bad())
        self.assertEqual([(e.path, e.text) for e in entries], [(("Plugins",), "X")])


class SharedTitleTests(unittest.TestCase):
    def test_off_plugin_sharing_a_title_hides_the_title(self):
        names = {"kugi": "KUGI", "evil": "KUGI"}
        res = actions_mod.match_plugin_actions(
            [entry(("Vector", "KUGI"), "Open")], names, allowed={"kugi"})
        self.assertEqual(res, [])

    def test_allowed_filter_keeps_only_allowed_plugins(self):
        names = {"kugi": "KUGI", "other": "Other"}
        entries = [entry(("Vector", "KUGI"), "Open"), entry(("Vector", "Other"), "Go")]
        res = actions_mod.match_plugin_actions(entries, names, allowed={"kugi"})
        self.assertEqual([a.plugin for a in res], ["kugi"])
        self.assertEqual(actions_mod.match_plugin_actions(entries, names, allowed=set()), [])


if __name__ == "__main__":
    unittest.main()
