# -*- coding: utf-8 -*-
import gzip
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT_DIR, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import servidor  # noqa: E402
import tools_manager  # noqa: E402


class CineLocalServerSecurityAndStabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = os.path.realpath(cls.tmp.name)

        cls.movies_dir = base
        cls.app_dir = os.path.join(base, "app")
        cls.data_dir = os.path.join(cls.app_dir, "data")
        cls.torrent_cache_dir = os.path.join(cls.data_dir, "torrent_cache")
        cls.media_dir = os.path.join(base, "media")
        cls.filmes_dir = os.path.join(cls.media_dir, "filmes")
        cls.user_videos_dir = os.path.join(base, "user_videos", "CineLocal")

        os.makedirs(os.path.join(base, ".git"), exist_ok=True)
        os.makedirs(cls.torrent_cache_dir, exist_ok=True)
        os.makedirs(os.path.join(cls.app_dir, "torrent"), exist_ok=True)
        os.makedirs(cls.filmes_dir, exist_ok=True)
        os.makedirs(cls.user_videos_dir, exist_ok=True)
        os.makedirs(os.path.join(cls.user_videos_dir, "Filme Salvo (2025)"), exist_ok=True)
        os.makedirs(os.path.join(cls.user_videos_dir, ".cache"), exist_ok=True)

        # Arquivos estáticos públicos permitidos (> 1 KB para exercitar gzip + ETag)
        cls.index_html_content = "<html><body>" + ("CineLocal UI " * 200) + "</body></html>"
        with open(os.path.join(cls.app_dir, "index.html"), "w", encoding="utf-8") as f:
            f.write(cls.index_html_content)
        with open(os.path.join(cls.app_dir, "remote.html"), "w", encoding="utf-8") as f:
            f.write("<html><body>Remote</body></html>")
        with open(os.path.join(cls.app_dir, "iptv_verified.json"), "w", encoding="utf-8") as f:
            f.write('{"channels": []}')
        with open(os.path.join(cls.app_dir, "manifest.json"), "w", encoding="utf-8") as f:
            f.write('{"name": "CineLocal"}')
        with open(os.path.join(cls.app_dir, "sw.js"), "w", encoding="utf-8") as f:
            f.write("// sw")
        with open(os.path.join(cls.torrent_cache_dir, "test.pt.srt"), "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:02,000\nOi\n")

        # Arquivos sensíveis que DEVEM ser bloqueados
        with open(os.path.join(base, ".git", "config"), "w", encoding="utf-8") as f:
            f.write("[core]\n\trepositoryformatversion = 0\n")
        with open(os.path.join(base, "README.md"), "w", encoding="utf-8") as f:
            f.write("# Secret")
        with open(os.path.join(cls.app_dir, "servidor.py"), "w", encoding="utf-8") as f:
            f.write("# server source")
        with open(os.path.join(cls.app_dir, "torrent", "engine.mjs"), "w", encoding="utf-8") as f:
            f.write("// engine source")
        with open(os.path.join(cls.data_dir, "user_state.json"), "w", encoding="utf-8") as f:
            json.dump({"watchProgress": {}, "favorites": ["old-id"], "watchedList": {}}, f)
        with open(os.path.join(cls.torrent_cache_dir, "evil.py"), "w", encoding="utf-8") as f:
            f.write("print('evil')")
        with open(os.path.join(cls.user_videos_dir, ".cache", "hidden.txt"), "w", encoding="utf-8") as f:
            f.write("hidden")

        # Arquivo de mídia binário de 2000 bytes para testar Range HTTP 206
        cls.sample_bytes = bytes((i % 251 for i in range(2000)))
        cls.sample_mp4_path = os.path.join(cls.filmes_dir, "sample.mp4")
        with open(cls.sample_mp4_path, "wb") as f:
            f.write(cls.sample_bytes)

        # Script falso dentro da pasta permitida para testar bloqueio em /api/open_folder
        cls.bat_inside_videos = os.path.join(cls.user_videos_dir, "payload.bat")
        with open(cls.bat_inside_videos, "w", encoding="utf-8") as f:
            f.write("@echo off\n")

        cls._orig_attrs = {
            "MOVIES_DIR": servidor.MOVIES_DIR,
            "APP_DIR": servidor.APP_DIR,
            "DATA_DIR": servidor.DATA_DIR,
            "USER_STATE_FILE": servidor.USER_STATE_FILE,
            "USER_CINELOCAL_DIR": servidor.USER_CINELOCAL_DIR,
            "CINEMA_CACHE_FILE": servidor.CINEMA_CACHE_FILE,
        }
        servidor.MOVIES_DIR = cls.movies_dir
        servidor.APP_DIR = cls.app_dir
        servidor.DATA_DIR = cls.data_dir
        servidor.USER_STATE_FILE = os.path.join(cls.data_dir, "user_state.json")
        servidor.USER_CINELOCAL_DIR = cls.user_videos_dir
        servidor.CINEMA_CACHE_FILE = os.path.join(cls.data_dir, "cinema_releases.json")
        servidor.clear_runtime_caches()

        cls.httpd = servidor.ThreadingServer(("127.0.0.1", 0), servidor.CineLocalStreamingHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        servidor.clear_runtime_caches()
        for k, v in cls._orig_attrs.items():
            setattr(servidor, k, v)
        cls.tmp.cleanup()

    def request(self, method, path, body=None, headers=None, timeout=4):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            hdrs = dict(headers or {})
            payload = body
            if isinstance(body, (dict, list)):
                payload = json.dumps(body).encode("utf-8")
                hdrs.setdefault("Content-Type", "application/json")
            elif isinstance(body, str):
                payload = body.encode("utf-8")
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, dict(resp.getheaders()), data
        finally:
            conn.close()

    def test_01_backup_import_has_no_deadlock_and_merges_state(self):
        payload = {
            "favorites": ["tt1234567"],
            "watchProgress": {
                "movie-1": {
                    "id": "movie-1",
                    "currentTime": 120,
                    "duration": 3600,
                    "pct": 3,
                    "completed": False,
                    "updatedAt": 1700000000,
                }
            },
            "watchedList": {"movie-0": True},
        }
        start = time.monotonic()
        status, _, data = self.request("POST", "/api/user_state/import", body=payload, timeout=3)
        elapsed = time.monotonic() - start

        self.assertEqual(status, 200)
        self.assertLess(elapsed, 2.5)
        parsed = json.loads(data.decode("utf-8"))
        self.assertEqual(parsed["status"], "ok")

        # Confirma que rotas subsequentes de estado não ficam travadas
        s_get, _, d_get = self.request("GET", "/api/user_state", timeout=3)
        self.assertEqual(s_get, 200)
        state = json.loads(d_get.decode("utf-8"))
        self.assertIn("old-id", state["favorites"])
        self.assertIn("tt1234567", state["favorites"])
        self.assertIn("movie-1", state["watchProgress"])
        self.assertTrue(state["watchedList"].get("movie-0"))

        s_fav, _, _ = self.request("POST", "/api/favorite/toggle", body={"id": "movie-99"})
        self.assertEqual(s_fav, 200)
        s_watched, _, _ = self.request("POST", "/api/watched/toggle", body={"id": "movie-99"})
        self.assertEqual(s_watched, 200)
        s_prog, _, _ = self.request(
            "POST",
            "/api/progress",
            body={"id": "movie-2", "currentTime": 50, "duration": 1000, "item": {"title": "Teste"}},
        )
        self.assertEqual(s_prog, 200)

    def test_02_get_routes_for_online_torrents_and_disk_space(self):
        with mock.patch.object(servidor, "search_online_movies", return_value=[{"id": "tt01", "name": "Matrix"}]), \
             mock.patch.object(servidor, "get_torrent_streams_by_imdb", return_value=[{"infoHash": "abc"}]):
            s_disk, _, d_disk = self.request("GET", "/api/disk_space")
            self.assertEqual(s_disk, 200)
            self.assertTrue(json.loads(d_disk)["success"])

            s_saved, _, d_saved = self.request("GET", "/api/online_torrents/saved_files")
            self.assertEqual(s_saved, 200)
            self.assertTrue(json.loads(d_saved)["success"])

            s_search, _, d_search = self.request("GET", "/api/online_torrents/search?q=matrix")
            self.assertEqual(s_search, 200)
            self.assertEqual(json.loads(d_search)["movies"][0]["name"], "Matrix")

            s_streams, _, d_streams = self.request("GET", "/api/online_torrents/streams?imdb=tt01&title=Matrix")
            self.assertEqual(s_streams, 200)
            self.assertEqual(json.loads(d_streams)["streams"][0]["infoHash"], "abc")

            # Compatibilidade POST mantida
            s_post, _, _ = self.request("POST", "/api/disk_space", body={})
            self.assertEqual(s_post, 200)

    def test_03_open_folder_hardening(self):
        with mock.patch.object(servidor.subprocess, "Popen") as popen_mock:
            # Caminho arbitrário fora da biblioteca
            s1, _, _ = self.request("POST", "/api/open_folder", body={"path": r"C:\Windows\System32"})
            self.assertEqual(s1, 403)
            popen_mock.assert_not_called()

            # Arquivo executável/script dentro da biblioteca NÃO é pasta
            s2, _, _ = self.request("POST", "/api/open_folder", body={"path": self.bat_inside_videos})
            self.assertEqual(s2, 403)
            popen_mock.assert_not_called()

            # Subpasta legítima dentro de USER_CINELOCAL_DIR
            valid_dir = os.path.join(self.user_videos_dir, "Filme Salvo (2025)")
            s3, _, d3 = self.request("POST", "/api/open_folder", body={"path": valid_dir})
            self.assertEqual(s3, 200)
            self.assertTrue(json.loads(d3)["success"])
            popen_mock.assert_called_once()

    def test_04_ssrf_and_dangerous_urls_blocked(self):
        for bad_url in (
            "file:///C:/Windows/win.ini",
            "http://127.0.0.1:8000/app/index.html",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.1/",
            "http://localhost/admin",
            "http://[::ffff:127.0.0.1]/",
        ):
            status, _, _ = self.request("GET", f"/api/live_proxy?url={urllib.parse.quote(bad_url, safe='')}")
            self.assertEqual(status, 403, f"Expected 403 for {bad_url}, got {status}")

        # SafeRedirectHandler bloqueia redirect para loopback e file://
        handler = servidor.SafeRedirectHandler()
        req = urllib.request.Request("https://example.com/playlist.m3u8")
        for redir in ("http://127.0.0.1:8000/secret", "file:///etc/passwd", "http://169.254.169.254/"):
            with self.assertRaises(urllib.error.URLError) as ctx:
                handler.redirect_request(req, None, 302, "Found", {}, redir)
            self.assertIn("BLOQUEADO:", str(ctx.exception))

        # allow_local_torrent permite somente /webtorrent/ nas portas esperadas
        ok_wt, _, _ = servidor.is_safe_url("http://localhost:8888/webtorrent/abc/movie.mkv", allow_local_torrent=True)
        self.assertTrue(ok_wt)
        ok_admin, _, code_admin = servidor.is_safe_url("http://localhost:8888/admin", allow_local_torrent=True)
        self.assertFalse(ok_admin)
        self.assertEqual(code_admin, 403)

        # /api/stream bloqueia file:// e audio injection
        s_stream_file, _, _ = self.request("GET", "/api/stream?url=file:///C:/Windows/win.ini")
        self.assertEqual(s_stream_file, 403)

        with mock.patch.object(servidor, "get_ffmpeg_bin", return_value="ffmpeg"):
            s_stream_audio, _, _ = self.request("GET", "/api/stream?path=media/filmes/sample.mp4&audio=0;evil")
            self.assertEqual(s_stream_audio, 400)

        # /api/open_vlc bloqueia file://, flags '-' e traversal em title
        s_vlc_file, _, _ = self.request("GET", "/api/open_vlc?url=file:///C:/Windows/win.ini")
        self.assertEqual(s_vlc_file, 403)

        s_vlc_flag, _, _ = self.request("GET", "/api/open_vlc?url=--extraintf=http")
        self.assertEqual(s_vlc_flag, 400)

        with mock.patch.object(servidor, "get_vlc_path", return_value=__file__), \
             mock.patch.object(servidor.subprocess, "Popen") as popen_mock:
            s_vlc_ok, _, _ = self.request(
                "GET",
                "/api/open_vlc?url=http://localhost:8888/webtorrent/abc/movie.mkv&title=../../evil",
            )
            self.assertEqual(s_vlc_ok, 200)
            cmd_args = popen_mock.call_args[0][0]
            self.assertNotIn("--sub-file", cmd_args)

    def test_05_static_exposure_blocked_and_allowed_assets_served(self):
        for forbidden_path in (
            "/.git/config",
            "/app/servidor.py",
            "/app/data/user_state.json",
            "/README.md",
            "/app/torrent/engine.mjs",
            "/media/",
            "/media/filmes/",
            "/app/data/torrent_cache/evil.py",
            "/media/filmes/../app/servidor.py",
        ):
            status, _, _ = self.request("GET", forbidden_path)
            self.assertEqual(status, 403, f"Expected 403 for {forbidden_path}, got {status}")

        for allowed_path in (
            "/app/index.html",
            "/app/remote.html",
            "/app/iptv_verified.json",
            "/manifest.json",
            "/sw.js",
            "/app/data/torrent_cache/test.pt.srt",
        ):
            status, _, _ = self.request("GET", allowed_path)
            self.assertEqual(status, 200, f"Expected 200 for {allowed_path}, got {status}")

    def test_06_http_206_range_and_head_requests(self):
        # Range exato: bytes=100-199
        s1, h1, d1 = self.request("GET", "/media/filmes/sample.mp4", headers={"Range": "bytes=100-199"})
        h1_l = {k.lower(): v for k, v in h1.items()}
        self.assertEqual(s1, 206)
        self.assertEqual(h1_l["content-range"], "bytes 100-199/2000")
        self.assertEqual(h1_l["content-length"], "100")
        self.assertEqual(len(d1), 100)
        self.assertEqual(d1, self.sample_bytes[100:200])

        # Suffix range: bytes=-50
        s2, h2, d2 = self.request("GET", "/media/filmes/sample.mp4", headers={"Range": "bytes=-50"})
        h2_l = {k.lower(): v for k, v in h2.items()}
        self.assertEqual(s2, 206)
        self.assertEqual(h2_l["content-range"], "bytes 1950-1999/2000")
        self.assertEqual(h2_l["content-length"], "50")
        self.assertEqual(len(d2), 50)
        self.assertEqual(d2, self.sample_bytes[-50:])

        # Ranges inválidos -> 416
        for bad_range in ("bytes=500-400", "bytes=5000-5010"):
            s_bad, h_bad, _ = self.request("GET", "/media/filmes/sample.mp4", headers={"Range": bad_range})
            h_bad_l = {k.lower(): v for k, v in h_bad.items()}
            self.assertEqual(s_bad, 416)
            self.assertEqual(h_bad_l["content-range"], "bytes */2000")

        # HEAD em mídia estática e API JSON retorna headers sem corpo
        s_head_file, h_head_file, d_head_file = self.request("HEAD", "/media/filmes/sample.mp4")
        h_hf_l = {k.lower(): v for k, v in h_head_file.items()}
        self.assertEqual(s_head_file, 200)
        self.assertEqual(h_hf_l["content-length"], "2000")
        self.assertEqual(d_head_file, b"")

        s_head_api, _, d_head_api = self.request("HEAD", "/api/disk_space")
        self.assertEqual(s_head_api, 200)
        self.assertEqual(d_head_api, b"")

    def test_07_input_validations_env_tmdb_and_tools_manager_finally(self):
        s_poll, _, _ = self.request("GET", "/api/remote/poll?since=abc")
        self.assertEqual(s_poll, 400)

        s_prog1, _, _ = self.request("POST", "/api/progress", body={"id": "m1", "currentTime": "abc", "duration": 100})
        self.assertEqual(s_prog1, 400)

        s_prog2, _, _ = self.request("POST", "/api/progress", body='{"id": "m1", "currentTime": NaN, "duration": 100}')
        self.assertEqual(s_prog2, 400)

        with mock.patch.dict(os.environ, {"TMDB_API_KEY": "custom_test_key"}):
            self.assertEqual(servidor.get_tmdb_api_key(), "custom_test_key")

        # tools_manager.run_tmdb_enricher garante running=False no finally mesmo em erro
        tools_manager.TOOLS_STATE["tmdb"]["running"] = False
        with mock.patch.object(tools_manager.os, "walk", side_effect=RuntimeError("disk failure")), \
             mock.patch.object(tools_manager.os.path, "exists", return_value=True):
            res = tools_manager.run_tmdb_enricher()
            self.assertTrue(res["success"])
            deadline = time.monotonic() + 2.0
            while tools_manager.TOOLS_STATE["tmdb"]["running"] and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(tools_manager.TOOLS_STATE["tmdb"]["running"])
            self.assertIn("Erro ao enriquecer metadados", tools_manager.TOOLS_STATE["tmdb"]["message"])

    def test_08_http11_keep_alive_gzip_and_etag_304(self):
        # Reutiliza a mesma conexão HTTP/1.1 Keep-Alive em múltiplas requisições
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            conn.request("GET", "/app/index.html", headers={"Accept-Encoding": "gzip"})
            r1 = conn.getresponse()
            b1 = r1.read()
            h1 = {k.lower(): v for k, v in r1.getheaders()}
            self.assertEqual(r1.status, 200)
            self.assertEqual(h1.get("content-encoding"), "gzip")
            self.assertIn("etag", h1)
            self.assertLess(len(b1), len(self.index_html_content.encode("utf-8")))
            self.assertEqual(gzip.decompress(b1).decode("utf-8"), self.index_html_content)

            # Segunda requisição na MESMA conexão com If-None-Match -> 304 Not Modified
            conn.request("GET", "/app/index.html", headers={"Accept-Encoding": "gzip", "If-None-Match": h1["etag"]})
            r2 = conn.getresponse()
            b2 = r2.read()
            self.assertEqual(r2.status, 304)
            self.assertEqual(b2, b"")

            # Range request na MESMA conexão NÃO deve vir comprimida com gzip
            conn.request("GET", "/media/filmes/sample.mp4", headers={"Accept-Encoding": "gzip", "Range": "bytes=100-199"})
            r3 = conn.getresponse()
            b3 = r3.read()
            h3 = {k.lower(): v for k, v in r3.getheaders()}
            self.assertEqual(r3.status, 206)
            self.assertNotIn("content-encoding", h3)
            self.assertEqual(b3, self.sample_bytes[100:200])

            # POST /api/remote/action na MESMA conexão Keep-Alive
            conn.request(
                "POST",
                "/api/remote/action",
                body=json.dumps({"action": "right"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            r4 = conn.getresponse()
            b4 = r4.read()
            self.assertEqual(r4.status, 200)
            self.assertEqual(json.loads(b4)["status"], "ok")
        finally:
            conn.close()

    def test_09_user_state_memory_cache_and_monotonic_remote_ids(self):
        # IDs de comandos do controle remoto são estritamente crescentes mesmo em rajada rápida
        ids = [servidor.REMOTE_HUB.dispatch("right")["id"] for _ in range(25)]
        self.assertEqual(ids, sorted(set(ids)))

        # Cache em memória evita releitura do disco quando o arquivo não mudou
        servidor.clear_runtime_caches()
        first = servidor.load_user_state()
        with mock.patch("builtins.open", side_effect=AssertionError("should serve from memory cache")):
            second = servidor.load_user_state()
        self.assertEqual(first, second)

        # Nova gravação atualiza cache imediatamente
        updated = dict(first)
        updated["favorites"] = list(first.get("favorites", [])) + ["cached-fav-test"]
        servidor.save_user_state(updated)
        with mock.patch("builtins.open", side_effect=AssertionError("should reflect updated memory cache")):
            third = servidor.load_user_state()
        self.assertIn("cached-fav-test", third["favorites"])


if __name__ == "__main__":
    unittest.main()
