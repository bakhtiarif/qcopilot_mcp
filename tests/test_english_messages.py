# SPDX-License-Identifier: GPL-2.0-or-later
"""Built-in messages are English; Indonesian stays only in input keywords, preset IDs and model prompts."""
from __future__ import annotations

import ast
import re
import unittest

from ._support import REPO, load

gq = load("tools.geoqc_tools")
guard = load("core.output_guard")

_ID_WORDS = re.compile(
    r"\b(yang|dan|atau|tidak|dengan|untuk|dari|pada|ke|di|belum|sudah|sedang|memiliki|periksa|tinjau|perbaiki|"
    r"bersihkan|hapus|jalankan|menjalankan|membaca|memuat|mengatur|membuat|selesai|mulai|durasi|detik|kutipan|"
    r"klik|tunggu|batas|sisa|lanjutkan|maksimal|gambar|temuan|skor|laporan|ruas|geometri|celah|kosong|"
    r"tercapai|aktivitas|konfirmasi|menunggu|aktif|terlalu|sangat|titik|garis|semua|ini)\b",
    re.IGNORECASE,
)


# preset IDs, BMKG's official name, and a file extension
_NOT_MESSAGES = re.compile(r"batas-administrasi|bidang-tanah|kawasan-hutan|Badan Meteorologi, Klimatologi, dan Geofisika|\.ini\b")


def _is_input_or_prompt(text: str) -> bool:
    # regular expressions, search keywords / IDs (no sentence), and model instructions quoting Indonesian phrases
    return bool(re.search(r"\\[sbw]|\(\?:", text)) or "NEVER" in text or not re.search(r"[A-Z :.<]", text)


class EnglishMessageTests(unittest.TestCase):
    def test_no_indonesian_in_message_strings(self):
        found = []
        for path in sorted(p for p in REPO.rglob("*.py") if "tests" not in p.relative_to(REPO).parts):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            keywords = {id(c) for n in ast.walk(tree) if isinstance(n, (ast.Tuple, ast.List, ast.Set))
                        for c in n.elts if path.name in ("tool_registry.py", "spatial_harness.py", "output_guard.py")}
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in keywords:
                    hit = _ID_WORDS.search(_NOT_MESSAGES.sub("", node.value))
                    if hit and not _is_input_or_prompt(node.value):
                        found.append(f"{path.relative_to(REPO)}:{node.lineno} [{hit.group()}] {node.value[:90]!r}")
        self.assertEqual(found, [])

    def test_geoqc_audit_and_report(self):
        square = "POLYGON ((0 0, 100 0, 100 100, 0 100, 0 0))"
        shifted = "POLYGON ((50 0, 150 0, 150 100, 50 100, 50 0))"
        audit = gq.audit_wkt_records(
            [{"fid": 1, "wkt": square}, {"fid": 2, "wkt": shifted}, {"fid": 3, "wkt": square}],
            layer_name="Parcels", crs_authid="EPSG:23888", crs_wkt_or_desc="ID74 / UTM zone 48S", preset="bidang-tanah",
        )
        titles = {i["title"] for i in audit["issues"]}
        self.assertIn("Identical duplicate geometry", titles)
        self.assertIn("Polygon overlap", titles)
        self.assertTrue(any(t.startswith("Legacy Indonesian datum") for t in titles), titles)
        report = gq.render_geoqc_html_report("GeoQC Report", [audit], {"datasets_scanned": 1, "crs_consistent": True})
        self.assertIn("<html lang='en'>", report)
        self.assertIn("<th>Recommendation</th>", report)
        self.assertIsNone(_ID_WORDS.search(re.sub(r"<style>.*?</style>|bidang-tanah", "", report)))

    def test_process_labels(self):
        overlay = {"algorithm": "native:intersection", "parameters": {"INPUT": "Mines", "OVERLAY": "Forest"}}
        self.assertEqual(guard.humanize_tool_call("run_processing", overlay), "Running intersection between Mines and Forest")
        self.assertEqual(guard.humanize_tool_call("set_layer_visibility", {"layer": "Roads", "visible": False}), "Hiding layer Roads")
        self.assertEqual(guard.summarize_tool_outcome({"row_count": 1234}), "1,234 rows")
        self.assertEqual(guard.summarize_tool_outcome({"_error": "x"}), "needs retry")


if __name__ == "__main__":
    unittest.main()
