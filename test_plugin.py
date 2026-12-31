import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import keygen_eu_studio as plugin


class FakePage:
    def __init__(self, out_dir: str):
        self._cfg = dict(plugin.DEFAULT_CONFIG)
        self._cfg["auto_load_into_plate"] = False
        self._cfg["output_dir"] = out_dir

    def current_config(self):
        return dict(self._cfg)


class KeyGenPluginTests(unittest.TestCase):
    def test_url_allowlist(self):
        self.assertEqual(
            plugin._normalize_remote_url("https://keygen-eu.pages.dev/foo"),
            "https://keygen-eu.pages.dev/",
        )
        with self.assertRaises(RuntimeError):
            plugin._normalize_remote_url("https://evil.example.com/")
        with self.assertRaises(RuntimeError):
            plugin._normalize_remote_url("http://keygen-eu.pages.dev/")

    def test_flipper_list_and_read_parsing(self):
        sample_list = (
            "[D] sub\n"
            "[F] haus_abus.keycopy 185b\n"
            "[F] notes.txt 40b\n"
        )
        sample_read = (
            "Size: 150\n"
            "Filetype: Flipper Key Copier File\n"
            "Version: 1\n"
            "Manufacturer: ABUS\n"
            "Format Name: ABUS C83 (5-Pin)\n"
            "Bitting Pattern: 3-5-2-6-4\n"
        )

        with patch.object(plugin, "_run_flipper_cli") as mock_cli:
            mock_cli.side_effect = [
                ("Flipper Zero (COM4)", sample_list),
                ("Flipper Zero (COM4)", ""),
            ]
            res = plugin.flipper_list_keycopy_files()
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["files"]), 1)
            self.assertEqual(res["files"][0]["name"], "haus_abus.keycopy")
            self.assertEqual(res["files"][0]["path"], "/ext/apps_data/key_copier_eu/haus_abus.keycopy")

        with patch.object(plugin, "_run_flipper_cli", return_value=("Flipper Zero (COM4)", sample_read)):
            r = plugin.flipper_read_keycopy_file("/ext/apps_data/key_copier_eu/haus_abus.keycopy")
            self.assertTrue(r["ok"])
            self.assertIn("ABUS C83 (5-Pin)", r["content"])

        with self.assertRaises(RuntimeError):
            plugin.flipper_read_keycopy_file("/ext/subghz/secret.sub")

    def test_local_http_server_and_stl_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = plugin._LocalStudioServer(FakePage(tmp))
            port = srv.ensure_started()

            html = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read().decode("utf-8")
            self.assertIn("KeyGen EU Studio", html)
            self.assertIn("orcaslicer-keygen-bridge", html)
            self.assertIn("window.__ORCA_BRIDGE__", html)

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/load_model?name=ABUS_C83_3-5-2-6-4.stl",
                data=b"solid test\nendsolid test\n",
                headers={"Content-Type": "application/octet-stream"},
                method="POST",
            )
            res = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
            self.assertTrue(res["ok"])
            self.assertEqual(res["filename"], "ABUS_C83_3-5-2-6-4.stl")
            self.assertTrue(os.path.isfile(os.path.join(tmp, "ABUS_C83_3-5-2-6-4.stl")))


if __name__ == "__main__":
    unittest.main()
