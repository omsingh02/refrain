"""Line synchronization state machine driven by playback state snapshots."""

from __future__ import annotations

from .engine import LyricsEngine

INACTIVE: dict = {"active": False}
LEAD = 0.25
JUMP = 2
ALPHA = {"Playing": 1.0, "Paused": 0.35}


def position_now(state: dict, now: float) -> int:
    pos = int(state.get("position_us") or 0)
    if state.get("status") == "Playing":
        rate = float(state.get("rate") or 1.0)
        elapsed = max(0.0, now - float(state.get("anchored_at") or now))
        pos += int(elapsed * 1_000_000 * rate)
    length = int(state.get("length_us") or 0)
    return min(pos, length) if length > 0 else pos


class Tracker:
    def __init__(self, offset: float = 0.0, allow_netease: bool = True) -> None:
        self.offset = offset
        self.allow_netease = allow_netease
        self.state = dict(INACTIVE)
        self.track_id = ""
        self.artist = self.title = ""
        self.engine = LyricsEngine(offset=offset, allow_netease=allow_netease)
        self.phase = "idle"
        self.active = -1
        self.previous = -1
        self.generation = 0

    @property
    def status(self) -> str:
        return self.state.get("status", "Stopped") if self.state.get("active") else "Stopped"

    @property
    def playing(self) -> bool:
        return self.status == "Playing"

    @property
    def target_alpha(self) -> float:
        return ALPHA.get(self.status, 0.0)

    def position(self, now: float) -> float:
        return position_now(self.state, now) / 1_000_000 if self.state.get("active") else 0.0

    def on_state(self, state: dict, now: float):
        self.state = state
        if not state.get("active") or not state.get("title"):
            return None, None
        load = None
        if state.get("track_id") != self.track_id:
            self.track_id = state.get("track_id", "")
            self.artist, self.title = state.get("artist", ""), state["title"]
            self.engine = LyricsEngine(offset=self.offset, allow_netease=self.allow_netease)
            self.active = self.previous = -1
            self.phase = "loading"
            self.generation += 1
            load = (
                self.generation,
                self.artist,
                self.title,
                state.get("album", ""),
                state.get("length_us", 0) / 1_000_000,
            )
        return load, self.refresh(now)

    def on_loaded(self, generation: int, engine: LyricsEngine, found: bool, now: float):
        if generation != self.generation:
            return False, None
        self.engine = engine
        self.active = self.previous = -1
        self.phase = "synced" if found and engine.lines else "unsynced"
        return True, self.refresh(now)

    def refresh(self, now: float) -> str | None:
        if not self.engine.lines or self.phase != "synced":
            return None
        idx = self.engine.index_for_time(self.position(now) + LEAD)
        if idx == self.active:
            return None
        far = abs(idx - self.active) > JUMP
        self.previous = idx if far else self.active
        self.active = idx
        return "jump" if far else "step"

    def next_wake(self, now: float) -> float | None:
        if not self.playing or self.phase != "synced" or self.active + 1 >= len(self.engine.lines):
            return None
        due = self.engine.lines[self.active + 1]["time"] - LEAD - self.position(now)
        return max(0.01, due) if due > 0.01 else None
