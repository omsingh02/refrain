"""Media state client: reads an optional Unix event socket or falls back to D-Bus MPRIS directly."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
import traceback

from .tracker import INACTIVE

MPRIS_PREFIX = "org.mpris.MediaPlayer2."
IGNORE_PLAYERS = ("hark", "Shazam", "playerctld")
BROWSER_NAMES = ("brave", "chromium", "firefox", "chrome")
MUSIC_URL_MARKERS = ("music.youtube", "spotify", "soundcloud", "bandcamp", "tidal")
MUSIC_ART_MARKERS = ("scdn.co", "ytimg.com", "googleusercontent.com")


def default_socket_path() -> str:
    if env := os.environ.get("REFRAIN_MEDIA_SOCKET"):
        return env
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "media", "events.sock")


def is_ignored_player(bus_name: str) -> bool:
    short = bus_name.removeprefix(MPRIS_PREFIX)
    return any(short == p or short.startswith(p + ".") for p in IGNORE_PLAYERS)


def counts_as_music(bus_name: str, title: str, artist: str, album: str, art_url: str, url: str) -> bool:
    if not title:
        return False
    low = bus_name.lower()
    if any(b in low for b in BROWSER_NAMES):
        return bool(artist or album or any(m in url for m in MUSIC_URL_MARKERS) or any(m in art_url for m in MUSIC_ART_MARKERS))
    return True


def _unpack(val):
    return val.unpack() if hasattr(val, "unpack") else val


def parse_mpris_snapshot(bus_name: str, status: str, metadata: dict, position_us: int, rate: float, now: float) -> dict | None:
    if is_ignored_player(bus_name) or status not in ("Playing", "Paused"):
        return None
    title = str(_unpack(metadata.get("xesam:title")) or "").strip()
    artists_raw = _unpack(metadata.get("xesam:artist"))
    if isinstance(artists_raw, (list, tuple)):
        artist = ", ".join(str(a).strip() for a in artists_raw if str(a).strip())
    else:
        artist = str(artists_raw or "").strip()
    album = str(_unpack(metadata.get("xesam:album")) or "").strip()
    art_url = str(_unpack(metadata.get("mpris:artUrl")) or "").strip()
    url = str(_unpack(metadata.get("xesam:url")) or "").strip()
    length_us = int(_unpack(metadata.get("mpris:length")) or 0)
    if not counts_as_music(bus_name, title, artist, album, art_url, url):
        return None
    track_id = f"{artist} - {title} ({length_us})"
    return {
        "active": True,
        "player": bus_name,
        "status": status,
        "title": title,
        "artist": artist,
        "album": album,
        "length_us": length_us,
        "position_us": max(0, int(position_us)),
        "rate": rate if rate > 0 else 1.0,
        "anchored_at": now,
        "track_id": track_id,
    }


def _read_socket_once(sock_path: str, timeout: float = 1.0) -> dict | None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(sock_path)
            buf = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if b"\n" in buf:
                    line = buf.split(b"\n", 1)[0]
                    return json.loads(line)
    except (OSError, ValueError):
        return None
    return None


def _query_mpris_bus(bus) -> dict:
    from gi.repository import Gio, GLib

    res = bus.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
        "ListNames", None, GLib.VariantType.new("(as)"), Gio.DBusCallFlags.NONE, 1000, None,
    )
    names = [n for n in res.unpack()[0] if n.startswith(MPRIS_PREFIX)]
    candidates: list[dict] = []
    now = time.time()
    for name in names:
        try:
            props = bus.call_sync(
                name, "/org/mpris/MediaPlayer2", "org.freedesktop.DBus.Properties",
                "GetAll", GLib.Variant("(s)", ("org.mpris.MediaPlayer2.Player",)),
                GLib.VariantType.new("(a{sv})"), Gio.DBusCallFlags.NONE, 800, None,
            ).unpack()[0]
        except GLib.Error as err:
            print(f"refrain: mpris read {name}: {err}", file=sys.stderr)
            continue
        snap = parse_mpris_snapshot(
            name,
            str(props.get("PlaybackStatus") or "Stopped"),
            props.get("Metadata") or {},
            int(props.get("Position") or 0),
            float(props.get("Rate") or 1.0),
            now,
        )
        if snap:
            candidates.append(snap)
    for snap in candidates:
        if snap["status"] == "Playing":
            return snap
    return candidates[0] if candidates else dict(INACTIVE)


def current_state(sock_path: str | None = None) -> dict:
    path = sock_path or default_socket_path()
    if os.path.exists(path):
        snap = _read_socket_once(path)
        if snap is not None:
            return snap
    try:
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        return _query_mpris_bus(bus)
    except (ImportError, GLib.Error):
        return dict(INACTIVE)


class MediaStream:
    """Connects to an event socket if available; otherwise subscribes to MPRIS D-Bus signals."""

    def __init__(self, on_state, path: str | None = None, retry_seconds: int = 2) -> None:
        self.on_state = on_state
        self.path = path or default_socket_path()
        self.retry_seconds = retry_seconds
        self.sock: socket.socket | None = None
        self.buffer = b""
        self._bus = None
        self._subs: list[int] = []

    def start(self) -> None:
        if os.path.exists(self.path):
            self._connect_socket()
        else:
            self._start_dbus()

    def _deliver(self, state: dict) -> None:
        try:
            self.on_state(state)
        except Exception:  # noqa: BLE001 - GLib drops watches on uncaught callback exceptions
            traceback.print_exc()

    def _connect_socket(self) -> None:
        from gi.repository import GLib

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(self.path)
        except OSError:
            sock.close()
            self._start_dbus()
            return
        sock.setblocking(False)
        self.sock, self.buffer = sock, b""
        GLib.io_add_watch(sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self._readable)

    def _retry_socket(self) -> bool:
        if os.path.exists(self.path):
            self._connect_socket()
        else:
            self._start_dbus()
        return False

    def _readable(self, _fd, _condition) -> bool:
        from gi.repository import GLib

        assert self.sock is not None
        try:
            chunk = self.sock.recv(65536)
        except BlockingIOError:
            return True
        except OSError:
            chunk = b""
        if not chunk:
            self.sock.close()
            self.sock = None
            self._deliver(dict(INACTIVE))
            GLib.timeout_add_seconds(self.retry_seconds, self._retry_socket)
            return False
        self.buffer += chunk
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            if line.strip():
                try:
                    self._deliver(json.loads(line))
                except ValueError as e:
                    print(f"refrain: invalid daemon JSON: {e}", file=sys.stderr, flush=True)
        return True

    def _start_dbus(self) -> None:
        from gi.repository import Gio, GLib

        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as e:
            print(f"refrain: session D-Bus unavailable ({e}); retrying", file=sys.stderr, flush=True)
            GLib.timeout_add_seconds(self.retry_seconds, self._retry_dbus)
            return

        def on_signal(*_args):
            if self._bus is not None:
                self._deliver(_query_mpris_bus(self._bus))

        self._subs.append(
            self._bus.signal_subscribe(
                None, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                "/org/mpris/MediaPlayer2", None, Gio.DBusSignalFlags.NONE, on_signal,
            )
        )
        self._subs.append(
            self._bus.signal_subscribe(
                None, "org.mpris.MediaPlayer2.Player", "Seeked",
                "/org/mpris/MediaPlayer2", None, Gio.DBusSignalFlags.NONE, on_signal,
            )
        )
        self._subs.append(
            self._bus.signal_subscribe(
                "org.freedesktop.DBus", "org.freedesktop.DBus", "NameOwnerChanged",
                "/org/freedesktop/DBus", None, Gio.DBusSignalFlags.NONE, on_signal,
            )
        )
        self._deliver(_query_mpris_bus(self._bus))

    def _retry_dbus(self) -> bool:
        self._start_dbus()
        return False
