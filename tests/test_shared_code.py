# SPDX-License-Identifier: GPL-2.0-or-later
"""The code shared by Q-Copilot MCP and Q-Copilot stays identical in both plugins (see dev/sync_shared.py)."""
from __future__ import annotations

import ast
import importlib.util
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("sync_shared", ROOT / "dev" / "sync_shared.py")
sync = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("sync_shared", sync)  # dataclasses look the module up
_spec.loader.exec_module(sync)

# A shared file must take these from core/brand.py instead of naming one plugin
PLUGIN_NAMES = re.compile(r'Q-Copilot MCP|q_copilot_mcp|qcopilot_mcp|QCopilotMCP|getLogger\(\s*["\']')


def partner() -> Path | None:
    other = [n for n in sync.REPOS if n != ROOT.name]
    path = ROOT.parent / other[0] if other else None
    return path if path is not None and (path / "metadata.txt").is_file() else None


def brand_names(root: Path) -> set[str]:
    tree = ast.parse((root / "core" / "brand.py").read_text(encoding="utf-8"))
    return {t.id for node in tree.body if isinstance(node, ast.Assign) for t in node.targets if isinstance(t, ast.Name)}


class SharedCodeTests(unittest.TestCase):
    def setUp(self):
        self.manifest = sync.load_manifest(ROOT)

    def test_the_manifest_lists_the_shared_code(self):
        self.assertGreaterEqual(len(self.manifest), 20)
        for rel in ("core/compat.py", "core/redaction.py", "tools/processing_tools.py", "dev/sync_shared.py"):
            self.assertIn(rel, self.manifest)

    def test_every_shared_file_is_as_at_the_last_sync(self):
        for rel, expected in self.manifest.items():
            with self.subTest(rel):
                self.assertEqual(sync.digest(ROOT / rel), expected,
                                 f"{rel} was changed without `python dev/sync_shared.py --write`, so the other plugin "
                                 "still has the old version")

    def test_shared_files_do_not_name_one_plugin(self):
        for rel in self.manifest:
            if rel.startswith(("dev/", "tests/")):
                continue
            text = (ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(rel):
                self.assertIsNone(PLUGIN_NAMES.search(text), f"{rel} names one plugin; take it from core/brand.py")

    def test_the_other_plugin_has_the_same_shared_files(self):
        other = partner()
        if other is None:
            self.skipTest("the other plugin is not checked out next to this one")
        self.assertEqual(sync.load_manifest(other), self.manifest)
        for rel in self.manifest:
            with self.subTest(rel):
                self.assertEqual(sync.digest(other / rel), sync.digest(ROOT / rel))

    def test_both_plugins_have_the_same_brand_names(self):
        other = partner()
        if other is None:
            self.skipTest("the other plugin is not checked out next to this one")
        self.assertEqual(brand_names(ROOT), brand_names(other))


class SyncScriptTests(unittest.TestCase):
    """The sync script on two small plugin folders."""

    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="qcopilot_test_sync_"))
        self.roots = {name: base / name for name in sync.REPOS}
        self.a, self.b = (self.roots[n] for n in sync.REPOS)
        for root in self.roots.values():
            (root / "core").mkdir(parents=True)
            (root / "metadata.txt").write_text("[general]\n", encoding="utf-8")
            (root / "core" / "x.py").write_text("x = 1\n", encoding="utf-8")
        self.a.joinpath("core", "y.py").write_bytes(b"y = 1\r\n")  # CRLF here, LF there: still the same file
        self.b.joinpath("core", "y.py").write_bytes(b"y = 1\n")
        code, _ = sync.sync(self.roots, write=True, add=["core/x.py", "core/y.py"], prefer=sync.REPOS[0])
        self.assertEqual(code, 0)

    def test_an_edit_in_one_plugin_is_copied_to_the_other(self):
        self.b.joinpath("core", "x.py").write_text("x = 2\n", encoding="utf-8")
        code, lines = sync.sync(self.roots)
        self.assertEqual(code, 1)  # a check reports it
        self.assertTrue(any("core/x.py" in line for line in lines))
        code, _ = sync.sync(self.roots, write=True)
        self.assertEqual(code, 0)
        self.assertEqual(self.a.joinpath("core", "x.py").read_text(encoding="utf-8"), "x = 2\n")
        self.assertEqual(sync.load_manifest(self.a), sync.load_manifest(self.b))
        self.assertEqual(sync.sync(self.roots)[0], 0)

    def test_the_destination_keeps_its_line_endings(self):
        self.b.joinpath("core", "y.py").write_bytes(b"y = 2\n")
        sync.sync(self.roots, write=True)
        self.assertEqual(self.a.joinpath("core", "y.py").read_bytes(), b"y = 2\r\n")

    def test_edits_in_both_plugins_are_not_overwritten(self):
        self.a.joinpath("core", "x.py").write_text("x = 'a'\n", encoding="utf-8")
        self.b.joinpath("core", "x.py").write_text("x = 'b'\n", encoding="utf-8")
        code, lines = sync.sync(self.roots, write=True)
        self.assertEqual(code, 1)
        self.assertTrue(any(line.startswith("CONFLICT: core/x.py") for line in lines))
        self.assertEqual(self.a.joinpath("core", "x.py").read_text(encoding="utf-8"), "x = 'a'\n")
        self.assertEqual(self.b.joinpath("core", "x.py").read_text(encoding="utf-8"), "x = 'b'\n")
        code, _ = sync.sync(self.roots, write=True, prefer=sync.REPOS[1])
        self.assertEqual(code, 0)
        self.assertEqual(self.a.joinpath("core", "x.py").read_text(encoding="utf-8"), "x = 'b'\n")


if __name__ == "__main__":
    unittest.main()
