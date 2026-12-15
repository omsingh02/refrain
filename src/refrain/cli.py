"""CLI and Wayland GTK layer-shell entry point for refrain."""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import threading
import time
from types import SimpleNamespace

from . import __version__
from .engine import LyricsEngine, get_cached_lrc
from .mpris import MediaStream, current_state
from .tracker import Tracker

THEME_JSON = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "theme", "colors.json")
FRAME_MS = 16


def run_lookup(args: argparse.Namespace) -> int:
    artist, title, album, duration = args.artist, args.title, args.album, args.duration
    if args.current:
        state = current_state()
        if not state.get("active") or not state.get("title"):
            print("refrain: nothing is playing", file=sys.stderr)
            return 1
        artist = state.get("artist", "")
        title = state["title"]
        album = state.get("album", "")
        duration = state.get("length_us", 0) / 1_000_000
    if not title:
        print("refrain: a track title is needed", file=sys.stderr)
        return 2

    engine = LyricsEngine(offset=args.offset, allow_netease=not args.no_netease)
    found = engine.load(artist, title, album, duration)
    if not found:
        if args.json:
            print(json.dumps({"artist": artist, "title": title, "source": None, "is_synced": False, "lines": []}))
            return 0
        print(f"refrain: no synced lyrics found for {artist} - {title}", file=sys.stderr)
        return 1

    if args.raw:
        print(get_cached_lrc(artist, title)[0] or "")
    elif args.time >= 0.0:
        idx = engine.index_for_time(args.time)
        print(json.dumps({"index": idx, "line": engine.line_at_index(idx)}))
    elif args.json:
        print(
            json.dumps(
                {"artist": artist, "title": title, "source": engine.source, "is_synced": True, "lines": engine.lines},
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print(f"# {artist} - {title} ({engine.source})")
        for item in engine.lines:
            print(f"[{int(item['time'] // 60):02d}:{item['time'] % 60:05.2f}] {item['text']}")
    return 0


def run_card(args: argparse.Namespace) -> int:
    try:
        import cairo
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import Gdk, Gio, GLib, Gtk, GtkLayerShell
    except (ImportError, ValueError) as exc:
        print(
            f"refrain: Wayland GUI dependencies missing ({exc}). Install GTK3, PyGObject, pycairo, and gtk-layer-shell.",
            file=sys.stderr,
        )
        return 2

    if not GtkLayerShell.is_supported():
        print("refrain: gtk-layer-shell is unsupported on this compositor/session", file=sys.stderr)
        return 2

    from . import render

    edges = {
        "bottom-right": (GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.RIGHT),
        "bottom-left": (GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.LEFT),
        "top-right": (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.RIGHT),
        "top-left": (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.LEFT),
    }
    anchor_v, anchor_h = edges[args.position]

    class Card(Gtk.Window):
        def __init__(self) -> None:
            super().__init__(type=Gtk.WindowType.TOPLEVEL)
            self.tracker = Tracker(offset=args.offset, allow_netease=not args.no_netease)
            self.accent = (0.96, 0.73, 0.58)
            self.master_alpha = self.target_alpha = 0.0
            self.transition = 1.0
            self.animating = False
            self.last_frame = time.monotonic()
            self.wake = None
            self.theme_mtime = 0.0
            self.reload_accent()

            GtkLayerShell.init_for_window(self)
            GtkLayerShell.set_namespace(self, "refrain")
            GtkLayerShell.set_layer(self, GtkLayerShell.Layer.BOTTOM)
            GtkLayerShell.set_exclusive_zone(self, -1)
            GtkLayerShell.set_keyboard_mode(self, GtkLayerShell.KeyboardMode.NONE)
            for edge in (
                GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.RIGHT,
                GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.LEFT,
            ):
                GtkLayerShell.set_anchor(self, edge, edge in (anchor_v, anchor_h))
            GtkLayerShell.set_margin(self, anchor_v, args.margin_y)
            GtkLayerShell.set_margin(self, anchor_h, args.margin_x)
            self.set_size_request(*render.SURFACE)
            visual = Gdk.Screen.get_default().get_rgba_visual()
            if visual:
                self.set_visual(visual)
            self.set_app_paintable(True)
            self.connect("realize", lambda w: w.get_window().input_shape_combine_region(cairo.Region(), 0, 0))
            self.connect("draw", self.on_draw)

            self.theme_monitor = None
            if os.path.exists(THEME_JSON):
                self.theme_monitor = Gio.File.new_for_path(THEME_JSON).monitor_file(Gio.FileMonitorFlags.NONE, None)
                self.theme_monitor.connect("changed", lambda *_: self.reload_accent())

            self.stream = MediaStream(self.on_state)
            self.stream.start()

        def reload_accent(self) -> None:
            try:
                mtime = os.stat(THEME_JSON).st_mtime
                if mtime == self.theme_mtime:
                    return
                self.theme_mtime = mtime
                with open(THEME_JSON, encoding="utf-8") as f:
                    data = json.load(f)
                hex_c = data.get("special", {}).get("primary") or data.get("colors", {}).get("color2") or "#F5BA94"
                self.accent = render.hex_to_rgb(hex_c)
                self.queue_draw()
            except OSError:
                pass
            except ValueError as e:
                print(f"refrain: invalid theme json: {e}", file=sys.stderr)

        def on_state(self, state: dict) -> None:
            load, moved = self.tracker.on_state(state, time.time())
            if load:
                self.start_load(*load)
            self.settle(moved)

        def start_load(self, generation: int, artist: str, title: str, album: str, duration: float) -> None:
            def worker() -> None:
                engine = LyricsEngine(offset=args.offset, allow_netease=not args.no_netease)
                found = engine.load(artist, title, album, duration)
                GLib.idle_add(self.on_loaded, generation, engine, found)

            threading.Thread(target=worker, daemon=True).start()

        def on_loaded(self, generation: int, engine: LyricsEngine, found: bool) -> bool:
            taken, moved = self.tracker.on_loaded(generation, engine, found, time.time())
            if taken:
                self.settle(moved, jump=True)
            return False

        def settle(self, moved: str | None, jump: bool = False) -> None:
            if self.target_alpha != self.tracker.target_alpha:
                self.target_alpha = self.tracker.target_alpha
                self.start_animation()
            if moved == "step" and not jump:
                self.transition = 0.0
                self.start_animation()
            elif moved:
                self.transition = 1.0
            self.queue_draw()
            self.schedule_wake()

        def schedule_wake(self) -> None:
            if self.wake:
                GLib.source_remove(self.wake)
                self.wake = None
            due = self.tracker.next_wake(time.time())
            if due:
                self.wake = GLib.timeout_add(int(due * 1000) + 1, self.on_wake)

        def on_wake(self) -> bool:
            self.wake = None
            moved = self.tracker.refresh(time.time())
            if moved == "step":
                self.transition = 0.0
                self.start_animation()
            elif moved:
                self.transition = 1.0
            self.queue_draw()
            self.schedule_wake()
            return False

        def start_animation(self) -> None:
            if not self.animating:
                self.animating = True
                self.last_frame = time.monotonic()
                GLib.timeout_add(FRAME_MS, self.on_frame)

        def on_frame(self) -> bool:
            now = time.monotonic()
            dt = max(0.001, min(0.05, now - self.last_frame))
            self.last_frame = now
            self.master_alpha += (self.target_alpha - self.master_alpha) * (1.0 - math.exp(-8.0 * dt))
            if self.transition < 1.0:
                remaining = 1.0 - self.transition
                self.transition += remaining * (1.0 - math.exp(-14.0 * dt))
                if remaining < 0.004:
                    self.transition = 1.0
            self.queue_draw()
            if abs(self.target_alpha - self.master_alpha) < 0.005 and self.transition >= 1.0:
                self.master_alpha, self.transition, self.animating = self.target_alpha, 1.0, False
                return False
            return True

        def on_draw(self, _widget, cr) -> bool:
            t = self.tracker
            render.draw(
                cr,
                SimpleNamespace(
                    master_alpha=self.master_alpha,
                    transition=self.transition,
                    accent=self.accent,
                    font_family=args.font,
                    phase=t.phase,
                    lines=t.engine.lines,
                    active=t.active,
                    previous=t.previous,
                    artist=t.artist,
                    title=t.title,
                ),
            )
            return False

    for sig in (signal.SIGINT, signal.SIGTERM):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, lambda *_: (Gtk.main_quit(), False)[1])
    Card().show_all()
    Gtk.main()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="refrain",
        description="Time-synced Wayland layer-shell lyrics HUD and CLI lookup",
    )
    parser.add_argument("artist", nargs="?", default="", help="Artist name (CLI lookup mode)")
    parser.add_argument("title", nargs="?", default="", help="Track title (CLI lookup mode)")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--album", default="", help="Album name hint")
    parser.add_argument("--duration", type=float, default=0.0, help="Track length in seconds")
    parser.add_argument("--current", action="store_true", help="Look up active MPRIS track")
    parser.add_argument("--json", action="store_true", help="JSON lookup output")
    parser.add_argument("--raw", action="store_true", help="Print raw LRC text")
    parser.add_argument("--time", type=float, default=-1.0, help="Print active line at SECONDS")
    parser.add_argument("--offset", type=float, default=0.0, help="Lyric offset in seconds")
    parser.add_argument("--no-netease", action="store_true", help="Disable NetEase fallback (use lrclib only)")
    parser.add_argument("--font", default="Inter, Noto Sans, sans-serif", help="HUD font family")
    parser.add_argument(
        "--position",
        choices=("bottom-right", "bottom-left", "top-right", "top-left"),
        default="bottom-right",
        help="Layer-shell screen corner",
    )
    parser.add_argument("--margin-x", type=int, default=70, help="Horizontal anchor margin in px")
    parser.add_argument("--margin-y", type=int, default=42, help="Vertical anchor margin in px")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.current or args.json or args.raw or args.time >= 0.0 or args.title:
        return run_lookup(args)
    return run_card(args)
