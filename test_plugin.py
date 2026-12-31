import hashlib
import json
from pathlib import Path
import os
import runpy
import sys
from types import SimpleNamespace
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
    @patch.object(plugin, "_fetch_bytes", side_effect=OSError("offline"))
    def test_only_the_local_wrapper_can_load_personal_references(self, _fetch):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
            root = Path(tmp) / "KeyGenEUStudio"
            root.mkdir()
            refs = root / "heads.json"
            refs.write_text('[{"maker":"Fixture</script>"}]', encoding="utf-8")
            srv = plugin._LocalStudioServer(FakePage(tmp))
            port = srv.ensure_started()
            self.addCleanup(srv._httpd.server_close)
            self.addCleanup(srv._httpd.shutdown)
            base = f"http://127.0.0.1:{port}/"

            def read(query):
                with urllib.request.urlopen(base + query, timeout=5) as response:
                    return response.read()

            self.assertNotIn(b"Fixture", read(""))
            self.assertNotIn(b"Fixture", read("?session=wrong"))
            private = "?session=" + srv.session
            self.assertIn(private, plugin._build_wrapper_html(port, srv.session))
            html = read(private)
            self.assertIn(b"Fixture\\u003c/script>", html)
            self.assertNotIn(b"Fixture</script>", html)
            self.assertNotIn(b"Fixture", srv.get_patched_html())
            with patch.object(plugin, "LOCAL_ASSETS_HTML", __file__):
                self.assertNotIn(b"Fixture", read(private))
            refs.write_text("invalid", encoding="utf-8")
            self.assertEqual(read(private), read(""))

    def test_export_reference_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = plugin._LocalStudioServer(FakePage(tmp))
            port = srv.ensure_started()
            self.addCleanup(srv._httpd.server_close)
            self.addCleanup(srv._httpd.shutdown)
            url = f"http://127.0.0.1:{port}/api/save_file?name="
            for name in ("unrelated.json", "keygen-heads-.json"):
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(url + name, data=b"[]", timeout=5)
                self.assertEqual(err.exception.code, 400)
                err.exception.close()
            name = "keygen-heads-xyz42.json"
            with urllib.request.urlopen(url + name, data=b"[]", timeout=5) as res:
                self.assertTrue(json.load(res)["ok"])
            self.assertEqual(Path(tmp, name).read_bytes(), b"[]")

    def test_saved_settings_survive_reopening(self):
        class Base:
            def get_config(self):
                return {"auto_load_into_plate": False, "output_dir": "local-folder"}

        host = SimpleNamespace(pages=SimpleNamespace(PagesPluginCapabilityBase=Base),
                               plugin=lambda cls: cls, base=object)
        with patch.dict(sys.modules, {"orca": host}):
            page = runpy.run_path(plugin.__file__)["KeyGenEUStudioPage"]()
        self.assertFalse(page.current_config()["auto_load_into_plate"])
        self.assertEqual(page.current_config()["output_dir"], "local-folder")
        page.on_message({"command": "set_auto_load", "enabled": True})
        self.assertTrue(page.current_config()["auto_load_into_plate"])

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

    def test_flipper_filename_and_error_handling(self):
        folder = plugin.KEYCOPY_DIRS[0] + "/"
        with patch.object(plugin, "_run_flipper_cli", return_value=("USB", "Storage error: missing")) as cli:
            for name in ("sub/entry.keycopy", "../entry.keycopy", "x.txt", "a\\b.keycopy",
                         "file.keycopy\nhelp.keycopy", 'quote".keycopy'):
                with self.assertRaises(RuntimeError):
                    plugin.flipper_read_keycopy_file(folder + name)
            cli.assert_not_called()
            with self.assertRaises(RuntimeError):
                plugin.flipper_read_keycopy_file(folder + "Missing file.keycopy")
            cli.assert_called_once_with('storage read "' + folder + 'Missing file.keycopy"')

    def test_verify_bundle_before_caching(self):
        raw = b"<html>verified</html>"
        meta = json.dumps({"sha256": hashlib.sha256(raw).hexdigest()}).encode()
        with tempfile.TemporaryDirectory() as tmp, patch.object(plugin, "_storage_root", return_value=tmp):
            srv = plugin._LocalStudioServer(FakePage(tmp))
            with patch.object(plugin, "_fetch_bytes", side_effect=[meta, b"<html>wrong</html>"]):
                self.assertNotIn(b"<html>wrong", srv.get_patched_html())
                self.assertFalse(Path(plugin._cache_html_path()).exists())
            with patch.object(plugin, "_fetch_bytes", side_effect=[meta, raw]):
                self.assertIn(b"<html>verified", srv.get_patched_html(force_refresh=True))
            cache = Path(plugin._cache_html_path())
            self.assertEqual(cache.read_bytes(), raw)
            cache.write_bytes(b"<html>bad cache</html>")
            with patch.object(plugin, "_fetch_bytes", side_effect=[meta, raw]):
                other = plugin._LocalStudioServer(FakePage(tmp))
                self.assertIn(b"<html>verified", other.get_patched_html())
            with patch.object(plugin, "_fetch_bytes", side_effect=OSError("offline")):
                offline = plugin._LocalStudioServer(FakePage(tmp))
                self.assertIn(b'id="manual-canvas"', offline.get_patched_html())

    @patch.object(plugin, "_fetch_bytes", side_effect=OSError("offline"))
    def test_local_http_server_and_stl_upload(self, _fetch):
        with tempfile.TemporaryDirectory() as tmp:
            srv = plugin._LocalStudioServer(FakePage(tmp))
            port = srv.ensure_started()
            self.addCleanup(srv._httpd.server_close)
            self.addCleanup(srv._httpd.shutdown)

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
            for name, origin in [("bad.exe", f"http://127.0.0.1:{port}"), ("extra.stl", "https://example.org")]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/load_model?name={name}",
                    data=b"test", headers={"Origin": origin})
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(req, timeout=5)
                self.assertIn(err.exception.code, (400, 403))
                err.exception.close()
                self.assertFalse(os.path.exists(os.path.join(tmp, name)))


if __name__ == "__main__":
    unittest.main()
