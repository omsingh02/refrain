from __future__ import annotations

import json
import os
import shutil
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cairo
from gi.repository import GLib

from refrain import cli, mpris, render
from refrain import engine as eng
from refrain.tracker import Tracker

LRC = "[00:01.00] one\n[00:05.50] two\n[00:09.00] three\n[00:13.00] four\n"
LRC_HIT = {"syncedLyrics": LRC, "trackName": "Song", "artistName": "Singer", "duration": 100}


class MockServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.routes: dict = {}
        self.requests: list[str] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        pass

    def do_GET(self) -> None:
        self.server.requests.append(self.path)
        for prefix, answer in sorted(self.server.routes.items(), key=lambda kv: -len(kv[0])):
            if self.path.startswith(prefix):
                status, body = answer
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


class RefrainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="refrain-test-")
        cls.lrclib = MockServer()
        cls.netease = MockServer()
        os.environ["XDG_CACHE_HOME"] = os.path.join(cls.tmp, "cache")
        os.environ["REFRAIN_LRCLIB_URL"] = cls.lrclib.url
        os.environ["REFRAIN_NETEASE_URL"] = cls.netease.url

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self) -> None:
        shutil.rmtree(eng.cache_dir(), ignore_errors=True)
        self.lrclib.routes, self.lrclib.requests = {}, []
        self.netease.routes, self.netease.requests = {}, []

    def test_lookup_caches_and_no_netease_blocks_fallback(self) -> None:
        self.lrclib.routes = {"/api/get": (200, LRC_HIT)}
        e = eng.LyricsEngine()
        self.assertTrue(e.load("Singer", "Song", duration=100))
        self.assertEqual(e.source, "lrclib")
        self.assertEqual(e.line_at_index(e.index_for_time(6.0))["text"], "two")

        self.lrclib.requests.clear()
        e2 = eng.LyricsEngine()
        self.assertTrue(e2.load("Singer", "Song", duration=100))
        self.assertEqual(e2.source, "local")
        self.assertEqual(self.lrclib.requests, [])

        # Noisy browser title rejected without network request
        e3 = eng.LyricsEngine()
        self.assertFalse(e3.load("", "(4) Instagram"))
        self.assertEqual(self.lrclib.requests, [])

        # --no-netease skips NetEase completely
        self.lrclib.routes = {}
        self.netease.routes = {
            "/api/search/get": (200, {"result": {"songs": [{"id": 1, "name": "Other", "artists": [{"name": "A"}], "duration": 100000}]}}),
            "/api/song/lyric": (200, {"lrc": {"lyric": LRC}}),
        }
        e4 = eng.LyricsEngine(allow_netease=False)
        self.assertFalse(e4.load("A", "Other", duration=100))
        self.assertEqual(self.netease.requests, [])

    def test_mpris_browser_filter(self) -> None:
        self.assertIsNone(
            mpris.parse_mpris_snapshot(
                "org.mpris.MediaPlayer2.chromium.instance123",
                "Playing",
                {"xesam:title": "(4) Instagram"},
                0, 1.0, 100.0,
            )
        )
        snap = mpris.parse_mpris_snapshot(
            "org.mpris.MediaPlayer2.chromium.instance123",
            "Playing",
            {"xesam:title": "Song", "xesam:artist": ["Band"], "mpris:length": 120_000_000},
            5_000_000, 1.0, 100.0,
        )
        self.assertIsNotNone(snap)
        self.assertEqual(snap["artist"], "Band")

    def test_tracker_and_render(self) -> None:
        self.lrclib.routes = {"/api/get": (200, LRC_HIT)}
        tr = Tracker()
        state = {
            "active": True, "status": "Playing", "track_id": "t1",
            "artist": "Singer", "title": "Song", "album": "", "length_us": 100_000_000,
            "position_us": 5_000_000, "rate": 1.0, "anchored_at": 1000.0,
        }
        load, _ = tr.on_state(state, 1000.0)
        self.assertIsNotNone(load)
        e = eng.LyricsEngine()
        e.load("Singer", "Song", duration=100)
        taken, moved = tr.on_loaded(load[0], e, True, 1001.0)
        self.assertTrue(taken)
        self.assertEqual(moved, "step")
        self.assertEqual(tr.active, 1)

        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, *render.SURFACE)
        cr = cairo.Context(surf)
        from types import SimpleNamespace
        render.draw(cr, SimpleNamespace(
            master_alpha=1.0, transition=1.0, accent=render.hex_to_rgb("#E8A87C"),
            font_family="Sans", phase=tr.phase, lines=tr.engine.lines,
            active=tr.active, previous=tr.previous, artist="Singer", title="Song",
        ))
        self.assertEqual(cli.main(["Singer", "Song", "--json"]), 0)

    def test_socket_stream(self) -> None:
        sock_path = os.path.join(self.tmp, "media.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)
        got = []

        def server() -> None:
            conn, _ = srv.accept()
            conn.sendall((json.dumps({"active": True, "status": "Paused", "title": "Hi", "track_id": "1"}) + "\n").encode())
            time.sleep(0.05)
            conn.close()
            srv.close()

        threading.Thread(target=server, daemon=True).start()
        loop = GLib.MainLoop()

        def on_state(st: dict) -> None:
            got.append(st)
            if len(got) >= 2:
                loop.quit()

        mpris.MediaStream(on_state, path=sock_path).start()
        GLib.timeout_add(1000, loop.quit)
        loop.run()
        self.assertTrue(got and got[0]["title"] == "Hi")
