"""Tests the API layer against a local stand-in for a GameVault server.

    python -m unittest tests/api_test.py

The stand-in follows the API 17 spec in docs-json.json. User settings,
cache and keyring are never touched.
"""
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import platformdirs

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
# bin.util reads the settings dir on import, so redirect it first.
with mock.patch.object(platformdirs, "user_data_dir", return_value=_TMP.name):
    import bin.util as util
from bin.download_manager import DownloadManager


def _zip(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("game.sh", f"#!/bin/sh\necho {text}\n")
        z.writestr("data.bin", os.urandom(200_000))
    return buf.getvalue()


def _version(vid, path, tag, type_, indexed):
    return {"id": vid, "file_path": path, "version": tag, "type": type_,
            "size": "1", "early_access": False, "indexed_at": indexed}


FILES = {11: _zip("one"), 12: _zip("two")}
GAMES = {
    1: {"id": 1, "title": "Multi", "file_path": "/files/Multi (v2) (W_P).zip",
        "type": "WINDOWS_PORTABLE", "version": "v2",
        "metadata": {"title": "Multi", "rating": 90},
        "user_metadata": {"cover": {"id": 5}},
        "versions": [
            _version(11, "/files/Multi (v1) (W_P).zip", "v1",
                     "WINDOWS_PORTABLE", "2026-01-01T00:00:00.000Z"),
            _version(12, "/files/Multi (v2) (W_P).zip", "v2",
                     "WINDOWS_PORTABLE", "2026-02-01T00:00:00.000Z"),
        ]},
    # As sent by a server older than API 17.
    2: {"id": 2, "title": "Legacy", "file_path": "/files/Legacy (W_S).zip",
        "type": "WINDOWS_SETUP", "version": "v9", "metadata": {}},
    # The type is only known to the server, not in the filename.
    3: {"id": 3, "title": "Tool", "file_path": "/files/Tool.zip",
        "type": "WINDOWS_SOFTWARE", "metadata": {},
        "versions": [_version(31, "/files/Tool.zip", None,
                              "WINDOWS_SOFTWARE", "2026-01-01T00:00:00.000Z")]},
}
for i in range(100, 250):
    GAMES[i] = {"id": i, "title": f"Filler {i}", "file_path": f"/files/{i}.zip"}


class Handler(BaseHTTPRequestHandler):
    log = []

    def log_message(self, *args):
        pass

    def _send(self, body, code=200, ctype="application/json", head=False, **headers):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        path, _, query = self.path.partition("?")
        auth = self.headers.get("Authorization", "")
        head = self.command == "HEAD"
        Handler.log.append((self.command, path, query, auth, body))

        if path == "/api/status":
            return self._send({"status": "HEALTHY", "version": "17.2.0"})
        if path == "/external/shot.png":
            return self._send({}, 401)
        if path == "/api/auth/basic/login" and auth.startswith("Basic "):
            return self._send({"access_token": "good", "refresh_token": "r"})
        if path == "/api/auth/refresh" and auth == "Bearer r":
            return self._send({"access_token": "good", "refresh_token": "r"}, 201)
        if auth != "Bearer good":
            return self._send({"message": "Unauthorized"}, 401)
        if path == "/api/games":
            games = list(GAMES.values())
            limit = re.search(r"limit=(\d+)", query)
            if limit:
                games = games[:int(limit[1])]
            return self._send({"data": games, "meta": {}, "links": {}})
        if m := re.fullmatch(r"/api/games/(\d+)", path):
            return self._send(GAMES[int(m[1])])
        if m := re.fullmatch(r"/api/game/1/versions/(\d+)", path):
            data = FILES[int(m[1])]
            if rng := re.match(r"bytes=(\d+)-", self.headers.get("Range", "")):
                start = int(rng[1])
                return self._send(
                    data[start:], 206, "application/zip", head,
                    Content_Range=f"bytes {start}-{len(data)-1}/{len(data)}")
            return self._send(data, 200, "application/zip", head)
        if path == "/api/users/me":
            return self._send({"id": 1, "username": "a", "role": "3"})
        if path == "/api/users":
            return self._send([{"id": 1, "username": "a", "role": "3"},
                               {"id": 2, "username": "b", "role": 0}])
        if path == "/api/users/2":
            return self._send({"id": 2})
        if path == "/api/games/reindex":
            return self._send([])
        if path == "/api/media/5":
            return self._send(b"image", ctype="image/jpeg")
        if path == "/api/config/news":
            return self._send(b"# News", ctype="application/octet-stream")
        return self._send({}, 404)

    do_GET = do_PUT = do_POST = do_HEAD = _handle


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        util.config["SETTINGS"].update(
            url=self.base, username="a", install_location=self.dir.name)
        for p in (mock.patch.object(util, "_get_keyring_password", lambda: "pw"),
                  mock.patch.object(util, "online_status", True),
                  mock.patch.object(util, "DB_PATH",
                                    os.path.join(self.dir.name, "cache.db")),
                  mock.patch.object(util, "settings_location", self.dir.name)):
            p.start()
            self.addCleanup(p.stop)
        util._selected_versions.clear()
        util.refresh_jwt_token("a", "pw")
        Handler.log.clear()

    def download(self, gid):
        url, path, _ = util.get_download_info_for_gid(gid)
        done, result = threading.Event(), []
        DownloadManager().start_download(
            gid, url, path, headers=util.get_auth_headers("jwt"),
            complete_callback=lambda ok, msg: (result.append((ok, msg)), done.set()))
        self.assertTrue(done.wait(20))
        self.assertTrue(result[0][0], result)
        return url, path

    def test_lists_whole_library(self):
        self.assertEqual(len(util.fetch_game_titles()), len(GAMES))

    def test_default_version_is_the_servers(self):
        url, path, name = util.get_download_info_for_gid(1)
        self.assertEqual(url, f"{self.base}/api/game/1/versions/12")
        self.assertEqual(name, "Multi (v2) (W_P).zip")

    def test_download_and_install_chosen_version(self):
        util.select_version(1, 11)
        url, path = self.download(1)
        self.assertTrue(url.endswith("/api/game/1/versions/11"))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), FILES[11])

        # After a restart the archive on disk decides.
        util._selected_versions.clear()
        self.assertTrue(util.is_game_downloaded(1))
        result = util.unpack_game(1, kind="extract", game_type="W_P")
        self.assertTrue(result["ok"], result)
        self.assertEqual(util.get_installed_version_id(1), 11)

        # And once installed, the installed version always wins.
        os.remove(path)
        util.select_version(1, 12)
        info = util.fetch_game_info(1)
        self.assertEqual(util.get_selected_version(1, info)["id"], 11)

    def test_resumes_partial_download(self):
        _, path, _ = util.get_download_info_for_gid(1)
        with open(path, "wb") as f:
            f.write(FILES[12][:1000])
        self.download(1)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), FILES[12])

    def test_downloading_one_version_does_not_mark_another(self):
        self.download(1)
        util.select_version(1, 11)
        self.assertFalse(util.is_game_downloaded(1))

    def test_server_without_versions(self):
        url, _, name = util.get_download_info_for_gid(2)
        self.assertEqual(url, f"{self.base}/api/games/2/download")
        self.assertEqual(name, "Legacy (W_S).zip")
        info = util.fetch_game_info(2)
        self.assertEqual(
            util.version_game_type(util.get_selected_version(2, info)), "W_S")

    def test_type_comes_from_api_when_filename_has_no_tag(self):
        info = util.fetch_game_info(3)
        self.assertEqual(
            util.version_game_type(util.get_selected_version(3, info)), "W_SW")

    def test_same_filename_in_two_folders(self):
        versions = [_version(1, "/files/a/G.zip", "v1", None, ""),
                    _version(2, "/files/b/G.zip", "v1", None, "")]
        names = {util.version_filename(9, v, versions) for v in versions}
        self.assertEqual(len(names), 2)
        self.assertEqual(len(set(util.version_labels(versions))), 2)

    def test_expired_token_is_refreshed_without_a_new_login(self):
        util.JWT_TOKEN = "expired"
        self.assertEqual(len(util.list_users()), 2)
        self.assertNotIn("/api/auth/basic/login", [e[1] for e in Handler.log])

    def test_role_as_string(self):
        for fn in (util.get_current_user_role, util.get_current_user_id):
            if hasattr(fn, "_cache"):
                del fn._cache
        self.assertEqual(util.get_current_user_role(), 3)

    def test_admin_and_news_calls(self):
        self.assertEqual(len(util.list_users()), 2)
        self.assertTrue(util.update_user_role(2, 1))
        self.assertEqual(Handler.log[-1][4], {"role": 1})
        self.assertTrue(util.reindex_games())
        self.assertEqual(util.fetch_server_news(), "# News")
        self.assertIsNotNone(
            util.update_game_user_metadata(1, {"umu_store": "egs"}))
        self.assertEqual(Handler.log[-1][4],
                         {"user_metadata": {"umu_store": "egs"}})

    def test_cover_request_is_authenticated_first_time(self):
        util.get_box_art(1)
        media = [e for e in Handler.log if e[1] == "/api/media/5"]
        self.assertEqual([e[3] for e in media], ["Bearer good"])

    def test_token_never_sent_to_screenshot_host(self):
        info = {"id": 1, "user_metadata": {
            "url_screenshots": [f"{self.base}/external/shot.png"]}}
        with mock.patch.object(util, "fetch_game_info", lambda gid: info):
            self.assertEqual(util.get_screenshots(1), [])
        shots = [e for e in Handler.log if e[1] == "/external/shot.png"]
        self.assertEqual([e[3] for e in shots], [""])


if __name__ == "__main__":
    unittest.main()
