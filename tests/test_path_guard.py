# SPDX-License-Identifier: GPL-2.0-or-later
"""Files outside the Connected Folders must always be reported, whatever way they are written."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from unittest import mock

from ._support import FakeSettings, load

pg = load("core.path_guard")

KINDS = {
    "input": ("source", False), "overlay": ("source", False), "layers": ("multilayer", False), "extra": ("string", False),
    "expression": ("expression", False), "distance": ("distance", False), "output": ("sink", True),
}


class PathGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = os.path.realpath(tmp.name)
        self.work, self.readonly, self.secret, self.qtemp = (os.path.join(base, n) for n in ("work", "ro", "work secret", "qtemp"))
        for d in (self.work, self.readonly, self.secret, self.qtemp):
            os.makedirs(d)
            open(os.path.join(d, "a.gpkg"), "w").close()
        self.settings = FakeSettings()
        self.settings.set("connected_folders_json", json.dumps([
            {"id": "1", "path": self.work, "label": "Work", "enabled": True, "writable": True},
            {"id": "2", "path": self.readonly, "label": "RO", "enabled": True, "writable": False},
        ]))
        for target, value in (("algorithm_parameters", lambda _a: KINDS), ("_processing_temp_dir", lambda: self.qtemp)):
            p = mock.patch.object(pg, target, value)
            p.start()
            self.addCleanup(p.stop)

    def f(self, folder, name="a.gpkg"):
        return os.path.join(folder, name).replace("\\", "/")

    def add(self, uri, **kw):
        return pg.paths_outside_folders("add_data", {"uri": uri, **kw}, self.settings)

    def run_alg(self, **params):
        return pg.paths_outside_folders("run_processing", {"algorithm": "native:x", "parameters": params}, self.settings)

    def test_inside_and_online_sources_pass(self):
        for uri in (
            self.f(self.work), self.f(self.readonly), self.f(self.work) + "|layername=roads", self.f(self.work).replace("/", os.sep),
            "/vsizip/" + self.f(self.work, "a.zip") + "/b.shp", "file:///" + self.f(self.work).lstrip("/"),
            "https://example.com/a.geojson", "/vsicurl/https://example.com/a.tif", "/vsis3/bucket/a.tif", "/vsizip//vsicurl/https://e.com/a.zip",
            "type=xyz&url=https://tile.example.com/{z}/{x}/{y}.png&zmax=19",
        ):
            with self.subTest(uri):
                self.assertEqual(self.add(uri), [])
        self.assertEqual(self.add("url='https://e.com/wfs' typename='a'", provider="wfs"), [])

    def test_outside_sources_are_reported(self):
        s = self.f(self.secret)
        for uri in (
            s, s.replace("/", os.sep), s + "|layername=x", "/vsizip/" + s, "/vsizip/{" + s + "}", "file:///" + s.lstrip("/"),
            "file://server/share/a.gpkg", "GPKG:" + s + ":t", self.work + "/../work secret/a.gpkg", "//server/share/a.gpkg",
            f"<VRTDataset><SourceFilename>{s}</SourceFilename></VRTDataset>", f"type=xyz&url=file:///{s}",
            f"type=mbtiles&url={s}&url=https://e.com", "/vsicurl?header_file=" + s + "&url=https://e.com",
            self.f(self.work) + f"|option:PRELUDE_STATEMENTS=ATTACH '{s}'", f"dbname='{s}' table=x", "postgres://u@h/db", "~/a.gpkg",
        ):
            with self.subTest(uri):
                self.assertTrue(self.add(uri))
        self.assertTrue(self.add(f"?layer=ogr:{s}&x=https://e.com", provider="virtual"))

    def test_no_connected_folder_reports_every_local_file(self):
        self.settings.set("connected_folders_json", "[]")
        self.assertTrue(self.add(self.f(self.work)))
        self.assertEqual(self.add("https://example.com/a.geojson"), [])

    def test_processing_inputs_and_outputs(self):
        ok = dict(INPUT="Roads", OVERLAY=self.f(self.readonly), DISTANCE=10, EXPRESSION='"a"/2 + "b" // 3', OUTPUT="TEMPORARY_OUTPUT")
        self.assertEqual(self.run_alg(**ok), [])
        self.assertEqual(self.run_alg(INPUT=self.f(self.qtemp), OUTPUT=self.f(self.work, "new.gpkg")), [])
        self.assertEqual(self.run_alg(INPUT="Roads", OUTPUT="memory:result"), [])
        for params in (
            {"INPUT": self.f(self.secret)}, {"input": self.f(self.secret)}, {"LAYERS": ["Roads", self.f(self.secret)]},
            {"LAYERS": "Roads;" + self.f(self.secret)}, {"INPUT": {"source": self.f(self.secret)}},
            {"OUTPUT": self.f(self.secret, "new.gpkg")}, {"OUTPUT": self.f(self.readonly, "new.gpkg")}, {"OUTPUT": "new.gpkg"},
            {"OUTPUT": f"ogr:dbname='{self.f(self.work)}' table=\"x\""},
            {"EXTRA": f"-cutline {self.f(self.secret)}"}, {"EXTRA": f"-cutline {self.f(self.work)} -of {self.f(self.secret)}"},
            {"EXTRA": f"-cutline '{self.f(self.work)}/../../x.shp'"}, {"EXTRA": f"https://e.com/a -cutline {self.f(self.secret)}"}, {"EXPRESSION": f"load_layer('{self.f(self.secret)}', 'ogr')"},
        ):
            with self.subTest(params):
                self.assertTrue(self.run_alg(**params))
        self.assertEqual(self.run_alg(EXTRA=f"-cutline {self.f(self.work)} -dstnodata 0"), [])

    def test_other_tools_that_take_a_source(self):
        s = self.f(self.secret)
        for tool, args in (("configure_3d_tiles", {"url": s}), ("add_basemap_xyz", {"custom_xyz_url": "file:///" + s}),
                           ("connection_load_to_canvas", {"connection": "STAC", "layer_or_table": s})):
            with self.subTest(tool):
                self.assertTrue(pg.paths_outside_folders(tool, args, self.settings))
        for tool, args in (("configure_3d_tiles", {"url": "https://e.com/tileset.json"}), ("add_basemap_xyz", {"preset": "osm"}),
                           ("add_basemap_xyz", {"custom_xyz_url": "https://e.com/{z}/{x}/{y}.png"}),
                           ("connection_load_to_canvas", {"layer_or_table": "public.roads"}), ("list_layers", {"uri": s})):
            with self.subTest(tool):
                self.assertEqual(pg.paths_outside_folders(tool, args, self.settings), [])

    def test_a_failing_check_asks(self):
        with mock.patch.object(pg, "_processing_temp_dir", side_effect=RuntimeError("x")):
            self.assertTrue(self.add("https://example.com/a.geojson"))


if __name__ == "__main__":
    unittest.main()
