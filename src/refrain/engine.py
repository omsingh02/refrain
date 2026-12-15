"""Time-synced lyrics lookup: local cache, lrclib.net, and optional NetEase fallback."""

from __future__ import annotations

import bisect
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = "refrain/0.1.0 (https://github.com/omsingh02/refrain)"
NETEASE_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"
MAX_BODY = 2_000_000
DURATION_SLACK = 5.0

CREDIT_LINE = re.compile(r"^(作词|作曲|编曲|制作|录音|混音|吉他|贝斯|鼓|键盘|和声|母带|发行|出品|统筹|监制)\s*[:：]")
TIMESTAMP = re.compile(r"\[(\d{1,4}):(\d{1,2}(?:\.\d{1,3})?)(?:-\d+)?\]")
NOISY_TITLES = re.compile(
    r"^(?:\(\d+\)\s*.*|a site is playing media|audio playing|new tab|youtube|instagram|reddit|x\b.*)$",
    re.IGNORECASE,
)
ANNOTATIONS = {
    "remaster", "remastered", "version", "live", "mono", "stereo", "edit", "mix", "radio",
    "deluxe", "explicit", "single", "original", "official", "video", "audio", "lyrics", "lyric",
    "feat", "ft",
}


def lrclib_url() -> str:
    return os.environ.get("REFRAIN_LRCLIB_URL") or os.environ.get("LYRICS_LRCLIB_URL") or "https://lrclib.net"


def netease_url() -> str:
    return os.environ.get("REFRAIN_NETEASE_URL") or os.environ.get("LYRICS_NETEASE_URL") or "https://music.163.com"


def cache_dir() -> Path:
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "refrain"


def negative_ttl() -> float:
    raw = os.environ.get("REFRAIN_NEGATIVE_TTL") or os.environ.get("LYRICS_NEGATIVE_TTL") or str(7 * 86400)
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 7 * 86400.0


def log(msg: str) -> None:
    print(f"refrain: {msg}", file=sys.stderr, flush=True)


def parse_lrc(lrc_text: str | None) -> list[dict]:
    lines = []
    for raw in (lrc_text or "").splitlines():
        line = raw.strip()
        stamps = TIMESTAMP.findall(line)
        if not stamps:
            continue
        text = TIMESTAMP.sub("", line).strip()
        if CREDIT_LINE.match(text):
            continue
        for minutes, seconds in stamps:
            lines.append({"time": round(int(minutes) * 60.0 + float(seconds), 2), "text": text})
    lines.sort(key=lambda item: item["time"])
    return lines


def has_words(lines: list[dict]) -> bool:
    return any(item["text"] for item in lines)


def sanitize_filename(name: str) -> str:
    return re.sub(r'[/\\?%*:|"<>]', "_", name).strip() or "unknown"


def get_primary_artist(artist: str) -> str:
    parts = re.split(r",|\b(?:and|feat\.?|ft\.?|with|x)\b|&", artist, flags=re.IGNORECASE)
    return parts[0].strip() if parts else artist.strip()


def clean_track_metadata(artist: str, title: str) -> tuple[str, str]:
    if not artist and " - " in title:
        artist, title = (p.strip() for p in title.split(" - ", 1))
    clean_title = re.sub(
        r"[\(\[\{].*?(official|video|audio|lyric|remaster|hd|4k|version|live|explicit|visualizer).*?[\)\]\}]",
        "", title, flags=re.IGNORECASE,
    ).strip()
    clean_title = re.sub(r"\s+(?:feat\.?|ft\.?)\s+.*$", "", clean_title, flags=re.IGNORECASE).strip()
    clean_artist = re.sub(r"\s+(?:feat\.?|ft\.?)\s+.*$", "", artist, flags=re.IGNORECASE).strip()
    return clean_artist or artist, clean_title or title


def is_queryable_track(artist: str, title: str) -> bool:
    t = (title or "").strip()
    if not t:
        return False
    return bool((artist or "").strip() or not NOISY_TITLES.match(t))


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", " ", (text or "").casefold()).strip()


def _title_words(title: str) -> list[str]:
    words = _norm(title).split()
    kept = [w for w in words if w not in ANNOTATIONS and not w.isdigit()]
    return kept or words


def same_title(wanted: str, found: str) -> bool:
    a, b = _title_words(wanted), _title_words(found)
    return bool(a) and a == b


def same_artist(wanted: str, found_names: list[str]) -> bool:
    want = _norm(get_primary_artist(wanted))
    if not want:
        return True
    return any(_norm(n) and (want in _norm(n) or _norm(n) in want) for n in found_names)


def same_length(wanted: float, found: float) -> bool:
    return not wanted or not found or abs(wanted - found) <= DURATION_SLACK


def _cache_file(artist: str, title: str, suffix: str) -> Path:
    return cache_dir() / f"{sanitize_filename(artist)} - {sanitize_filename(title)}{suffix}"


def get_cached_lrc(artist: str, title: str) -> tuple[str | None, str | None]:
    path = _cache_file(artist, title, ".lrc")
    try:
        content = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None, None
    if content and has_words(parse_lrc(content)):
        return content, "local"
    path.unlink(missing_ok=True)
    return None, None


def save_cached_lrc(artist: str, title: str, lrc_text: str) -> None:
    if not lrc_text or not has_words(parse_lrc(lrc_text)):
        return
    path = _cache_file(artist, title, ".lrc")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(lrc_text.strip(), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        log(f"cannot write cache: {e}")


def is_known_missing(artist: str, title: str) -> bool:
    try:
        return time.time() - _cache_file(artist, title, ".none").stat().st_mtime < negative_ttl()
    except OSError:
        return False


def remember_missing(artist: str, title: str) -> None:
    try:
        p = _cache_file(artist, title, ".none")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
    except OSError as e:
        log(f"cannot write cache: {e}")


class Services:
    def __init__(self) -> None:
        self.failures = 0

    def get_json(self, url: str, agent: str = USER_AGENT, referer: str | None = None):
        headers = {"User-Agent": agent}
        if referer:
            headers["Referer"] = referer
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=4) as resp:
                return json.loads(resp.read(MAX_BODY).decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                self.failures += 1
                log(f"{urllib.parse.urlsplit(url).netloc}: HTTP {e.code}")
        except (OSError, ValueError) as e:
            self.failures += 1
            log(f"{urllib.parse.urlsplit(url).netloc}: {e}")
        return None

    def lrclib_exact(self, artist: str, title: str, album: str, duration: float) -> str | None:
        params: dict[str, str | int] = {"artist_name": artist, "track_name": title}
        if album:
            params["album_name"] = album
        if duration > 0:
            params["duration"] = round(duration)
        data = self.get_json(f"{lrclib_url()}/api/get?{urllib.parse.urlencode(params)}")
        if isinstance(data, dict):
            synced = (data.get("syncedLyrics") or "").strip()
            if synced and has_words(parse_lrc(synced)):
                return synced
        return None

    def lrclib_search(self, params: dict[str, str], artist: str, title: str, duration: float) -> str | None:
        candidates = self.get_json(f"{lrclib_url()}/api/search?{urllib.parse.urlencode(params)}")
        if not isinstance(candidates, list):
            return None
        fits = [
            c for c in candidates
            if isinstance(c, dict)
            and (c.get("syncedLyrics") or "").strip()
            and has_words(parse_lrc(c["syncedLyrics"]))
            and same_title(title, c.get("trackName", ""))
            and same_artist(artist, [c.get("artistName", "")])
            and same_length(duration, c.get("duration") or 0)
        ]
        if not fits:
            return None
        if duration > 0:
            fits.sort(key=lambda c: abs((c.get("duration") or 0) - duration))
        return fits[0]["syncedLyrics"].strip()

    def lrclib(self, artist: str, title: str, album: str, duration: float) -> str | None:
        c_artist, c_title = clean_track_metadata(artist, title)
        primary = get_primary_artist(c_artist)
        tried = set()
        for who, what in ((artist, title), (c_artist, c_title), (primary, c_title)):
            if not what or (who, what) in tried:
                continue
            tried.add((who, what))
            found = self.lrclib_exact(who, what, album, duration) or self.lrclib_search(
                {"track_name": what, "artist_name": who}, who, what, duration
            )
            if found:
                return found
        for query in dict.fromkeys(q for q in (f"{primary} {c_title}".strip(), c_title) if q):
            found = self.lrclib_search({"q": query}, primary, c_title, duration)
            if found:
                return found
        return None

    def netease_lyric(self, artist: str, title: str, duration: float) -> str | None:
        base = netease_url()
        q = f"{artist} {title}".strip()
        data = self.get_json(
            f"{base}/api/search/get?s={urllib.parse.quote(q)}&type=1&offset=0&total=true&limit=5",
            agent=NETEASE_AGENT,
            referer=base + "/",
        )
        songs = (data or {}).get("result", {}).get("songs", []) if isinstance(data, dict) else []
        for song in songs:
            if not isinstance(song, dict) or "id" not in song:
                continue
            names = [a.get("name", "") for a in song.get("artists", []) if isinstance(a, dict)]
            if not (
                same_title(title, song.get("name", ""))
                and same_artist(artist, names)
                and same_length(duration, (song.get("duration") or 0) / 1000.0)
            ):
                continue
            lyric = self.get_json(
                f"{base}/api/song/lyric?os=pc&id={song['id']}&lv=-1&kv=-1&tv=-1",
                agent=NETEASE_AGENT,
                referer=base + "/",
            )
            lrc = ((lyric or {}).get("lrc") or {}).get("lyric") if isinstance(lyric, dict) else None
            if lrc and lrc.strip() and has_words(parse_lrc(lrc)):
                return lrc.strip()
        return None

    def netease(self, artist: str, title: str, duration: float) -> str | None:
        c_artist, c_title = clean_track_metadata(artist, title)
        primary = get_primary_artist(c_artist)
        tried = set()
        for who, what in ((artist, title), (c_artist, c_title), (primary, c_title)):
            if not what or (who, what) in tried:
                continue
            tried.add((who, what))
            found = self.netease_lyric(who, what, duration)
            if found:
                return found
        return None


class LyricsEngine:
    def __init__(self, offset: float = 0.0, allow_netease: bool = True) -> None:
        self.offset = offset
        self.allow_netease = allow_netease
        self.index_fudge = 0.10
        self.lines: list[dict] = []
        self.times: list[float] = []
        self.source: str | None = None
        self.failures = 0

    def load(self, artist: str, title: str, album: str = "", duration: float = 0.0) -> bool:
        self.lines, self.times, self.source, self.failures = [], [], None, 0
        if not is_queryable_track(artist, title):
            return False
        lrc, source = get_cached_lrc(artist, title)
        if not lrc and not is_known_missing(artist, title):
            services = Services()
            lrc, source = services.lrclib(artist, title, album, duration), "lrclib"
            if not lrc and self.allow_netease:
                lrc, source = services.netease(artist, title, duration), "netease"
            self.failures = services.failures
            if lrc:
                save_cached_lrc(artist, title, lrc)
            elif not services.failures:
                remember_missing(artist, title)
        if not lrc:
            return False
        self.lines = parse_lrc(lrc)
        self.times = [item["time"] for item in self.lines]
        self.source = source
        return True

    def index_for_time(self, t: float) -> int:
        if not self.times:
            return -1
        idx = bisect.bisect_right(self.times, t - self.offset + self.index_fudge) - 1
        return max(-1, min(idx, len(self.times) - 1))

    def line_at_index(self, idx: int) -> dict | None:
        return self.lines[idx] if 0 <= idx < len(self.lines) else None
