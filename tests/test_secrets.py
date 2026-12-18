# SPDX-License-Identifier: GPL-2.0-or-later
"""B12 and B13: secret files stay protected, and passwords in tool results are hidden."""
from __future__ import annotations

import os
import unittest

from ._support import load

folders = load("core.connected_folders")
redaction = load("core.redaction")
compat = load("core.compat")


class SecretFileTests(unittest.TestCase):
    def test_protected_files(self):
        base = os.path.join(os.path.expanduser("~"), "project")
        for name in (".env", "id_rsa", "qgis-auth.db", "qgis-auth.db-wal", "qgis-auth.db-shm", "qgis-auth.db-journal",
                     "QGIS3.ini", "qgis4.ini", "QGIS3.INI"):
            with self.subTest(name):
                self.assertIsNotNone(folders.is_sensitive_path(os.path.join(base, name)))
        self.assertIsNone(folders.is_sensitive_path(os.path.join(base, "roads.gpkg")))

    @unittest.skipUnless(compat.IS_WINDOWS, "NTFS streams and trailing dots exist on Windows only")
    def test_windows_tricks_do_not_hide_a_secret_file(self):
        for name in (".env::$DATA", "id_rsa::$DATA", "roads.gpkg:hidden", "id_rsa.", "id_rsa. ."):
            with self.subTest(name):
                self.assertIsNotNone(folders.is_sensitive_path(os.path.join("D:\\", "work", name)))
        self.assertIsNone(folders.is_sensitive_path("D:\\work\\roads.gpkg"))

    def test_folders_that_hold_settings_of_every_program_cannot_be_connected(self):
        home = os.path.expanduser("~")
        broad = [os.path.dirname(home)]
        if compat.IS_WINDOWS:
            broad += [os.environ.get("ProgramData", "C:\\ProgramData"), os.path.join(home, "AppData"),
                      os.path.join(home, "AppData", "Roaming", "QGIS")]
            if os.environ.get("LOCALAPPDATA"):
                broad.append(os.environ["LOCALAPPDATA"])
        for folder in broad:
            with self.subTest(folder):
                self.assertTrue(folders.is_folder_too_broad(folder) or folders.is_sensitive_path(folder))
        self.assertFalse(folders.is_folder_too_broad(os.path.join(home, "Documents", "GIS")))


class RedactionTests(unittest.TestCase):
    def test_passwords_in_every_common_form_are_hidden(self):
        for text, secret in (
            ("dbname='gis' host=db user='a' password='hunter2' sslmode=disable", "hunter2"),
            ('password="hunter2"', "hunter2"),
            ("https://tiles.example/{z}/{x}/{y}.png?access_token=pk.abc123def", "pk.abc123def"),
            ("https://maps.example/tile?key=AbCdEf123456", "AbCdEf123456"),
            ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig", "eyJhbGciOiJIUzI1NiJ9"),
            ("https://user:s3cret@example.com/wfs", "s3cret"),
            ("postgresql://gis:s3cret@db.local:5432/gis", "s3cret"),
            ("client_secret=xyz789&refresh_token=abc456", "xyz789"),
            ("client_secret=xyz789&refresh_token=abc456", "abc456"),
        ):
            with self.subTest(text):
                clean = redaction.scrub_secrets(text)
                self.assertNotIn(secret, clean)

    def test_ordinary_text_is_kept(self):
        for text in ("dbname='gis' host=db.local port=5432 sslmode=require", "https://example.com/wfs?typename=roads",
                     "The primary key is fid", "monkey=3"):
            with self.subTest(text):
                self.assertEqual(redaction.scrub_secrets(text), text)

    def test_secret_keys_of_a_dict_are_hidden(self):
        payload = {"access_token": "a", "Authorization": "Bearer b", "client_secret": "c", "name": "roads"}
        self.assertEqual(redaction.scrub_payload(payload),
                         {"access_token": "***", "Authorization": "***", "client_secret": "***", "name": "roads"})


if __name__ == "__main__":
    unittest.main()
