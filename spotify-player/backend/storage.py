"""Storage, caching, LRC parsing, event pub/sub, and lyrics lookup helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

COVER_MAX_BYTES = 80 * 1024 * 1024
COVER_MAX_FILE = 4 * 1024 * 1024


def atomic_write_json(path: Path, data: Any, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".tmp.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            if private:
                os.fchmod(fh.fileno(), 0o600)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def parse_lrc(lrc_text: str) -> list[dict[str, Any]]:
    """Parse LRC synced lyrics into sorted [{timeMs, text}] entries."""
    lines: list[dict[str, Any]] = []
    tag_re = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
    for raw_line in lrc_text.splitlines():
        tags = list(tag_re.finditer(raw_line))
        if not tags:
            continue
        text = tag_re.sub("", raw_line).strip()
        for m in tags:
            mins = int(m.group(1))
            secs = int(m.group(2))
            frac = m.group(3) or "0"
            if len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            else:
                ms = int(frac[:3])
            time_ms = (mins * 60 + secs) * 1000 + ms
            lines.append({"timeMs": time_ms, "text": text})
    lines.sort(key=lambda item: item["timeMs"])
    return lines


class CoverCache:
    """Thread-safe local cover image cache for Noctalia ui.image."""

    def __init__(self, cache_dir: Path) -> None:
        self.dir = cache_dir / "covers"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._inflight: set[str] = set()
        self._lock = threading.Lock()
        self._closed = False
        self._pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="cover")
        self._last_prune = 0.0

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _path_for(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
        return self.dir / f"{digest}.img"

    def resolve(
        self,
        url: str | None,
        wait: bool = False,
        on_ready: Any = None,
    ) -> str:
        if not url or not isinstance(url, str):
            return ""
        if url.startswith("file://"):
            p = urllib.parse.unquote(url[7:])
            return p if os.path.isfile(p) else ""
        if os.path.isabs(url) and os.path.isfile(url):
            return url
        if not (url.startswith("http://") or url.startswith("https://")):
            return ""
        dest = self._path_for(url)
        if dest.is_file() and dest.stat().st_size > 0:
            return str(dest)
        if wait:
            self._download(url, dest, on_ready)
            return str(dest) if dest.is_file() and dest.stat().st_size > 0 else ""
        with self._lock:
            if not self._closed and url not in self._inflight:
                self._inflight.add(url)
                self._pool.submit(self._download, url, dest, on_ready)
        return ""

    def _download(self, url: str, dest: Path, on_ready: Any = None) -> None:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "NoctaliaSpotifyPlayer/1.0"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read(COVER_MAX_FILE + 1)
            if not data or len(data) > COVER_MAX_FILE:
                return
            fd, tmp = tempfile.mkstemp(dir=str(self.dir), prefix="dl.")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, dest)
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            if callable(on_ready):
                try:
                    on_ready(url, str(dest))
                except Exception:
                    pass
            self._maybe_prune()
        except Exception:
            pass
        finally:
            with self._lock:
                self._inflight.discard(url)

    def _maybe_prune(self) -> None:
        now = time.time()
        if now - self._last_prune < 300:
            return
        self._last_prune = now
        try:
            entries = []
            total = 0
            for p in self.dir.iterdir():
                if not p.is_file():
                    continue
                st = p.stat()
                total += st.st_size
                entries.append((st.st_mtime, st.st_size, p))
            if total <= COVER_MAX_BYTES:
                return
            entries.sort(key=lambda e: e[0])
            for _, sz, p in entries:
                try:
                    p.unlink()
                    total -= sz
                except OSError:
                    pass
                if total <= COVER_MAX_BYTES * 0.75:
                    break
        except OSError:
            pass


class EventBroadcaster:
    """Lightweight thread-safe pub/sub for real-time NDJSON streaming on /api/events."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: list[tuple[threading.Condition, list[str]]] = []

    def subscribe(self) -> tuple[threading.Condition, list[str]]:
        cond = threading.Condition()
        q: list[str] = []
        sub = (cond, q)
        with self._lock:
            self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: tuple[threading.Condition, list[str]]) -> None:
        with self._lock:
            try:
                self._subs.remove(sub)
            except ValueError:
                pass

    def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        line = json.dumps({"event": event_type, "data": payload}, ensure_ascii=False)
        with self._lock:
            subs = list(self._subs)
        for cond, q in subs:
            with cond:
                if len(q) >= 32:
                    q.pop(0)
                q.append(line)
                cond.notify()


class LyricsService:
    """Fetches and caches synced LRC / plain lyrics (Spicetify -> LRCLIB)."""

    def __init__(self, cache_dir: Path) -> None:
        self.dir = cache_dir / "lyrics"
        self.dir.mkdir(parents=True, exist_ok=True)

    def _cache_file(self, artist: str, title: str) -> Path:
        key = f"{artist.lower().strip()}||{title.lower().strip()}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self.dir / f"{digest}.json"

    def get_lyrics(
        self,
        title: str,
        artist: str,
        album: str = "",
        duration_ms: int = 0,
        track_id: str = "",
        bridge: Any = None,
    ) -> dict[str, Any]:
        title = title.strip()
        artist = artist.strip()
        if not title:
            return {"synced": False, "lines": [], "plain": "", "source": ""}

        cpath = self._cache_file(artist, title)
        cached = read_json(cpath)
        if isinstance(cached, dict) and (cached.get("lines") or cached.get("plain")):
            return cached

        if bridge is not None and bridge.is_connected() and track_id:
            try:
                sp = bridge.call("lyrics", {"trackId": track_id}, timeout=4.0)
                if isinstance(sp, dict) and sp.get("lines"):
                    res = {
                        "synced": bool(sp.get("synced")),
                        "lines": sp["lines"],
                        "plain": "\n".join(line.get("text", "") for line in sp["lines"]),
                        "source": "Spotify",
                    }
                    atomic_write_json(cpath, res)
                    return res
            except Exception:
                pass

        res = self._fetch_lrclib(title, artist, album, duration_ms)
        if res.get("lines") or res.get("plain"):
            atomic_write_json(cpath, res)
        return res

    def _fetch_lrclib(self, title: str, artist: str, album: str, duration_ms: int) -> dict[str, Any]:
        params: dict[str, Any] = {"track_name": title, "artist_name": artist}
        if album:
            params["album_name"] = album
        if duration_ms > 0:
            params["duration"] = int(round(duration_ms / 1000.0))

        data = self._http_json("https://lrclib.net/api/get?" + urllib.parse.urlencode(params))
        if isinstance(data, dict):
            parsed = self._extract_lrclib_record(data)
            if parsed:
                return parsed

        q = f"{artist} {title}".strip()
        items = self._http_json(
            "https://lrclib.net/api/search?" + urllib.parse.urlencode({"q": q})
        )
        if isinstance(items, list) and items:
            target_sec = duration_ms / 1000.0 if duration_ms > 0 else 0
            best = None
            best_score = -1e9
            for rec in items:
                if not isinstance(rec, dict):
                    continue
                has_sync = bool(rec.get("syncedLyrics"))
                has_plain = bool(rec.get("plainLyrics"))
                if not has_sync and not has_plain:
                    continue
                score = 100.0 if has_sync else 10.0
                if target_sec > 0 and isinstance(rec.get("duration"), (int, float)):
                    score -= abs(float(rec["duration"]) - target_sec)
                if score > best_score:
                    best_score = score
                    best = rec
            if best:
                parsed = self._extract_lrclib_record(best)
                if parsed:
                    return parsed

        return {"synced": False, "lines": [], "plain": "", "source": ""}

    @staticmethod
    def _extract_lrclib_record(rec: dict[str, Any]) -> dict[str, Any] | None:
        synced_raw = rec.get("syncedLyrics") or ""
        plain_raw = rec.get("plainLyrics") or ""
        if synced_raw:
            lines = parse_lrc(synced_raw)
            if lines:
                return {
                    "synced": True,
                    "lines": lines,
                    "plain": plain_raw or "\n".join(line["text"] for line in lines),
                    "source": "LRCLIB",
                }
        if plain_raw:
            lines = [{"timeMs": -1, "text": ln} for ln in plain_raw.splitlines()]
            return {
                "synced": False,
                "lines": lines,
                "plain": plain_raw,
                "source": "LRCLIB",
            }
        return None

    @staticmethod
    def _http_json(url: str) -> Any:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "NoctaliaSpotifyPlayer/1.0 (https://noctalia.dev)"},
        )
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception:
                if attempt == 0:
                    time.sleep(0.35)
        return None
