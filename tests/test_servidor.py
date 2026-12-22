# -*- coding: utf-8 -*-
import gzip
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_DIR = os.path.join(ROOT_DIR, "app")
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import servidor  # noqa: E402
import tools_manager  # noqa: E402
import m3u_catalog  # noqa: E402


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

    def test_10_m3u_vod_parser_and_large_scale(self):
        sample_m3u = (
            "\ufeff#EXTM3U\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/inter.jpg" group-title="Filmes | Ficção Científica",Interestelar (2014) [4K] [DUAL]\n'
            '#EXTVLCOPT:http-user-agent=CustomPlayer/1.0\n'
            '#EXTVLCOPT:http-referrer=https://ref.example.com/\n'
            "https://cdn.example.com/movies/interstellar.mp4\n"
            "\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/matrix.jpg" group-title="Filmes | Ação",Matrix (1999) [1080p] [LEG]\n'
            "https://cdn.example.com/movies/matrix.m3u8|User-Agent=PipeAgent/2.0&Referer=https://pipe.example.com/\n"
            "\n"
            '#EXTINF:-1 group-title="Filmes",Arquivo Local Invalido\n'
            "file:///C:/videos/local.mp4\n"
            "\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/loki.jpg" group-title="Séries | Marvel",Loki S01E01 - Glorioso Propósito\n'
            "https://cdn.example.com/series/loki_s01e01.mp4\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/loki.jpg" group-title="Séries | Marvel",Loki 1x02 - A Variante\n'
            "https://cdn.example.com/series/loki_s01e02.mp4\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/loki.jpg" group-title="Séries | Marvel",Loki Temporada 2 Episódio 1\n'
            "https://cdn.example.com/series/loki_s02e01.mkv\n"
        )
        parsed = m3u_catalog.parse_m3u_vod(sample_m3u, playlist_id="pl_test", playlist_name="Teste VOD")
        self.assertEqual(parsed["movieCount"], 2)
        self.assertEqual(parsed["seriesCount"], 1)
        self.assertEqual(parsed["episodeCount"], 3)
        self.assertEqual(parsed["skippedCount"], 1)

        m1, m2 = parsed["movies"]
        self.assertEqual(m1["title"], "Interestelar")
        self.assertEqual(m1["year"], 2014)
        self.assertEqual(m1["resolution"], "4K")
        self.assertEqual(m1["audio"], "DUAL")
        self.assertEqual(m1["format"], "MP4")
        self.assertEqual(m1["userAgent"], "CustomPlayer/1.0")
        self.assertEqual(m1["referer"], "https://ref.example.com/")
        self.assertIn("Ficção Científica", m1["genres"])
        self.assertTrue(m1["isM3u"])

        self.assertEqual(m2["title"], "Matrix")
        self.assertEqual(m2["format"], "HLS")
        self.assertEqual(m2["userAgent"], "PipeAgent/2.0")
        self.assertEqual(m2["referer"], "https://pipe.example.com/")

        s1 = parsed["series"][0]
        self.assertEqual(s1["title"], "Loki")
        self.assertEqual(s1["totalSeasons"], 2)
        self.assertEqual(s1["totalEpisodes"], 3)
        self.assertEqual(s1["seasons"][0]["seasonNumber"], 1)
        self.assertEqual([e["episodeNumber"] for e in s1["seasons"][0]["episodes"]], [1, 2])
        self.assertEqual(s1["seasons"][1]["seasonNumber"], 2)

        # Escala: 2.000 filmes + 500 episódios de séries
        lines = ["#EXTM3U"]
        for i in range(2000):
            lines.append(f'#EXTINF:-1 group-title="Filmes | Ação",Filme Teste {i} ({2000 + (i % 25)}) [1080p]')
            lines.append(f"https://cdn.example.com/vod/m_{i}.mp4")
        for s_idx in range(100):
            for ep_idx in range(1, 6):
                lines.append(f'#EXTINF:-1 group-title="Séries",Serie {s_idx} S01E{ep_idx:02d}')
                lines.append(f"https://cdn.example.com/vod/s_{s_idx}_e_{ep_idx}.mp4")

        t0 = time.monotonic()
        big_parsed = m3u_catalog.parse_m3u_vod("\n".join(lines), playlist_id="pl_big", playlist_name="Grande")
        elapsed = time.monotonic() - t0
        self.assertEqual(big_parsed["movieCount"], 2000)
        self.assertEqual(big_parsed["seriesCount"], 100)
        self.assertEqual(big_parsed["episodeCount"], 500)
        self.assertLess(elapsed, 2.0)

    def test_11_m3u_vod_api_catalog_merge_ssrf_and_static_protection(self):
        # Garante catalog.json base limpo
        with open(os.path.join(self.data_dir, "catalog.json"), "w", encoding="utf-8") as f:
            json.dump({"catalog": [], "movies": [], "series": []}, f)
        servidor.invalidate_catalog_cache()

        # 1. SSRF via URL em /api/m3u/import deve ser bloqueado (403)
        for bad_url in ("http://127.0.0.1:8000/secret.m3u8", "file:///C:/Windows/win.ini"):
            st, _, data = self.request("POST", "/api/m3u/import", body={"name": "SSRF", "url": bad_url})
            self.assertEqual(st, 403, f"Esperado 403 para {bad_url}, obteve {st}")

        # 2. M3U sem URLs válidas -> 400
        st, _, data = self.request("POST", "/api/m3u/import", body={"name": "Vazia", "content": "#EXTM3U\n#EXTINF:-1,Nada\nfile:///x.mp4\n"})
        self.assertEqual(st, 400)

        # 3. Importação de lista válida via conteúdo JSON e via streaming raw (/api/m3u/import_file)
        m3u_text = (
            "#EXTM3U\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/a.jpg" group-title="FILMES | Drama",Filme M3U Teste (2022) [1080p]\n'
            "https://cdn.example.com/filme_teste.mp4\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/b.jpg" group-title="FILMES | Legendados",Outro Filme [4K]\n'
            "https://cdn.example.com/outro_filme.mp4\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/s.jpg" group-title="SÉRIES | NETFLIX",Show M3U Teste S01E01\n'
            "https://cdn.example.com/show_s01e01.m3u8\n"
            '#EXTINF:-1 tvg-logo="https://img.example.com/s.jpg" group-title="SÉRIES | NETFLIX",Show M3U Teste S01E02\n'
            "https://cdn.example.com/show_s01e02.m3u8\n"
        )
        st, _, resp_bytes = self.request("POST", "/api/m3u/import", body={"name": "Lista Pessoal", "content": m3u_text})
        self.assertEqual(st, 200)
        res_json = json.loads(resp_bytes)
        self.assertEqual(res_json["status"], "ok")
        self.assertEqual(res_json["counts"]["movieCount"], 2)
        self.assertEqual(res_json["counts"]["seriesCount"], 1)
        self.assertEqual(res_json["counts"]["episodeCount"], 2)
        pl_id = res_json["playlist"]["id"]

        # 3.1 Upload streaming raw via /api/m3u/import_file
        raw_m3u = (
            "#EXTM3U\n"
            '#EXTINF:-1 group-title="FILMES | Ação",Stream Raw (2025) [4K]\n'
            "https://cdn.example.com/raw_movie.mp4\n"
        )
        st_raw, _, raw_bytes = self.request(
            "POST",
            "/api/m3u/import_file?name=Lista%20Raw",
            body=raw_m3u,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(st_raw, 200)
        raw_json = json.loads(raw_bytes)
        self.assertEqual(raw_json["counts"]["movieCount"], 1)
        pl_raw_id = raw_json["playlist"]["id"]

        # 4. Banco SQLite m3u_vod.db NÃO pode ser exposto via rota estática
        st_static, _, _ = self.request("GET", "/app/data/m3u_vod.db")
        self.assertEqual(st_static, 403)

        # 5. GET /api/m3u/playlists retorna resumo sem vazar URL completa
        st_list, _, list_bytes = self.request("GET", "/api/m3u/playlists")
        self.assertEqual(st_list, 200)
        list_json = json.loads(list_bytes)
        self.assertEqual(len(list_json["playlists"]), 2)
        self.assertNotIn("sourceUrl", list_json["playlists"][0])

        # 6. GET /api/filmes permanece leve e traz m3uStats
        st_cat, hdrs_cat, cat_bytes = self.request("GET", "/api/filmes", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(st_cat, 200)
        hdrs_cat_low = {k.lower(): v for k, v in hdrs_cat.items()}
        if hdrs_cat_low.get("content-encoding") == "gzip":
            cat_bytes = gzip.decompress(cat_bytes)
        cat_json = json.loads(cat_bytes)
        self.assertEqual(len(cat_json["movies"]), 0)
        self.assertEqual(cat_json["m3uStats"]["movieCount"], 3)
        self.assertEqual(cat_json["m3uStats"]["seriesCount"], 1)

        # 7. Browse paginado SQLite, grupos, home e lazy-load de série com episódios
        st_br, _, br_bytes = self.request("GET", "/api/m3u/browse?type=movie&page=1&limit=2&q=Filme")
        self.assertEqual(st_br, 200)
        br_json = json.loads(br_bytes)
        self.assertEqual(br_json["total"], 3)
        self.assertEqual(len(br_json["items"]), 2)
        self.assertTrue(br_json["hasMore"])

        st_br2, _, br2_bytes = self.request("GET", "/api/m3u/browse?type=movie&page=1&limit=10&q=Outro")
        self.assertEqual(st_br2, 200)
        self.assertEqual(json.loads(br2_bytes)["total"], 1)

        st_all, _, all_bytes = self.request("GET", "/api/m3u/browse?type=all&page=1&limit=10&q=Show")
        self.assertEqual(st_all, 200)
        all_json = json.loads(all_bytes)
        self.assertEqual(all_json["total"], 1)
        ser_card = all_json["items"][0]
        self.assertEqual(ser_card["type"], "series")
        self.assertFalse(ser_card["episodesLoaded"])
        self.assertEqual(ser_card["seasons"], [])

        st_item, _, item_bytes = self.request("GET", f"/api/m3u/item?id={ser_card['id']}")
        self.assertEqual(st_item, 200)
        item_json = json.loads(item_bytes)["item"]
        self.assertTrue(item_json["episodesLoaded"])
        self.assertEqual(len(item_json["seasons"]), 1)
        self.assertEqual(len(item_json["seasons"][0]["episodes"]), 2)

        st_grp, _, grp_bytes = self.request("GET", "/api/m3u/groups?type=movie")
        self.assertEqual(st_grp, 200)
        grp_json = json.loads(grp_bytes)["groups"]
        self.assertTrue(any(g["label"] == "Legendados" for g in grp_json))

        st_home, _, home_bytes = self.request("GET", "/api/m3u/home")
        self.assertEqual(st_home, 200)
        home_json = json.loads(home_bytes)
        self.assertEqual(home_json["totals"]["movieCount"], 3)

        # 8. Remoção das listas atualiza imediatamente browse e /api/filmes
        st_del, _, del_bytes = self.request("POST", "/api/m3u/delete", body={"id": pl_id})
        self.assertEqual(st_del, 200)
        self.assertEqual(json.loads(del_bytes)["removed"], 1)
        st_del2, _, _ = self.request("POST", "/api/m3u/delete", body={"id": pl_raw_id})
        self.assertEqual(st_del2, 200)

        st_cat2, _, cat_bytes2 = self.request("GET", "/api/filmes")
        self.assertEqual(st_cat2, 200)
        cat_json2 = json.loads(cat_bytes2)
        self.assertEqual(cat_json2["m3uStats"]["movieCount"], 0)
        self.assertEqual(cat_json2["m3uStats"]["seriesCount"], 0)

    def test_12_live_proxy_forwards_vod_range_headers(self):
        class FakeResp(io.BytesIO):
            def __init__(self, payload, status=206, headers=None, url="https://cdn.example.com/movie.mp4"):
                super().__init__(payload)
                self.status = status
                self.headers = headers or {}
                self._url = url

            def geturl(self):
                return self._url

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        class FakeOpener:
            def open(self, req, timeout=20):
                return FakeResp(
                    b"0123456789",
                    status=206,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Range": "bytes 0-9/100",
                        "Accept-Ranges": "bytes",
                        "Content-Length": "10",
                    },
                )

        with mock.patch.object(servidor, "is_safe_url", return_value=(True, "", 200)), \
             mock.patch.object(servidor.urllib.request, "build_opener", return_value=FakeOpener()):
            st, hdrs, body = self.request(
                "GET",
                "/api/live_proxy?url=" + urllib.parse.quote("https://cdn.example.com/movie.mp4", safe=""),
                headers={"Range": "bytes=0-9"},
            )
            hdrs_low = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(st, 206)
            self.assertEqual(body, b"0123456789")
            self.assertEqual(hdrs_low.get("content-range"), "bytes 0-9/100")
            self.assertEqual(hdrs_low.get("accept-ranges"), "bytes")
            self.assertEqual(hdrs_low.get("content-type"), "video/mp4")

    def test_13_m3u_fts5_search_and_resolve_endpoint(self):
        # 1. FTS5 accent-insensitive search + cache invalidation on delete
        m3u_fts = (
            "#EXTM3U\n"
            '#EXTINF:-1 group-title="FILMES | Ação",Missão Impossível [1080p]\n'
            "https://cdn.example.com/acao1.mp4\n"
            '#EXTINF:-1 group-title="FILMES | Ficção Científica",Duna Parte Dois (2024) [4K]\n'
            "https://cdn.example.com/ficcao1.mp4\n"
        )
        st, _, resp_bytes = self.request("POST", "/api/m3u/import", body={"name": "FTS Teste", "content": m3u_fts})
        self.assertEqual(st, 200)
        pl_id = json.loads(resp_bytes)["playlist"]["id"]

        st_a, _, b_a = self.request("GET", "/api/m3u/browse?type=movie&page=1&limit=10&q=acao")
        self.assertEqual(st_a, 200)
        j_a = json.loads(b_a)
        self.assertEqual(j_a["total"], 1)
        self.assertEqual(j_a["items"][0]["title"], "Missão Impossível")

        st_f, _, b_f = self.request("GET", "/api/m3u/browse?type=movie&page=1&limit=10&q=ficcao")
        self.assertEqual(st_f, 200)
        j_f = json.loads(b_f)
        self.assertEqual(j_f["total"], 1)
        self.assertEqual(j_f["items"][0]["title"], "Duna Parte Dois")

        # Remover lista deve limpar o cache de consultas imediatamente
        st_d, _, _ = self.request("POST", "/api/m3u/delete", body={"id": pl_id})
        self.assertEqual(st_d, 200)
        st_a2, _, b_a2 = self.request("GET", "/api/m3u/browse?type=movie&page=1&limit=10&q=acao")
        self.assertEqual(st_a2, 200)
        self.assertEqual(json.loads(b_a2)["total"], 0)

        # 2. SSRF bloqueado em /api/m3u/resolve
        st_ssrf, _, _ = self.request(
            "GET",
            "/api/m3u/resolve?url=" + urllib.parse.quote("http://127.0.0.1:8000/secret.mp4", safe=""),
        )
        self.assertEqual(st_ssrf, 403)

        # 3. Resolve com redirect + CORS + HEVC + cache hit na 2ª chamada
        class FakeVodResp(io.BytesIO):
            def __init__(self):
                super().__init__(b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00moovhvc1")
                self.status = 206
                self.headers = {
                    "Content-Type": "video/mp4",
                    "Access-Control-Allow-Origin": "*",
                    "Accept-Ranges": "bytes",
                }

            def geturl(self):
                return "https://worker.example.net/stream/4k.mp4"

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        call_count = {"n": 0}

        class FakeVodOpener:
            def open(self, req, timeout=12):
                call_count["n"] += 1
                return FakeVodResp()

        servidor.clear_runtime_caches()
        target_vod = "https://origin.example.com/movie/123.mp4"
        with mock.patch.object(servidor, "is_safe_url", return_value=(True, "", 200)), \
             mock.patch.object(servidor.urllib.request, "build_opener", return_value=FakeVodOpener()):
            st_r1, _, b_r1 = self.request("GET", "/api/m3u/resolve?url=" + urllib.parse.quote(target_vod, safe=""))
            self.assertEqual(st_r1, 200)
            j_r1 = json.loads(b_r1)
            self.assertEqual(j_r1["status"], "ok")
            self.assertEqual(j_r1["finalUrl"], "https://worker.example.net/stream/4k.mp4")
            self.assertTrue(j_r1["corsAllowed"])
            self.assertTrue(j_r1["isHevc"])
            self.assertFalse(j_r1["cached"])
            self.assertEqual(call_count["n"], 1)

            # 2ª chamada vem do cache sem abrir conexão externa novamente
            st_r2, _, b_r2 = self.request("GET", "/api/m3u/resolve?url=" + urllib.parse.quote(target_vod, safe=""))
            self.assertEqual(st_r2, 200)
            j_r2 = json.loads(b_r2)
            self.assertTrue(j_r2["cached"])
            self.assertEqual(call_count["n"], 1)

        # 4. Erro HTTP 404 na origem retorna 404 estruturado em JSON
        class Fake404Opener:
            def open(self, req, timeout=12):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        servidor.clear_runtime_caches()
        with mock.patch.object(servidor, "is_safe_url", return_value=(True, "", 200)), \
             mock.patch.object(servidor.urllib.request, "build_opener", return_value=Fake404Opener()):
            st_404, _, b_404 = self.request(
                "GET",
                "/api/m3u/resolve?url=" + urllib.parse.quote("https://origin.example.com/missing.mp4", safe=""),
            )
            self.assertEqual(st_404, 404)
            j_404 = json.loads(b_404)
            self.assertEqual(j_404["status"], "error")
            self.assertEqual(j_404["httpStatus"], 404)

    def test_14_m3u_codec_detection_and_stream_ffmpeg_handling(self):
        # 1. /api/m3u/resolve detecta Dolby Vision (dvh1) e MP4 non-faststart (ftyp+mdat sem moov)
        class FakeCodecOpener:
            def __init__(self, body):
                self._body = body

            def open(self, req, timeout=12):
                body_bytes = self._body

                class FakeResp:
                    status = 206
                    headers = {
                        "Content-Type": "video/mp4",
                        "Access-Control-Allow-Origin": "*",
                        "Accept-Ranges": "bytes",
                    }

                    def geturl(self):
                        return "https://cdn.example.net/stream.mp4"

                    def read(self, n=-1):
                        return body_bytes

                    def __enter__(self):
                        return self

                    def __exit__(self, *args):
                        return False

                return FakeResp()

        servidor.clear_runtime_caches()
        dv_url = "https://origin.example.com/dv_movie.mp4"
        with mock.patch.object(servidor, "is_safe_url", return_value=(True, "", 200)), \
             mock.patch.object(servidor.urllib.request, "build_opener", return_value=FakeCodecOpener(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00moovdvh1")):
            st_dv, _, b_dv = self.request("GET", "/api/m3u/resolve?url=" + urllib.parse.quote(dv_url, safe=""))
            self.assertEqual(st_dv, 200)
            j_dv = json.loads(b_dv)
            self.assertTrue(j_dv["isHevc"])
            self.assertTrue(j_dv["needsTranscode"])
            self.assertTrue(j_dv["faststart"])

        nfs_url = "https://origin.example.com/non_faststart.mp4"
        with mock.patch.object(servidor, "is_safe_url", return_value=(True, "", 200)), \
             mock.patch.object(servidor.urllib.request, "build_opener", return_value=FakeCodecOpener(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mdat012345")):
            st_nfs, _, b_nfs = self.request("GET", "/api/m3u/resolve?url=" + urllib.parse.quote(nfs_url, safe=""))
            self.assertEqual(st_nfs, 200)
            j_nfs = json.loads(b_nfs)
            self.assertFalse(j_nfs["isHevc"])
            self.assertFalse(j_nfs["needsTranscode"])
            self.assertFalse(j_nfs["faststart"])

        # Helpers para mockar subprocess.Popen em /api/stream
        class FakeProc:
            def __init__(self, out_bytes, err_bytes=b""):
                self.stdout = io.BytesIO(out_bytes)
                self.stderr = io.BytesIO(err_bytes)

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        stream_target = "https://cdn.example.net/video_4k.mp4"

        # 2. FFmpeg sem dados de saída retorna HTTP 502 (em vez de 200 vazio)
        with mock.patch.object(servidor, "is_safe_url", return_value=(True, "", 200)), \
             mock.patch.object(servidor, "get_ffmpeg_bin", return_value="ffmpeg"), \
             mock.patch.object(servidor, "get_best_h264_encoder_args", return_value=("libx264", list(servidor._LIBX264_ARGS))), \
             mock.patch.object(servidor.subprocess, "Popen", return_value=FakeProc(b"", b"Invalid data found when processing input")):
            st_fail, _, b_fail = self.request(
                "GET",
                "/api/stream?url=" + urllib.parse.quote(stream_target, safe="") + "&transcode=1&ss=0",
            )
            self.assertEqual(st_fail, 502)
            self.assertIn("Invalid data found", b_fail.decode("utf-8", errors="ignore"))

        # 3. /api/stream com transcode=1&ss=0 omite -ss, envia -user_agent e -reconnect, e retorna 200 com bytes
        captured_cmds = []

        def fake_popen_ok(cmd, **kwargs):
            captured_cmds.append(cmd)
            return FakeProc(b"ftypmp4_frag_data", b"")

        with mock.patch.object(servidor, "is_safe_url", return_value=(True, "", 200)), \
             mock.patch.object(servidor, "get_ffmpeg_bin", return_value="ffmpeg"), \
             mock.patch.object(servidor, "get_best_h264_encoder_args", return_value=("libx264", list(servidor._LIBX264_ARGS))), \
             mock.patch.object(servidor.subprocess, "Popen", side_effect=fake_popen_ok):
            st_ok, _, b_ok = self.request(
                "GET",
                "/api/stream?url=" + urllib.parse.quote(stream_target, safe="") + "&transcode=1&ss=0&ref=" + urllib.parse.quote("https://player.example.com/", safe=""),
            )
            self.assertEqual(st_ok, 200)
            self.assertEqual(b_ok, b"ftypmp4_frag_data")
            self.assertEqual(len(captured_cmds), 1)
            cmd_used = captured_cmds[0]
            self.assertNotIn("-ss", cmd_used)
            self.assertIn("-user_agent", cmd_used)
            self.assertIn("-reconnect", cmd_used)
            self.assertIn("-headers", cmd_used)
            self.assertIn("libx264", cmd_used)

        # 4. Fallback automático de encoder GPU -> libx264 quando o encoder HW não produz bytes
        fallback_cmds = []

        def fake_popen_fallback(cmd, **kwargs):
            fallback_cmds.append(cmd)
            if len(fallback_cmds) == 1:
                return FakeProc(b"", b"h264_amf init failed")
            return FakeProc(b"cpu_x264_fallback_ok", b"")

        with mock.patch.object(servidor, "is_safe_url", return_value=(True, "", 200)), \
             mock.patch.object(servidor, "get_ffmpeg_bin", return_value="ffmpeg"), \
             mock.patch.object(servidor, "get_best_h264_encoder_args", return_value=("h264_amf", ["-c:v", "h264_amf", "-pix_fmt", "yuv420p"])), \
             mock.patch.object(servidor.subprocess, "Popen", side_effect=fake_popen_fallback):
            st_fb, _, b_fb = self.request(
                "GET",
                "/api/stream?url=" + urllib.parse.quote(stream_target, safe="") + "&transcode=1&ss=15",
            )
            self.assertEqual(st_fb, 200)
            self.assertEqual(b_fb, b"cpu_x264_fallback_ok")
            self.assertEqual(len(fallback_cmds), 2)
            self.assertIn("h264_amf", fallback_cmds[0])
            self.assertIn("-ss", fallback_cmds[0])
            self.assertIn("libx264", fallback_cmds[1])


if __name__ == "__main__":
    unittest.main()
