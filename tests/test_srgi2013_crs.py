# SPDX-License-Identifier: GPL-2.0-or-later
"""SRGI2013 EPSG codes suggested by the CRS advisor must be real and match the UTM zone."""
from __future__ import annotations

import re
import unittest

from ._support import REPO, load

sh = load("core.spatial_harness")

try:
    from qgis.core import QgsCoordinateReferenceSystem
except ImportError:
    QgsCoordinateReferenceSystem = None

# EPSG registry: SRGI2013 / UTM zone 46N-52N and 47S-54S (no other SRGI2013 UTM zones exist)
NORTH = {46: 9476, 47: 9477, 48: 9478, 49: 9479, 50: 9480, 51: 9481, 52: 9482}
SOUTH = {47: 9487, 48: 9488, 49: 9489, 50: 9490, 51: 9491, 52: 9492, 53: 9493, 54: 9494}


def advise(zone: int, lat: float) -> dict:
    # central meridian, except zone 46 which reaches Indonesia only at its eastern edge
    lon = 95.0 if zone == 46 else zone * 6 - 183
    return sh.recommend_projected_crs(lon - 0.1, lat - 0.1, lon + 0.1, lat + 0.1)


def codes(text: str) -> list[int]:
    return [int(c) for c in re.findall(r"EPSG:(\d+)", text)]


class Srgi2013CrsTests(unittest.TestCase):
    def test_utm_zone_codes(self):
        for lat, table, base in ((2.0, NORTH, 32600), (-5.0, SOUTH, 32700)):
            for zone, srgi in table.items():
                with self.subTest(zone=zone, lat=lat):
                    rec = advise(zone, lat)
                    self.assertEqual(rec["recommended_epsg"], f"EPSG:{base + zone}")
                    self.assertEqual(codes(rec["datum_note"]), [srgi, 9470, base + zone])

    def test_zones_without_srgi_utm_fall_back_to_geographic(self):
        for zone, lat, wgs in ((53, 2.0, 32653), (54, 2.0, 32654), (46, -5.0, 32746)):
            with self.subTest(zone=zone, lat=lat):
                self.assertEqual(codes(advise(zone, lat)["datum_note"]), [9470, wgs])

    def test_other_countries_get_local_utm_without_indonesian_note(self):
        for name, lon, lat, epsg in (
            ("Berlin", 13.4, 52.5, "EPSG:32633"),
            ("Nairobi", 36.8, -1.3, "EPSG:32737"),
            ("Sao Paulo", -46.6, -23.5, "EPSG:32723"),
            ("Tokyo", 139.7, 35.7, "EPSG:32654"),
        ):
            with self.subTest(name):
                rec = sh.recommend_projected_crs(lon - 0.1, lat - 0.1, lon + 0.1, lat + 0.1)
                self.assertEqual(rec["recommended_epsg"], epsg)
                self.assertEqual(rec["datum_note"], "")

    def test_no_wrong_codes_in_source_texts(self):
        # 9468 is geocentric SRGI2013; 23888 is ID74 / UTM 48S, not DGN95
        for path in [p for d in ("core", "tools", "ui") for p in (REPO / d).rglob("*.py")]:
            with self.subTest(path.name):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"EPSG:(9468|23888)\b")

    @unittest.skipIf(QgsCoordinateReferenceSystem is None, "needs QGIS Python")
    def test_codes_match_the_proj_database(self):
        for hemi, lat, table in (("N", 2.0, NORTH), ("S", -5.0, SOUTH)):
            for zone in table:
                with self.subTest(zone=f"{zone}{hemi}"):
                    code = codes(advise(zone, lat)["datum_note"])[0]
                    crs = QgsCoordinateReferenceSystem(f"EPSG:{code}")
                    self.assertTrue(crs.isValid())
                    self.assertEqual(crs.description(), f"SRGI2013 / UTM zone {zone}{hemi}")
        geo = QgsCoordinateReferenceSystem("EPSG:9470")
        self.assertTrue(geo.isValid() and geo.isGeographic())
        self.assertEqual(geo.description(), "SRGI2013")


if __name__ == "__main__":
    unittest.main()
