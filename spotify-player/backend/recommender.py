"""AI Smart Shuffle, Track Radio discovery engine, and Queue loop deduplication."""

from __future__ import annotations

import random
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from storage import atomic_write_json, read_json
from webapi import SpotifyWebApiClient

HISTORY_TTL_SEC = 48 * 3600
HISTORY_MAX_ITEMS = 300


def deduplicate_queue_items(
    current: dict[str, Any] | None,
    queue: list[dict[str, Any]],
    loop_mode: str = "None",
) -> list[dict[str, Any]]:
    """Remove synthetic repeat-loop tail duplicates from Spotify's /me/player/queue.

    When playing a single-track context (or a short 2-6 track single/EP with Repeat
    active), Spotify pads the 20-item queue tail with repeated copies of the exact
    same track(s) (e.g. [Injected1, Injected2, Current, Current, Current, ...]).
    This preserves all distinct upcoming items (and any manual duplicates at the
    front of the queue) while collapsing synthetic loop spam at the tail.
    """
    raw = [item for item in queue if isinstance(item, dict)]
    if not raw:
        return []
    cur_uri = str((current or {}).get("uri") or "")
    uris = [str(item.get("uri") or "") for item in raw]
    n = len(raw)

    # 1. Collapse synthetic 1-track repeat tail (e.g. [R1, R2, Cur, Cur, Cur, ...])
    tail_uri = uris[-1]
    if tail_uri:
        run = 1
        while n - 1 - run >= 0 and uris[n - 1 - run] == tail_uri:
            run += 1
        if run >= 2:
            if tail_uri == cur_uri and loop_mode != "Track":
                raw = raw[: n - run]
            else:
                raw = raw[: n - run + 1]
            uris = [str(item.get("uri") or "") for item in raw]
            n = len(raw)

    if not raw:
        return []

    # 2. Collapse repeating 2..6 track context cycles at the tail (both even and partial-period tails,
    #    e.g. [R1, B, A, B, A, B] on a 2-track single or 20 items of a 3-track EP).
    for period in (2, 3, 4, 5, 6):
        if n < 2 * period:
            continue
        matches = 0
        idx = n - 1
        while idx - period >= 0 and uris[idx] and uris[idx] == uris[idx - period]:
            matches += 1
            idx -= 1
        if matches >= period:
            start = n - matches - period
            cycle = raw[start : start + period]
            cycle_uris = uris[start : start + period]
            if cur_uri and cur_uri in cycle_uris and loop_mode != "Track":
                cut = cycle_uris.index(cur_uri)
                kept = cycle[:cut]
            else:
                kept = cycle
            raw = raw[:start] + kept
            uris = [str(item.get("uri") or "") for item in raw]
            n = len(raw)
            break

    # 3. Drop a lone trailing loop-back copy of `cur_uri` when Repeat is off
    if len(raw) >= 2 and cur_uri and uris[-1] == cur_uri and loop_mode == "None":
        raw.pop()

    return raw


class SmartRecommender:
    """Multi-source discovery & anti-repetition engine for AI Smart Shuffle and Track Radio."""

    def __init__(self, data_dir: Path) -> None:
        self.history_path = data_dir / "smart_shuffle_history.json"
        self._lock = threading.Lock()
        self._history: dict[str, float] = self._load_history()
        self._session_seen: set[str] = set()
        self._injected_uris: list[str] = []
        self._pending_injected: list[str] = []
        self._tracks_counter = 0
        self._injecting = False
        self._radio_gen = 0

    def _load_history(self) -> dict[str, float]:
        raw = read_json(self.history_path)
        now = time.time()
        out: dict[str, float] = {}
        if isinstance(raw, dict):
            entries = raw.get("items")
            if isinstance(entries, dict):
                for u, ts in entries.items():
                    if isinstance(u, str) and isinstance(ts, (int, float)) and (now - float(ts)) < HISTORY_TTL_SEC:
                        out[u] = float(ts)
        return out

    def _save_history_locked(self) -> None:
        now = time.time()
        fresh = {u: ts for u, ts in self._history.items() if (now - ts) < HISTORY_TTL_SEC}
        if len(fresh) > HISTORY_MAX_ITEMS:
            sorted_items = sorted(fresh.items(), key=lambda kv: kv[1], reverse=True)[:HISTORY_MAX_ITEMS]
            fresh = dict(sorted_items)
        self._history = fresh
        try:
            atomic_write_json(self.history_path, {"items": fresh})
        except Exception:
            pass

    def recent_history_uris(self) -> set[str]:
        now = time.time()
        with self._lock:
            return {u for u, ts in self._history.items() if (now - ts) < HISTORY_TTL_SEC}

    def record_injected(self, uri: str) -> None:
        now = time.time()
        with self._lock:
            self._session_seen.add(uri)
            self._injected_uris.append(uri)
            self._pending_injected.append(uri)
            self._history[uri] = now
            self._save_history_locked()

    def on_track_started(self, uri: str, batch_count: int) -> bool:
        """Update counters when playback moves to a new track; returns True if queue needs top-up."""
        target_batch = max(1, min(int(batch_count), 10))
        with self._lock:
            if uri:
                self._session_seen.add(uri)
                if uri in self._pending_injected:
                    self._pending_injected.remove(uri)
            self._tracks_counter += 1
            low_watermark = max(0, (target_batch - 1) // 2)
            cadence = max(2, 4 - target_batch // 4)
            should_inject = len(self._pending_injected) <= low_watermark or self._tracks_counter >= cadence
            if should_inject:
                self._tracks_counter = 0
            return should_inject

    def reset_counter(self) -> None:
        with self._lock:
            self._tracks_counter = 0

    def pop_all_injected_for_purge(self) -> list[str]:
        with self._lock:
            self._radio_gen += 1
            stale = list(self._injected_uris)
            self._injected_uris.clear()
            self._pending_injected.clear()
            return stale

    def next_radio_generation(self) -> int:
        with self._lock:
            self._radio_gen += 1
            return self._radio_gen

    def is_current_radio_gen(self, gen: int) -> bool:
        with self._lock:
            return self._radio_gen == gen

    def append_radio_injected(self, gen: int, uri: str) -> bool:
        with self._lock:
            if self._radio_gen != gen:
                return False
            self._injected_uris.append(uri)
            return True

    def try_begin_inject(self) -> bool:
        with self._lock:
            if self._injecting:
                return False
            self._injecting = True
            return True

    def end_inject(self) -> None:
        with self._lock:
            self._injecting = False

    @staticmethod
    def _safe_search_tracks(
        webapi: SpotifyWebApiClient,
        query: str,
        limit: int = 10,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not query.strip():
            return []
        try:
            if offset > 0:
                try:
                    res = webapi.search(query, limit=limit, rich=False, offset=offset)
                except TypeError:
                    res = webapi.search(query, limit=limit, rich=False)
            else:
                res = webapi.search(query, limit=limit, rich=False)
            return [t for t in (res.get("tracks") or []) if isinstance(t, dict) and t.get("uri")]
        except Exception:
            return []

    @staticmethod
    def _primary_artist_key(track: dict[str, Any]) -> str:
        artists = str(track.get("artists") or "").strip()
        return artists.split(",")[0].strip().lower() if artists else ""

    def pick_smart_shuffle_uris(
        self,
        webapi: SpotifyWebApiClient,
        count: int,
        current_snap: dict[str, Any],
        current_queue: list[dict[str, Any]],
    ) -> list[str]:
        """Discover `count` fresh, diverse tracks not recently heard or already queued."""
        target = max(1, min(int(count), 10))
        cur_uri = str(current_snap.get("uri") or "")
        cur_title = str(current_snap.get("title") or "").strip()
        artists_raw = str(current_snap.get("artists") or "")
        artist_names = [p.strip() for p in artists_raw.split(",") if p.strip()]
        primary_artist = artist_names[0] if artist_names else ""

        hard_exclude: set[str] = set()
        if cur_uri:
            hard_exclude.add(cur_uri)
        for q_item in current_queue:
            if isinstance(q_item, dict) and q_item.get("uri"):
                hard_exclude.add(str(q_item["uri"]))

        soft_exclude: set[str] = self.recent_history_uris()
        with self._lock:
            soft_exclude.update(self._session_seen)
            soft_exclude.update(self._pending_injected)

        def fetch_recent_played() -> list[str]:
            if hasattr(webapi, "get_recently_played_uris"):
                return webapi.get_recently_played_uris(limit=35)
            return []

        def fetch_primary_artist_deep() -> list[dict[str, Any]]:
            if not primary_artist:
                return []
            off = random.choice([0, 4, 8, 14])
            tracks = self._safe_search_tracks(webapi, f'artist:"{primary_artist}"', limit=10, offset=off)
            if not tracks and off > 0:
                tracks = self._safe_search_tracks(webapi, f'artist:"{primary_artist}"', limit=10, offset=0)
            return tracks

        def fetch_related_and_collab() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            if primary_artist:
                # Unprefixed search at deeper offset surfaces features, collabs, splits, and scene peers
                off = random.choice([5, 10, 15, 22])
                for t in self._safe_search_tracks(webapi, f'"{primary_artist}"', limit=10, offset=off):
                    out.append(t)
            if cur_title and len(cur_title) >= 3:
                off_t = random.choice([0, 5, 10])
                for t in self._safe_search_tracks(webapi, cur_title, limit=8, offset=off_t):
                    if self._primary_artist_key(t) != primary_artist.lower():
                        out.append(t)
            return out

        def fetch_affinity_artists_tracks() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            trange = random.choice(["short_term", "medium_term", "long_term"])
            off = random.choice([0, 5, 10, 15])
            try:
                data = webapi.request("GET", "/me/top/artists", {"limit": 12, "time_range": trange, "offset": off})
                items = (data.get("items") or []) if isinstance(data, dict) else []
                if not items and off > 0:
                    data = webapi.request("GET", "/me/top/artists", {"limit": 12, "time_range": "medium_term"})
                    items = (data.get("items") or []) if isinstance(data, dict) else []
                names = [
                    str(a.get("name") or "").strip()
                    for a in items
                    if isinstance(a, dict)
                    and a.get("name")
                    and str(a.get("name")).strip().lower() != primary_artist.lower()
                ]
                random.shuffle(names)
                for chosen in names[:2]:
                    t_off = random.choice([0, 5, 10])
                    found = self._safe_search_tracks(webapi, f'artist:"{chosen}"', limit=8, offset=t_off)
                    if not found and t_off > 0:
                        found = self._safe_search_tracks(webapi, f'artist:"{chosen}"', limit=8, offset=0)
                    out.extend(found)
            except Exception:
                pass
            return out

        def fetch_varied_top_tracks() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            ranges = random.sample(["short_term", "medium_term", "long_term"], k=2)
            for trange in ranges:
                off = random.choice([0, 8, 16, 26])
                try:
                    top_data = webapi.request(
                        "GET",
                        "/me/top/tracks",
                        {"limit": 20, "time_range": trange, "offset": off},
                    )
                    items = (top_data.get("items") or []) if isinstance(top_data, dict) else []
                    if not items and off > 0:
                        top_data = webapi.request("GET", "/me/top/tracks", {"limit": 20, "time_range": trange})
                        items = (top_data.get("items") or []) if isinstance(top_data, dict) else []
                    for raw in items:
                        norm = webapi._norm_track(raw)
                        if norm:
                            out.append(norm)
                except Exception:
                    pass
            return out

        def fetch_liked_deep_seed() -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            try:
                probe = webapi.request("GET", "/me/tracks", {"limit": 1, "offset": 0})
                total = int((probe or {}).get("total") or 0) if isinstance(probe, dict) else 0
                if total <= 0:
                    return []
                rand_off = random.randint(0, max(0, total - 1))
                page = webapi.request("GET", "/me/tracks", {"limit": 5, "offset": rand_off})
                entries = (page.get("items") or []) if isinstance(page, dict) else []
                random.shuffle(entries)
                for entry in entries[:2]:
                    tr = entry.get("track") if isinstance(entry, dict) else None
                    norm = webapi._norm_track(tr)
                    if not norm:
                        continue
                    seed_art = str(norm.get("artists") or "").split(",")[0].strip()
                    if seed_art and seed_art.lower() != primary_artist.lower():
                        found = self._safe_search_tracks(
                            webapi,
                            f'artist:"{seed_art}"',
                            limit=8,
                            offset=random.choice([0, 4, 8]),
                        )
                        out.extend(found)
                        break
            except Exception:
                pass
            return out

        with ThreadPoolExecutor(max_workers=6) as pool:
            f_recent = pool.submit(fetch_recent_played)
            f_collab = pool.submit(fetch_related_and_collab)
            f_affinity = pool.submit(fetch_affinity_artists_tracks)
            f_liked_seed = pool.submit(fetch_liked_deep_seed)
            f_primary = pool.submit(fetch_primary_artist_deep)
            f_top = pool.submit(fetch_varied_top_tracks)

            soft_exclude.update(f_recent.result())
            buckets = [
                f_collab.result(),
                f_affinity.result(),
                f_liked_seed.result(),
                f_primary.result(),
                f_top.result(),
            ]

        for b in buckets:
            random.shuffle(b)

        # Interleave buckets so discovery tracks lead ahead of familiar top tracks
        ordered_candidates: list[dict[str, Any]] = []
        seen_cand: set[str] = set()
        max_len = max((len(b) for b in buckets), default=0)
        for idx in range(max_len):
            for b in buckets:
                if idx < len(b):
                    t = b[idx]
                    u = str(t.get("uri") or "")
                    if u and u.startswith("spotify:track:") and u not in hard_exclude and u not in seen_cand:
                        seen_cand.add(u)
                        ordered_candidates.append(t)

        if not ordered_candidates:
            return []

        max_per_artist = 1 if target <= 5 else 2
        picked: list[str] = []
        artist_counts: dict[str, int] = {}

        # Pass 1: strictly fresh tracks (not in session/48h history/recently played) with artist diversity
        for t in ordered_candidates:
            if len(picked) >= target:
                break
            u = str(t["uri"])
            if u in soft_exclude:
                continue
            akey = self._primary_artist_key(t)
            if akey and artist_counts.get(akey, 0) >= max_per_artist:
                continue
            picked.append(u)
            if akey:
                artist_counts[akey] = artist_counts.get(akey, 0) + 1

        # Pass 2: relax artist cap on fresh tracks if needed
        if len(picked) < target:
            for t in ordered_candidates:
                if len(picked) >= target:
                    break
                u = str(t["uri"])
                if u not in soft_exclude and u not in picked:
                    picked.append(u)

        # Pass 3: fallback to soft_exclude if candidate pool is tiny (never violates hard_exclude)
        if len(picked) < target:
            for t in ordered_candidates:
                if len(picked) >= target:
                    break
                u = str(t["uri"])
                if u not in picked:
                    picked.append(u)

        return picked[:target]

    def build_track_radio(
        self,
        webapi: SpotifyWebApiClient,
        seed_uri: str,
        seed_name: str = "",
        seed_artists: str = "",
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Generate a balanced 20-track radio mix around `seed_uri`."""
        seed_id = SpotifyWebApiClient._extract_track_id(seed_uri)
        seed_track: dict[str, Any] = {
            "id": seed_id,
            "uri": seed_uri,
            "name": seed_name,
            "artists": seed_artists,
            "album": "",
            "albumUri": "",
            "durationMs": 0,
            "coverUrl": "",
            "coverPath": "",
        }
        artist_infos: list[tuple[str, str]] = []

        if webapi.is_authenticated():
            try:
                raw_seed = webapi.request("GET", f"/tracks/{urllib.parse.quote(seed_id)}")
                if isinstance(raw_seed, dict):
                    norm = webapi._norm_track(raw_seed)
                    if norm:
                        seed_track = norm
                    for a in raw_seed.get("artists") or []:
                        if isinstance(a, dict) and a.get("name"):
                            artist_infos.append((str(a.get("id") or ""), str(a.get("name") or "")))
            except Exception:
                pass

        if not artist_infos and seed_track.get("artists"):
            for part in str(seed_track["artists"]).split(","):
                p = part.strip()
                if p:
                    artist_infos.append(("", p))

        seen_uris: set[str] = {seed_uri}
        artist_pool: list[dict[str, Any]] = []
        vibe_pool: list[dict[str, Any]] = []

        if webapi.is_authenticated():
            def fetch_artist_search(aname: str) -> list[dict[str, Any]]:
                off = random.choice([0, 4, 8])
                tracks = self._safe_search_tracks(webapi, f'artist:"{aname}"', limit=10, offset=off)
                if not tracks and off > 0:
                    tracks = self._safe_search_tracks(webapi, f'artist:"{aname}"', limit=10, offset=0)
                return tracks

            def fetch_artist_albums_tracks(aid: str) -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                try:
                    albs_data = webapi.request(
                        "GET",
                        f"/artists/{urllib.parse.quote(aid)}/albums",
                        {"include_groups": "album,single", "limit": 6},
                    )
                    albs = list((albs_data.get("items") or []) if isinstance(albs_data, dict) else [])
                    random.shuffle(albs)
                    for alb in albs[:2]:
                        alid = alb.get("id") if isinstance(alb, dict) else ""
                        if not alid:
                            continue
                        try:
                            detail = webapi.get_album_details(str(alid))
                            atracks = list(detail.get("tracks") or [])
                            random.shuffle(atracks)
                            out.extend(atracks[:3])
                        except Exception:
                            pass
                except Exception:
                    pass
                return out

            def fetch_seed_search() -> list[dict[str, Any]]:
                if not seed_track.get("name"):
                    return []
                q_seed = f"{seed_track['name']} {artist_infos[0][1]}" if artist_infos else str(seed_track["name"])
                return self._safe_search_tracks(webapi, q_seed, limit=10, offset=0)

            def fetch_top_tracks() -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                trange = random.choice(["short_term", "medium_term"])
                off = random.choice([0, 8, 16])
                try:
                    top_data = webapi.request("GET", "/me/top/tracks", {"limit": 20, "time_range": trange, "offset": off})
                    items = (top_data.get("items") or []) if isinstance(top_data, dict) else []
                    if not items and off > 0:
                        top_data = webapi.request("GET", "/me/top/tracks", {"limit": 20, "time_range": "short_term"})
                        items = (top_data.get("items") or []) if isinstance(top_data, dict) else []
                    for raw in items:
                        norm = webapi._norm_track(raw)
                        if norm:
                            out.append(norm)
                except Exception:
                    pass
                return out

            with ThreadPoolExecutor(max_workers=4) as pool:
                f_art_search = [pool.submit(fetch_artist_search, aname) for _, aname in artist_infos[:2] if aname]
                f_art_albs = [pool.submit(fetch_artist_albums_tracks, aid) for aid, _ in artist_infos[:1] if aid]
                f_seed_search = pool.submit(fetch_seed_search)
                f_top = pool.submit(fetch_top_tracks)

                for fut in f_art_search + f_art_albs:
                    for t in fut.result():
                        u = str(t.get("uri") or "")
                        if u and u not in seen_uris:
                            seen_uris.add(u)
                            artist_pool.append(t)
                for fut in (f_seed_search, f_top):
                    for t in fut.result():
                        u = str(t.get("uri") or "")
                        if u and u not in seen_uris:
                            seen_uris.add(u)
                            vibe_pool.append(t)

        random.shuffle(artist_pool)
        random.shuffle(vibe_pool)

        mixed: list[dict[str, Any]] = []
        ai, vi = 0, 0
        while len(mixed) < 19 and (ai < len(artist_pool) or vi < len(vibe_pool)):
            for _ in range(2):
                if ai < len(artist_pool) and len(mixed) < 19:
                    mixed.append(artist_pool[ai])
                    ai += 1
            if vi < len(vibe_pool) and len(mixed) < 19:
                mixed.append(vibe_pool[vi])
                vi += 1

        return seed_track, mixed
