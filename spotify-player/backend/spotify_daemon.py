#!/usr/bin/env python3
"""Noctalia Spotify Player local daemon & modular backend orchestrator.

Exposes a loopback-only HTTP/WebSocket/NDJSON API on 127.0.0.1:<port> uniting:
  - Official headless Spotify Soloist engine (PipeWire, Lossless, real-time WS)
  - Direct local Spicetify WebSocket bridge (/ws)
  - Spotify Web API (OAuth 2.0 PKCE, library, search, Connect device management)
  - AI Smart Shuffle & Track Radio discovery engine (recommender.py)
  - Cover art cache & LRCLIB synced lyrics service (storage.py)
"""

from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# Ensure sibling backend modules resolve cleanly regardless of working directory
_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from recommender import SmartRecommender, deduplicate_queue_items  # noqa: E402
from storage import (  # noqa: E402
    CoverCache,
    EventBroadcaster,
    LyricsService,
    atomic_write_json,
    parse_lrc,
    read_json,
)
from transports import (  # noqa: E402
    MPRIS_BUS,
    MPRIS_PATH,
    MPRIS_PLAYER,
    WS_MAGIC,
    MprisController,
    SoloistManager,
    SoloistWsClient,
    SpicetifyBridge,
)
from webapi import (  # noqa: E402
    SPOTIFY_API,
    SPOTIFY_AUTH_URL,
    SPOTIFY_SCOPES,
    SPOTIFY_TOKEN_URL,
    SpotifyWebApiClient,
)

__all__ = [
    "MPRIS_BUS",
    "MPRIS_PATH",
    "MPRIS_PLAYER",
    "SPOTIFY_API",
    "SPOTIFY_AUTH_URL",
    "SPOTIFY_SCOPES",
    "SPOTIFY_TOKEN_URL",
    "WS_MAGIC",
    "CoverCache",
    "EventBroadcaster",
    "LyricsService",
    "MprisController",
    "ReusableThreadingHTTPServer",
    "SmartRecommender",
    "SoloistManager",
    "SoloistWsClient",
    "SpicetifyBridge",
    "SpotifyDaemonState",
    "SpotifyWebApiClient",
    "atomic_write_json",
    "deduplicate_queue_items",
    "make_handler",
    "parse_lrc",
    "read_json",
]


class SpotifyDaemonState:
    """Central state coordinator across Soloist, Web API, Spicetify, MPRIS, and SmartRecommender."""

    def __init__(
        self,
        data_dir: Path,
        cache_dir: Path,
        port: int,
        mode: str,
        client_id: str,
        playback_engine: str = "soloist",
        soloist_name: str = "Noctalia",
        soloist_api_key: str = "",
        auto_launch_spotify: bool = True,
        smart_shuffle_count: int = 3,
    ) -> None:
        self.data_dir = data_dir
        self.cache_dir = cache_dir
        self.port = port
        self.mode = mode  # "auto" | "spicetify" | "webapi"
        self.playback_engine = playback_engine  # "soloist" | "spotify_desktop" | "auto"
        self.auto_launch_spotify = auto_launch_spotify
        self.smart_shuffle_count = max(1, min(int(smart_shuffle_count), 10))

        self.covers = CoverCache(cache_dir)
        self.events = EventBroadcaster()
        self.bridge = SpicetifyBridge()
        self.mpris = MprisController()
        self.webapi = SpotifyWebApiClient(data_dir, port)
        self.soloist = SoloistManager(
            data_dir=data_dir,
            cache_dir=cache_dir,
            ws_port=(port + 1 if port > 0 else 19732),
            covers=self.covers,
            events=self.events,
            device_name=soloist_name,
            api_key=soloist_api_key,
        )
        self.lyrics = LyricsService(cache_dir)
        self.recommender = SmartRecommender(data_dir)
        if client_id:
            self.webapi.set_client_id(client_id)
        self.server: ThreadingHTTPServer | None = None

        self._np_lock = threading.Lock()
        self._np_snapshot: dict[str, Any] = {}
        self._np_fetched_at = 0.0
        self._device_cache_lock = threading.Lock()
        self._cached_device_id = ""
        self._cached_device_engine = ""
        self._cached_device_ts = 0.0
        self._play_lock = threading.Lock()
        self._play_gen = 0
        self._removed_path = data_dir / "removed_queue.json"
        self._removed_lock = threading.Lock()
        self._removed_queue_uris: dict[str, int] = self._load_removed_queue()
        self._last_auto_skip_uri = ""
        self._last_auto_skip_ts = 0.0
        self._activate_lock = threading.Lock()
        self._activating_soloist = False
        self._last_activate_ok_ts = 0.0

        self.soloist.ws.on_track_loading = self._should_auto_skip_removed
        self.soloist.ws.on_track_started = self._on_track_started_smart_shuffle
        self.soloist.ws.on_auth_state = self._on_soloist_auth_state

        self.maybe_autostart_soloist()
        if port > 0:
            self.ensure_soloist_active_async(initial_delay=1.5, allow_spotify_fallback=True)

    @property
    def _smart_lock(self) -> threading.Lock:
        return self.recommender._lock

    @property
    def _smart_injected_uris(self) -> list[str]:
        return self.recommender._injected_uris

    def close(self) -> None:
        self.soloist.stop()
        self.covers.close()

    def _load_removed_queue(self) -> dict[str, int]:
        raw = read_json(self._removed_path)
        if not isinstance(raw, dict):
            return {}
        ts = raw.get("ts")
        counts = raw.get("counts")
        if not isinstance(ts, (int, float)) or (time.time() - float(ts)) > 12 * 3600 or not isinstance(counts, dict):
            return {}
        return {str(u): int(c) for u, c in counts.items() if isinstance(u, str) and isinstance(c, (int, float)) and int(c) > 0}

    def _save_removed_queue_locked(self) -> None:
        try:
            atomic_write_json(self._removed_path, {"ts": time.time(), "counts": dict(self._removed_queue_uris)})
        except Exception:
            pass

    def maybe_autostart_soloist(self) -> None:
        if (
            self.playback_engine in ("soloist", "auto")
            and self.soloist.is_installed()
            and self.soloist.has_api_key()
            and not self.soloist.is_running()
        ):
            try:
                self.soloist.start()
            except Exception:
                pass

    def invalidate_now_playing(self) -> None:
        with self._np_lock:
            self._np_fetched_at = 0.0

    def active_backend(self) -> str:
        if self.mode == "spicetify":
            return "spicetify" if self.bridge.is_connected() else "none"
        if self.mode == "webapi":
            return "webapi" if self.webapi.is_authenticated() else "none"
        if self.bridge.is_connected():
            return "spicetify"
        if self.webapi.is_authenticated():
            return "webapi"
        return "none"

    def enrich_covers(self, items: list[dict[str, Any]], wait_first: int = 0) -> list[dict[str, Any]]:
        for idx, item in enumerate(items):
            url = item.get("coverUrl") or ""
            item["coverPath"] = self.covers.resolve(url, wait=(idx < wait_first))
        return items

    def status_payload(self) -> dict[str, Any]:
        return {
            "ok": True,
            "port": self.port,
            "mode": self.mode,
            "playbackEngine": self.playback_engine,
            "autoLaunchSpotify": self.auto_launch_spotify,
            "smartShuffleCount": self.smart_shuffle_count,
            "activeBackend": self.active_backend(),
            "spicetify": self.bridge.info(),
            "soloist": self.soloist.info(),
            "webapi": {
                "authenticated": self.webapi.is_authenticated(),
                "hasClientId": bool(self.webapi.get_client_id()),
                "redirectUri": self.webapi.redirect_uri,
            },
            "mpris": self.mpris.get_controls(),
        }

    # ── Smart Device Resolution & Headless Connect Activation ─────────────────

    def _find_matching_device(
        self,
        devices: list[dict[str, Any]],
        engine: str,
    ) -> dict[str, Any] | None:
        if not devices:
            return None
        sol_name = self.soloist.device_name.lower()

        if engine == "soloist":
            for d in devices:
                if str(d.get("name", "")).lower() == sol_name:
                    return d
            return None

        if engine == "spotify_desktop":
            for d in devices:
                if (
                    str(d.get("type", "")).lower() == "computer"
                    and str(d.get("name", "")).lower() != sol_name
                ):
                    return d
            for d in devices:
                if d.get("is_active") and str(d.get("name", "")).lower() != sol_name:
                    return d
            return None

        for d in devices:
            if d.get("is_active"):
                return d
        for d in devices:
            if str(d.get("name", "")).lower() == sol_name:
                return d
        for d in devices:
            if str(d.get("type", "")).lower() == "computer":
                return d
        return devices[0]

    def _launch_desktop_spotify(self) -> bool:
        if self.mpris.is_running():
            return True
        if shutil.which("gtk-launch"):
            subprocess.Popen(
                ["gtk-launch", "spotify"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        if shutil.which("spotify"):
            subprocess.Popen(
                ["spotify"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        return False

    def _wait_for_device(self, engine: str, timeout_sec: float = 15.0) -> str | None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            devices = self.webapi.list_devices()
            match = self._find_matching_device(devices, engine)
            if match and match.get("id"):
                return str(match["id"])
            time.sleep(0.75)
        return None

    def _on_soloist_auth_state(self, logged_in: bool, is_active: bool) -> None:
        if logged_in and not is_active and self.playback_engine in ("soloist", "auto") and self.port > 0:
            self.ensure_soloist_active_async(initial_delay=0.8, allow_spotify_fallback=True, force=True)

    def _wait_for_soloist_login(self, timeout_sec: float = 8.0) -> bool:
        deadline = time.monotonic() + max(1.0, timeout_sec)
        while time.monotonic() < deadline:
            logged_in, _ = self.soloist.ws.auth_info()
            if logged_in:
                return True
            if self.soloist._login_failed:
                return False
            time.sleep(0.35)
        logged_in, _ = self.soloist.ws.auth_info()
        return logged_in

    def _try_headless_activate_soloist(self, wait_sec: float = 12.0) -> tuple[bool, str | None]:
        """Try to activate Soloist ('Noctalia') silently without launching Spotify desktop."""
        if not self.webapi.is_authenticated():
            return False, None

        logged_in, _ = self.soloist.ws.auth_info()
        if not logged_in:
            if not self.soloist.is_running():
                self.soloist.start()
            elif self.soloist.needs_login_restart():
                self.soloist.restart()
            if not self._wait_for_soloist_login(timeout_sec=min(8.0, max(3.0, wait_sec))):
                self.soloist.restart()
                self._wait_for_soloist_login(timeout_sec=6.0)

        if self.soloist.ws.is_connected():
            self.soloist.ws.send_command("activate")
        elif self.soloist.is_running():
            self.soloist.ctl("activate", timeout=2.5)

        deadline = time.monotonic() + max(1.5, wait_sec)
        dev_id: str | None = None
        while time.monotonic() < deadline:
            ok_net, devices = self.webapi.list_devices_checked()
            if not ok_net:
                time.sleep(1.0)
                continue
            match = self._find_matching_device(devices, "soloist")
            if match and match.get("id"):
                dev_id = str(match["id"])
                if match.get("is_active"):
                    return True, dev_id
                try:
                    self.webapi.transfer_playback(dev_id, play=False)
                except Exception:
                    pass
                time.sleep(1.0)
                _, check_devs = self.webapi.list_devices_checked()
                check_match = self._find_matching_device(check_devs, "soloist")
                if check_match and check_match.get("is_active"):
                    return True, dev_id
            time.sleep(1.0)
        return False, dev_id

    def ensure_soloist_active(
        self,
        allow_spotify_fallback: bool = True,
        headless_wait_sec: float = 12.0,
        network_wait_sec: float = 10.0,
    ) -> dict[str, Any]:
        """Ensure the Soloist device ('Noctalia') is active in Spotify Connect."""
        if self.playback_engine not in ("soloist", "auto"):
            return {"ok": False, "reason": "engine_not_soloist"}
        if not self.webapi.is_authenticated():
            return {"ok": False, "reason": "not_authenticated"}
        if not self.soloist.is_installed() or not self.soloist.has_api_key():
            return {"ok": False, "reason": "soloist_not_configured"}

        net_deadline = time.monotonic() + max(1.0, network_wait_sec)
        net_ok = False
        while time.monotonic() < net_deadline:
            net_ok, _ = self.webapi.list_devices_checked()
            if net_ok:
                break
            time.sleep(1.5)
        if not net_ok:
            return {"ok": False, "reason": "network_unavailable"}

        if not self.soloist.is_running():
            try:
                self.soloist.start()
            except Exception as exc:
                return {"ok": False, "error": str(exc)}

        ok, dev_id = self._try_headless_activate_soloist(wait_sec=headless_wait_sec)
        if ok:
            with self._activate_lock:
                self._last_activate_ok_ts = time.monotonic()
            if dev_id:
                self._remember_device(dev_id, self.playback_engine)
            return {"ok": True, "deviceId": dev_id, "method": "headless"}

        if not allow_spotify_fallback:
            return {"ok": False, "deviceId": dev_id, "reason": "headless_failed"}

        was_spotify_running = self.mpris.is_running()
        launched_by_us = False
        if not was_spotify_running:
            launched_by_us = self._launch_desktop_spotify()
            if not launched_by_us:
                return {"ok": False, "deviceId": dev_id, "reason": "spotify_launch_failed"}

        activated = False
        try:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if self.soloist.needs_login_restart():
                    self.soloist.restart()
                    self._wait_for_soloist_login(timeout_sec=5.0)
                if self.soloist.ws.is_connected():
                    self.soloist.ws.send_command("activate")
                _, devices = self.webapi.list_devices_checked()
                match = self._find_matching_device(devices, "soloist")
                if match and match.get("id"):
                    dev_id = str(match["id"])
                    if match.get("is_active"):
                        activated = True
                        break
                    try:
                        self.webapi.transfer_playback(dev_id, play=False)
                    except Exception:
                        pass
                    time.sleep(1.0)
                    _, check_devs = self.webapi.list_devices_checked()
                    check = self._find_matching_device(check_devs, "soloist")
                    if check and check.get("is_active"):
                        activated = True
                        break
                time.sleep(1.0)
        finally:
            if launched_by_us:
                self.mpris.quit()

        if activated:
            with self._activate_lock:
                self._last_activate_ok_ts = time.monotonic()
        return {
            "ok": activated,
            "deviceId": dev_id,
            "method": "spotify_fallback",
            "closedSpotify": launched_by_us,
        }

    def ensure_soloist_active_async(
        self,
        initial_delay: float = 0.0,
        allow_spotify_fallback: bool = True,
        force: bool = False,
    ) -> None:
        if self.playback_engine not in ("soloist", "auto"):
            return
        with self._activate_lock:
            now = time.monotonic()
            if self._activating_soloist:
                return
            if not force and (now - self._last_activate_ok_ts) < 25.0:
                return
            self._activating_soloist = True

        def worker() -> None:
            try:
                if initial_delay > 0:
                    time.sleep(initial_delay)
                res = self.ensure_soloist_active(
                    allow_spotify_fallback=allow_spotify_fallback,
                    headless_wait_sec=12.0,
                    network_wait_sec=75.0,
                )
                if res.get("ok"):
                    return
                if res.get("reason") in ("engine_not_soloist", "not_authenticated", "soloist_not_configured"):
                    return
                time.sleep(4.0)
                self.ensure_soloist_active(
                    allow_spotify_fallback=allow_spotify_fallback,
                    headless_wait_sec=10.0,
                    network_wait_sec=15.0,
                )
            except Exception:
                pass
            finally:
                with self._activate_lock:
                    self._activating_soloist = False

        threading.Thread(target=worker, daemon=True, name="soloist-auto-activate").start()

    def _remember_device(self, dev_id: str, engine: str) -> None:
        if not dev_id:
            return
        with self._device_cache_lock:
            self._cached_device_id = dev_id
            self._cached_device_engine = engine
            self._cached_device_ts = time.monotonic()

    def _clear_cached_device(self) -> None:
        with self._device_cache_lock:
            self._cached_device_id = ""
            self._cached_device_engine = ""
            self._cached_device_ts = 0.0

    def resolve_playback_device(self, allow_launch: bool = True, force_refresh: bool = False) -> str | None:
        if not self.webapi.is_authenticated():
            return None

        engine = self.playback_engine
        if not force_refresh and engine in ("soloist", "auto") and self.soloist.ws.is_connected():
            ws_logged_in, ws_active = self.soloist.ws.auth_info()
            if ws_logged_in and ws_active:
                with self._device_cache_lock:
                    cid = self._cached_device_id
                    ceng = self._cached_device_engine
                    age = time.monotonic() - self._cached_device_ts
                if cid and ceng == engine and age < 90.0:
                    return cid

        devices = self.webapi.list_devices()
        match = self._find_matching_device(devices, engine)
        if match and match.get("id"):
            dev_id = str(match["id"])
            if engine == "soloist" and not match.get("is_active"):
                try:
                    if self.soloist.ws.is_connected():
                        self.soloist.ws.send_command("activate")
                    self.webapi.transfer_playback(dev_id, play=False)
                except Exception:
                    pass
            self._remember_device(dev_id, engine)
            return dev_id

        if not allow_launch:
            return None

        if engine == "soloist":
            if not self.soloist.is_installed():
                raise RuntimeError(
                    "Spotify Soloist binary was not found on PATH or at ~/.local/bin/soloist. "
                    "Install it following https://developer.spotify.com/documentation/soloist."
                )
            if not self.soloist.has_api_key():
                raise RuntimeError("Set your Spotify Soloist API Key in plugin settings.")
            if not self.soloist.is_running():
                self.soloist.start()
            res = self.ensure_soloist_active(allow_spotify_fallback=True, headless_wait_sec=8.0)
            if res.get("deviceId"):
                dev_id = str(res["deviceId"])
                self._remember_device(dev_id, engine)
                return dev_id
            raise RuntimeError(
                f"Soloist device '{self.soloist.device_name}' is not paired yet. "
                f"Open Spotify on your phone or desktop once and select '{self.soloist.device_name}' in Spotify Connect."
            )

        if engine == "spotify_desktop":
            if not self.auto_launch_spotify and not self.mpris.is_running():
                raise RuntimeError("Official Spotify desktop client is not running (auto-launch is disabled in settings).")
            self._launch_desktop_spotify()
            dev_id = self._wait_for_device("spotify_desktop", timeout_sec=15.0)
            if dev_id:
                return dev_id
            raise RuntimeError("Spotify launched, but the device did not register in Spotify Connect within 15 seconds.")

        if self.soloist.is_installed() and self.soloist.has_api_key():
            if not self.soloist.is_running():
                self.soloist.start()
            dev_id = self._wait_for_device("soloist", timeout_sec=8.0)
            if dev_id:
                return dev_id
        if self.auto_launch_spotify:
            self._launch_desktop_spotify()
            dev_id = self._wait_for_device("spotify_desktop", timeout_sec=15.0)
            if dev_id:
                return dev_id
        return None

    # ── Unified Now-Playing (Soloist real-time WS -> Web API cache) ───────────

    def get_now_playing(self, force: bool = False) -> dict[str, Any]:
        if self._prefer_soloist_ctl():
            ws_snap = self.soloist.ws.get_snapshot()
            if ws_snap is not None and ws_snap.get("active"):
                return ws_snap

        if not self.webapi.is_authenticated():
            return {"active": False}
        now = time.monotonic()
        with self._np_lock:
            snap = dict(self._np_snapshot)
            age = now - self._np_fetched_at
            ttl = 2.5 if snap.get("isPlaying") else 6.0
            need_fetch = force or self._np_fetched_at == 0.0 or age >= ttl

        if need_fetch:
            raw = self.webapi.get_player_state()
            fetched_at = time.monotonic()
            if not raw or not isinstance(raw.get("item"), dict):
                snap = {"active": False, "isPlaying": False, "status": "Stopped"}
            else:
                norm = self.webapi._norm_track(raw.get("item")) or {}
                device = raw.get("device") if isinstance(raw.get("device"), dict) else {}
                repeat_map = {"off": "None", "context": "Playlist", "track": "Track"}
                is_playing = bool(raw.get("is_playing"))
                cover_url = str(norm.get("coverUrl") or "")
                cover_path = self.covers.resolve(cover_url, wait=False)
                snap = {
                    "active": True,
                    "isPlaying": is_playing,
                    "status": "Playing" if is_playing else "Paused",
                    "trackId": str(norm.get("id") or ""),
                    "uri": str(norm.get("uri") or ""),
                    "title": str(norm.get("name") or ""),
                    "artists": str(norm.get("artists") or ""),
                    "album": str(norm.get("album") or ""),
                    "durationMs": int(norm.get("durationMs") or 0),
                    "basePositionMs": int(raw.get("progress_ms") or 0),
                    "positionMs": int(raw.get("progress_ms") or 0),
                    "coverUrl": cover_url,
                    "coverPath": cover_path,
                    "volume": float(device.get("volume_percent", 100)) / 100.0,
                    "shuffle": bool(raw.get("shuffle_state")),
                    "loop": repeat_map.get(str(raw.get("repeat_state", "off")), "None"),
                    "deviceName": str(device.get("name") or ""),
                    "deviceType": str(device.get("type") or ""),
                }
            with self._np_lock:
                self._np_snapshot = snap
                self._np_fetched_at = fetched_at
                age = 0.0
        else:
            if snap.get("coverUrl") and not snap.get("coverPath"):
                snap["coverPath"] = self.covers.resolve(snap["coverUrl"], wait=False)

        if snap.get("active") and snap.get("isPlaying"):
            dur = int(snap.get("durationMs") or 0)
            proj = int(snap.get("basePositionMs", 0) + age * 1000.0)
            snap["positionMs"] = min(proj, dur) if dur > 0 else proj
        return snap

    # ── Library, Search, Queue, Smart Shuffle, Play & Controls ────────────────

    def get_playlists(self) -> dict[str, Any]:
        backend = self.active_backend()
        playlist_count = 0
        album_count = 0
        if backend == "spicetify":
            res = self.bridge.call("playlists")
            items = res.get("playlists") if isinstance(res, dict) else (res or [])
            playlist_count = len(items)
        elif backend == "webapi":
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_pl = pool.submit(self.webapi.get_playlists)
                fut_alb = pool.submit(self.webapi.get_saved_albums)
                pl_items = fut_pl.result()
                try:
                    alb_items = fut_alb.result()
                except Exception:
                    alb_items = []
            playlist_count = len(pl_items)
            album_count = len(alb_items)
            items = []
            seen: set[str] = set()
            for entry in [*pl_items, *alb_items]:
                key = str(entry.get("uri") or entry.get("id") or "")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                items.append(entry)
        else:
            raise RuntimeError("No Spotify backend connected. Connect Spicetify bridge or sign in via Web API.")
        self.enrich_covers(items, wait_first=0)
        return {
            "backend": backend,
            "playlists": items,
            "playlistCount": playlist_count,
            "albumCount": album_count,
        }

    def get_playlist_tracks(self, playlist_id: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        backend = self.active_backend()
        if backend == "spicetify":
            res = self.bridge.call("playlist_tracks", {"id": playlist_id, "limit": limit, "offset": offset})
            tracks = res.get("tracks") or []
            total = int(res.get("total") or len(tracks))
            has_more = bool(res.get("hasMore"))
        elif backend == "webapi":
            res = self.webapi.get_playlist_tracks(playlist_id, limit=limit, offset=offset)
            tracks = res["tracks"]
            total = res["total"]
            has_more = res["hasMore"]
        else:
            raise RuntimeError("No Spotify backend connected.")
        self.enrich_covers(tracks)
        return {"backend": backend, "tracks": tracks, "total": total, "offset": offset, "hasMore": has_more}

    def get_liked(self, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        backend = self.active_backend()
        context_uri = ""
        if backend == "spicetify":
            res = self.bridge.call("liked", {"limit": limit, "offset": offset})
            tracks = res.get("tracks") or []
            total = int(res.get("total") or len(tracks))
            has_more = bool(res.get("hasMore"))
        elif backend == "webapi":
            res = self.webapi.get_liked_tracks(limit=limit, offset=offset)
            tracks = res["tracks"]
            total = res["total"]
            has_more = res["hasMore"]
            context_uri = str(res.get("contextUri") or "")
        else:
            raise RuntimeError("No Spotify backend connected.")
        self.enrich_covers(tracks)
        return {
            "backend": backend,
            "tracks": tracks,
            "total": total,
            "offset": offset,
            "hasMore": has_more,
            "contextUri": context_uri,
        }

    def _should_auto_skip_removed(self, uri: str, status_raw: str) -> bool:
        now = time.monotonic()
        with self._removed_lock:
            cnt = self._removed_queue_uris.get(uri, 0)
            if cnt <= 0:
                return False
            if uri == self._last_auto_skip_uri and (now - self._last_auto_skip_ts) < 1.5:
                return False
            self._last_auto_skip_uri = uri
            self._last_auto_skip_ts = now
            if cnt <= 1:
                self._removed_queue_uris.pop(uri, None)
            else:
                self._removed_queue_uris[uri] = cnt - 1
            self._save_removed_queue_locked()
            return True

    def _on_track_started_smart_shuffle(self, uri: str, _artists: str) -> None:
        if not self.soloist.ws.is_smart_shuffle():
            return
        if self.recommender.on_track_started(uri, self.smart_shuffle_count):
            self._trigger_smart_shuffle_async(count=self.smart_shuffle_count, settle_delay=0.3)

    def _trigger_smart_shuffle_async(self, count: int | None = None, settle_delay: float = 0.0) -> None:
        if not self.webapi.is_authenticated():
            return
        if not self.recommender.try_begin_inject():
            return
        batch = max(1, min(int(count if count is not None else self.smart_shuffle_count), 10))
        threading.Thread(
            target=self._inject_smart_shuffle_worker,
            args=(batch, settle_delay),
            daemon=True,
            name="smart-shuffle",
        ).start()

    def _inject_smart_shuffle_worker(self, count: int, settle_delay: float = 0.0) -> None:
        try:
            if settle_delay > 0:
                time.sleep(settle_delay)
            if not self.soloist.ws.is_smart_shuffle():
                return
            snap = self.soloist.ws.get_snapshot() or self.get_now_playing(force=False)
            current_queue: list[dict[str, Any]] = []
            try:
                qdata = self.webapi.get_queue()
                current_queue = list(qdata.get("queue") or [])
            except Exception:
                pass

            picked = self.recommender.pick_smart_shuffle_uris(
                webapi=self.webapi,
                count=count,
                current_snap=snap or {},
                current_queue=current_queue,
            )
            if not picked:
                return

            added = 0
            for u in picked:
                if not self.soloist.ws.is_smart_shuffle():
                    break
                try:
                    self.add_to_queue(u)
                    self.recommender.record_injected(u)
                    added += 1
                except Exception:
                    pass
            if added > 0:
                self.events.publish("queue_updated", {"source": "smart_shuffle", "added": added})
                time.sleep(0.65)
                self.events.publish("queue_updated", {"source": "smart_shuffle_settled", "added": added})
        finally:
            self.recommender.end_inject()

    def _purge_injected_queue(self) -> None:
        """Auto-skip any tracks previously injected by Smart Shuffle or Track Radio."""
        stale = self.recommender.pop_all_injected_for_purge()
        if stale:
            with self._removed_lock:
                for u in stale:
                    self._removed_queue_uris[u] = self._removed_queue_uris.get(u, 0) + 1
                self._save_removed_queue_locked()

    def search(self, query: str, limit: int = 10, wait_covers: int = 0, rich: bool = False) -> dict[str, Any]:
        backend = self.active_backend()
        artists: list[dict[str, Any]] = []
        albums: list[dict[str, Any]] = []
        if backend == "spicetify":
            res = self.bridge.call("search", {"query": query, "limit": max(limit, 20)})
            tracks = res.get("tracks") or []
            artists = res.get("artists") or []
            albums = res.get("albums") or []
        elif backend == "webapi":
            res = self.webapi.search(query, limit=limit, rich=rich)
            tracks = res["tracks"]
            artists = res.get("artists") or []
            albums = res.get("albums") or []
        else:
            raise RuntimeError("No Spotify backend connected.")
        self.enrich_covers(tracks, wait_first=wait_covers)
        self.enrich_covers(artists, wait_first=0)
        self.enrich_covers(albums, wait_first=0)
        return {"backend": backend, "tracks": tracks, "artists": artists, "albums": albums}

    def get_artist(self, artist_id: str, artist_name: str = "") -> dict[str, Any]:
        if not self.webapi.is_authenticated():
            raise RuntimeError("Artist view requires Spotify Web API authentication.")
        res = self.webapi.get_artist_details(artist_id, artist_name)
        art = res.get("artist")
        if isinstance(art, dict):
            art["coverPath"] = self.covers.resolve(art.get("coverUrl"), wait=False)
        self.enrich_covers(res.get("tracks") or [], wait_first=0)
        self.enrich_covers(res.get("albums") or [], wait_first=0)
        return res

    def get_album(self, album_id: str) -> dict[str, Any]:
        if not self.webapi.is_authenticated():
            raise RuntimeError("Album view requires Spotify Web API authentication.")
        res = self.webapi.get_album_details(album_id)
        alb = res.get("album")
        if isinstance(alb, dict):
            alb["coverPath"] = self.covers.resolve(alb.get("coverUrl"), wait=False)
        self.enrich_covers(res.get("tracks") or [], wait_first=0)
        return res

    def _enqueue_radio_tracks_async(self, uris: list[str]) -> None:
        my_gen = self.recommender.next_radio_generation()

        def worker() -> None:
            time.sleep(0.35)
            added = 0
            for u in uris:
                if not self.recommender.is_current_radio_gen(my_gen):
                    return
                try:
                    self.add_to_queue(u)
                    if not self.recommender.append_radio_injected(my_gen, u):
                        with self._removed_lock:
                            self._removed_queue_uris[u] = self._removed_queue_uris.get(u, 0) + 1
                            self._save_removed_queue_locked()
                        return
                    added += 1
                    time.sleep(0.08)
                except Exception:
                    pass
            if added > 0:
                self.events.publish("queue_updated", {"source": "track_radio", "added": added})

        threading.Thread(target=worker, daemon=True, name="track-radio-queue").start()

    def start_track_radio(
        self,
        uri: str,
        seed_name: str = "",
        seed_artists: str = "",
    ) -> dict[str, Any]:
        seed_uri = SpotifyWebApiClient._normalize_track_uri(uri)
        if not seed_uri or not seed_uri.startswith("spotify:track:"):
            raise RuntimeError("Invalid Spotify track URI for Track Radio.")

        seed_track, mixed = self.recommender.build_track_radio(
            webapi=self.webapi,
            seed_uri=seed_uri,
            seed_name=seed_name,
            seed_artists=seed_artists,
        )
        radio_tracks = [seed_track, *mixed]
        seed_track["coverPath"] = self.covers.resolve(seed_track.get("coverUrl"), wait=False)
        self.enrich_covers(radio_tracks, wait_first=0)

        self.play(uri=seed_uri, album_uri=str(seed_track.get("albumUri") or "") or None, _from_radio=True)
        queue_uris = [str(t["uri"]) for t in mixed[:12] if t.get("uri")]
        if queue_uris:
            self._enqueue_radio_tracks_async(queue_uris)

        return {"ok": True, "seed": seed_track, "tracks": radio_tracks}

    def _current_loop_mode(self) -> str:
        ws_snap = self.soloist.ws.get_snapshot()
        if isinstance(ws_snap, dict) and ws_snap.get("loop"):
            return str(ws_snap["loop"])
        with self._np_lock:
            if self._np_snapshot.get("loop"):
                return str(self._np_snapshot["loop"])
        return "None"

    def get_queue(self) -> dict[str, Any]:
        backend = self.active_backend()
        if backend == "spicetify":
            res = self.bridge.call("queue")
            current = res.get("current")
            queue = res.get("queue") or []
        elif backend == "webapi":
            res = self.webapi.get_queue()
            current = res.get("current")
            queue = res.get("queue") or []
        else:
            raise RuntimeError("No Spotify backend connected.")

        with self._removed_lock:
            rem_counts = dict(self._removed_queue_uris)
        if rem_counts:
            filtered: list[dict[str, Any]] = []
            for item in queue:
                u = str(item.get("uri") or "")
                if u and rem_counts.get(u, 0) > 0:
                    rem_counts[u] -= 1
                    continue
                filtered.append(item)
            queue = filtered

        queue = deduplicate_queue_items(current, queue, loop_mode=self._current_loop_mode())

        if isinstance(current, dict):
            current["coverPath"] = self.covers.resolve(current.get("coverUrl"))
        self.enrich_covers(queue)
        return {"backend": backend, "current": current, "queue": queue}

    def remove_from_queue(self, uri: str) -> dict[str, Any]:
        if not uri:
            raise RuntimeError("Missing track URI")
        backend = self.active_backend()
        if backend == "spicetify" and (self.playback_engine != "soloist" or not self.webapi.is_authenticated()):
            self.bridge.call("queue_remove", {"uri": uri})
            return {"ok": True, "backend": "spicetify"}
        with self._removed_lock:
            self._removed_queue_uris[uri] = self._removed_queue_uris.get(uri, 0) + 1
            self._save_removed_queue_locked()
        return {"ok": True, "backend": "auto-skip"}

    def check_liked(self, uris: list[str]) -> dict[str, bool]:
        clean = [str(u).strip() for u in uris if isinstance(u, str) and str(u).strip()]
        if not clean:
            return {}
        backend = self.active_backend()
        if backend == "spicetify":
            res = self.bridge.call("liked_contains", {"uris": clean})
            raw = res.get("liked") if isinstance(res, dict) else {}
            return {str(k): bool(v) for k, v in raw.items()} if isinstance(raw, dict) else {}
        if backend == "webapi":
            return self.webapi.check_saved_tracks(clean)
        return {}

    def set_liked(self, uri: str, saved: bool) -> dict[str, Any]:
        u = SpotifyWebApiClient._normalize_track_uri(uri)
        if not u:
            raise RuntimeError("Missing track URI")
        backend = self.active_backend()
        if backend == "spicetify":
            self.bridge.call("liked_add" if saved else "liked_remove", {"uri": u})
            return {"ok": True, "uri": u, "saved": bool(saved), "backend": "spicetify"}
        if backend == "webapi":
            self.webapi.set_track_saved(u, bool(saved))
            return {"ok": True, "uri": u, "saved": bool(saved), "backend": "webapi"}
        raise RuntimeError("No Spotify backend connected.")

    def _prefer_soloist_ctl(self) -> bool:
        return self.playback_engine in ("soloist", "auto") and self.soloist.is_running()

    def _prefer_local_mpris(self) -> bool:
        if self.playback_engine == "soloist":
            return False
        if self.playback_engine == "spotify_desktop":
            return self.mpris.is_running()
        return self.mpris.is_running() and not self.soloist.is_running()

    def add_to_queue(self, uri: str) -> dict[str, Any]:
        backend = self.active_backend()
        if backend == "spicetify" and (self.playback_engine != "soloist" or not self.webapi.is_authenticated()):
            self.bridge.call("queue_add", {"uri": uri})
            return {"ok": True, "backend": "spicetify"}
        if self._prefer_soloist_ctl():
            ok, _ = self.soloist.ctl("add-to-queue", uri)
            if ok:
                return {"ok": True, "backend": "soloist"}
        if self.webapi.is_authenticated():
            dev_id = self.resolve_playback_device(allow_launch=True)
            self.webapi.add_to_queue(uri, device_id=dev_id)
            return {"ok": True, "backend": "webapi", "deviceId": dev_id}
        raise RuntimeError("No Spotify backend connected.")

    def play(
        self,
        uri: str | None = None,
        context_uri: str | None = None,
        album_uri: str | None = None,
        uris: list[str] | None = None,
        _from_radio: bool = False,
    ) -> dict[str, Any]:
        with self._play_lock:
            self._play_gen += 1
            my_gen = self._play_gen
        if uri and uri.startswith("spotify:track:"):
            self.soloist.ws.set_expected_track(uri, ttl=5.0)
        if not _from_radio:
            self._purge_injected_queue()
        if uri:
            with self._removed_lock:
                if self._removed_queue_uris.pop(uri, None) is not None:
                    self._save_removed_queue_locked()
        backend = self.active_backend()
        if backend == "spicetify" and (self.playback_engine != "soloist" or not self.webapi.is_authenticated()):
            if self._play_gen != my_gen:
                return {"ok": True, "superseded": True}
            self.bridge.call("play", {"uri": uri or "", "contextUri": context_uri or ""})
            self.invalidate_now_playing()
            return {"ok": True, "backend": "spicetify"}

        # Preserve album context via Web API when `album_uri` is available so single-track clicks
        # from Search/Artist/Queue do not create a degenerate 1-track repeat loop in Spotify's queue.
        has_album_ctx = bool(album_uri and self.webapi.is_authenticated())
        if self._prefer_soloist_ctl():
            ws_logged_in, _ = self.soloist.ws.auth_info()
            if not ws_logged_in and self.soloist.needs_login_restart():
                self.ensure_soloist_active(allow_spotify_fallback=True, headless_wait_sec=8.0, network_wait_sec=5.0)
                ws_logged_in, _ = self.soloist.ws.auth_info()
            if self._play_gen != my_gen:
                return {"ok": True, "superseded": True}
            if ws_logged_in and uri and not uri.endswith(":collection") and not context_uri and not uris and not has_album_ctx:
                if self.soloist.ws.send_command("play", uri=uri):
                    self.invalidate_now_playing()
                    return {"ok": True, "backend": "soloist-ws"}
                ok, _ = self.soloist.ctl("play", uri)
                if ok:
                    self.invalidate_now_playing()
                    return {"ok": True, "backend": "soloist"}

        if self.webapi.is_authenticated():
            dev_id = self.resolve_playback_device(allow_launch=True)
            if self._play_gen != my_gen:
                return {"ok": True, "superseded": True}
            try:
                self.webapi.play(
                    uri=uri,
                    context_uri=context_uri,
                    device_id=dev_id,
                    album_uri=album_uri,
                    uris=uris,
                )
            except RuntimeError as exc:
                if self._play_gen != my_gen:
                    return {"ok": True, "superseded": True}
                if "404" in str(exc) or "403" in str(exc):
                    self._clear_cached_device()
                    fresh_dev = self.resolve_playback_device(allow_launch=True, force_refresh=True)
                    if self._play_gen != my_gen:
                        return {"ok": True, "superseded": True}
                    if fresh_dev and fresh_dev != dev_id:
                        self.webapi.play(
                            uri=uri,
                            context_uri=context_uri,
                            device_id=fresh_dev,
                            album_uri=album_uri,
                            uris=uris,
                        )
                        dev_id = fresh_dev
                    else:
                        raise
                else:
                    raise
            self.invalidate_now_playing()
            return {"ok": True, "backend": "webapi", "deviceId": dev_id}

        target = uri or context_uri
        if target and self.mpris.is_running() and self.mpris.open_uri(target):
            return {"ok": True, "backend": "mpris"}
        raise RuntimeError("No Spotify backend connected.")

    def player_action(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        use_mpris = self._prefer_local_mpris()
        use_soloist = self._prefer_soloist_ctl()

        if action == "launch_spotify":
            self._launch_desktop_spotify()
            return {"ok": True}

        if action == "toggle":
            if use_mpris and self.mpris.call("PlayPause"):
                return {"ok": True, "via": "mpris"}
            if use_soloist and self.soloist.ws.is_connected():
                ws_snap = self.soloist.ws.get_snapshot()
                if ws_snap and ws_snap.get("active"):
                    cmd = "pause" if ws_snap.get("isPlaying") else "play"
                    if self.soloist.ws.send_command(cmd):
                        return {"ok": True, "via": "soloist-ws"}
            np = self.get_now_playing(force=True)
            if use_soloist:
                ok, _ = self.soloist.ctl("pause" if np.get("isPlaying") else "play")
                if ok:
                    self.invalidate_now_playing()
                    return {"ok": True, "via": "soloist"}
            if self.webapi.is_authenticated():
                dev_id = self.resolve_playback_device(allow_launch=(not np.get("isPlaying")))
                query = {"device_id": dev_id} if dev_id else None
                want_pause = bool(np.get("isPlaying"))
                endpoint = "/me/player/pause" if want_pause else "/me/player/play"
                try:
                    self.webapi.request("PUT", endpoint, query)
                except RuntimeError as exc:
                    if "403" in str(exc) and "Restriction violated" in str(exc):
                        fresh = self.webapi.get_player_state()
                        fresh_playing = bool(fresh.get("is_playing")) if fresh else None
                        if fresh_playing is not None and fresh_playing == (not want_pause):
                            self.invalidate_now_playing()
                            return {"ok": True, "via": "webapi-synced"}
                        if dev_id:
                            try:
                                self.webapi.transfer_playback(dev_id, play=(not want_pause))
                                self.invalidate_now_playing()
                                return {"ok": True, "via": "webapi-transfer"}
                            except Exception:
                                pass
                    raise
                self.invalidate_now_playing()
                return {"ok": True, "via": "webapi"}

        elif action == "next":
            if use_mpris and self.mpris.call("Next"):
                return {"ok": True, "via": "mpris"}
            if use_soloist:
                if self.soloist.ws.send_command("skip_next"):
                    return {"ok": True, "via": "soloist-ws"}
                ok, _ = self.soloist.ctl("next")
                if ok:
                    self.invalidate_now_playing()
                    return {"ok": True, "via": "soloist"}
            if self.webapi.is_authenticated():
                dev_id = self.resolve_playback_device(allow_launch=False)
                self.webapi.request("POST", "/me/player/next", {"device_id": dev_id} if dev_id else None)
                self.invalidate_now_playing()
                return {"ok": True, "via": "webapi"}

        elif action == "previous":
            if use_mpris and self.mpris.call("Previous"):
                return {"ok": True, "via": "mpris"}
            if use_soloist:
                if self.soloist.ws.send_command("skip_prev"):
                    return {"ok": True, "via": "soloist-ws"}
                ok, _ = self.soloist.ctl("prev")
                if ok:
                    self.invalidate_now_playing()
                    return {"ok": True, "via": "soloist"}
            if self.webapi.is_authenticated():
                dev_id = self.resolve_playback_device(allow_launch=False)
                q_prev = {"device_id": dev_id} if dev_id else None
                try:
                    self.webapi.request("POST", "/me/player/previous", q_prev)
                except RuntimeError as exc:
                    if "403" in str(exc) and "Restriction violated" in str(exc):
                        q_seek: dict[str, Any] = {"position_ms": 0}
                        if dev_id:
                            q_seek["device_id"] = dev_id
                        try:
                            self.webapi.request("PUT", "/me/player/seek", q_seek)
                            self.invalidate_now_playing()
                            return {"ok": True, "via": "webapi-restart"}
                        except Exception:
                            pass
                    raise
                self.invalidate_now_playing()
                return {"ok": True, "via": "webapi"}

        elif action == "seek":
            pos_ms = max(0, int(payload.get("positionMs", 0)))
            tid = payload.get("trackId")
            if use_mpris and self.mpris.seek_ms(pos_ms, tid):
                return {"ok": True, "via": "mpris"}
            if use_soloist:
                if self.soloist.ws.send_command("seek", position_ms=pos_ms):
                    with self.soloist.ws._lock:
                        if self.soloist.ws._snapshot:
                            self.soloist.ws._snapshot["basePositionMs"] = pos_ms
                            self.soloist.ws._snapshot["positionMs"] = pos_ms
                            self.soloist.ws._snapshot_mono = time.monotonic()
                            push_snap = self.soloist.ws._project_locked()
                        else:
                            push_snap = None
                    if push_snap is not None:
                        self.events.publish("now_playing", push_snap)
                    return {"ok": True, "via": "soloist-ws"}
                ok, _ = self.soloist.ctl("seek", str(pos_ms))
                if ok:
                    self.invalidate_now_playing()
                    return {"ok": True, "via": "soloist"}
            if self.bridge.is_connected() and self.playback_engine != "soloist":
                self.bridge.call("seek", {"positionMs": pos_ms})
                return {"ok": True, "via": "spicetify"}
            if self.webapi.is_authenticated():
                dev_id = self.resolve_playback_device(allow_launch=False)
                q: dict[str, Any] = {"position_ms": pos_ms}
                if dev_id:
                    q["device_id"] = dev_id
                self.webapi.request("PUT", "/me/player/seek", q)
                self.invalidate_now_playing()
                return {"ok": True, "via": "webapi"}

        elif action == "volume":
            vol = max(0.0, min(1.0, float(payload.get("volume", 1.0))))
            pct = int(round(vol * 100))
            if use_soloist:
                if self.soloist.ws.send_command("set_volume", volume=pct):
                    with self.soloist.ws._lock:
                        if self.soloist.ws._snapshot:
                            self.soloist.ws._snapshot["volume"] = vol
                            push_snap = self.soloist.ws._project_locked()
                        else:
                            push_snap = None
                    if push_snap is not None:
                        self.events.publish("now_playing", push_snap)
                    return {"ok": True, "via": "soloist-ws"}
                ok, _ = self.soloist.ctl("volume", str(pct))
                if ok:
                    self.invalidate_now_playing()
                    return {"ok": True, "via": "soloist"}
            if self.bridge.is_connected() and self.playback_engine != "soloist":
                self.bridge.call("volume", {"volume": vol})
                return {"ok": True, "via": "spicetify"}
            if use_mpris and self.mpris.set_prop("Volume", "d", f"{vol:.4f}"):
                return {"ok": True, "via": "mpris"}
            if self.webapi.is_authenticated():
                dev_id = self.resolve_playback_device(allow_launch=False)
                q = {"volume_percent": pct}
                if dev_id:
                    q["device_id"] = dev_id
                self.webapi.request("PUT", "/me/player/volume", q)
                self.invalidate_now_playing()
                return {"ok": True, "via": "webapi"}

        elif action == "shuffle":
            raw_mode = str(payload.get("mode") or "").lower()
            if raw_mode in ("off", "on", "smart"):
                shuf_mode = raw_mode
            else:
                shuf_mode = "on" if bool(payload.get("enabled", False)) else "off"
            st = shuf_mode in ("on", "smart")
            smart = shuf_mode == "smart"
            self.soloist.ws.set_smart_shuffle(smart)
            if not smart:
                self.recommender.reset_counter()
                self._purge_injected_queue()
                self.events.publish("queue_updated", {"source": "shuffle_purge"})

            if use_soloist:
                if self.soloist.ws.send_command("set_shuffle", enabled=st):
                    with self.soloist.ws._lock:
                        if self.soloist.ws._snapshot:
                            self.soloist.ws._snapshot["shuffle"] = st
                            self.soloist.ws._snapshot["shuffleMode"] = shuf_mode
                            push_snap = self.soloist.ws._project_locked()
                        else:
                            push_snap = None
                    if push_snap is not None:
                        self.events.publish("now_playing", push_snap)
                    if smart:
                        self._trigger_smart_shuffle_async()
                    return {"ok": True, "via": "soloist-ws", "mode": shuf_mode}
                ok, _ = self.soloist.ctl("shuffle", "on" if st else "off")
                if ok:
                    self.invalidate_now_playing()
                    if smart:
                        self._trigger_smart_shuffle_async()
                    return {"ok": True, "via": "soloist", "mode": shuf_mode}
            if self.bridge.is_connected() and self.playback_engine != "soloist":
                self.bridge.call("shuffle", {"enabled": st, "mode": shuf_mode})
                return {"ok": True, "via": "spicetify", "mode": shuf_mode}
            if use_mpris and self.mpris.set_prop("Shuffle", "b", "true" if st else "false"):
                if smart:
                    self._trigger_smart_shuffle_async()
                return {"ok": True, "via": "mpris", "mode": shuf_mode}
            if self.webapi.is_authenticated():
                dev_id = self.resolve_playback_device(allow_launch=False)
                q = {"state": "true" if st else "false"}
                if dev_id:
                    q["device_id"] = dev_id
                self.webapi.request("PUT", "/me/player/shuffle", q)
                self.invalidate_now_playing()
                if smart:
                    self._trigger_smart_shuffle_async()
                return {"ok": True, "via": "webapi", "mode": shuf_mode}

        elif action == "loop":
            mode = str(payload.get("mode", "None"))
            api_map = {"None": "off", "Playlist": "context", "Track": "track"}
            if use_soloist:
                ws_ok = False
                if mode == "Track":
                    ws_ok = self.soloist.ws.send_command("set_repeat_track", enabled=True)
                elif mode == "Playlist":
                    ok1 = self.soloist.ws.send_command("set_repeat_track", enabled=False)
                    ok2 = self.soloist.ws.send_command("set_repeat_context", enabled=True)
                    ws_ok = ok1 and ok2
                else:
                    ok1 = self.soloist.ws.send_command("set_repeat_track", enabled=False)
                    ok2 = self.soloist.ws.send_command("set_repeat_context", enabled=False)
                    ws_ok = ok1 and ok2
                if ws_ok:
                    with self.soloist.ws._lock:
                        if self.soloist.ws._snapshot:
                            self.soloist.ws._snapshot["loop"] = mode
                            push_snap = self.soloist.ws._project_locked()
                        else:
                            push_snap = None
                    if push_snap is not None:
                        self.events.publish("now_playing", push_snap)
                    return {"ok": True, "via": "soloist-ws", "mode": mode}
                ok, _ = self.soloist.ctl("repeat", api_map.get(mode, "off"))
                if ok:
                    self.invalidate_now_playing()
                    return {"ok": True, "via": "soloist", "mode": mode}
            if self.bridge.is_connected() and self.playback_engine != "soloist":
                self.bridge.call("repeat", {"mode": mode})
                return {"ok": True, "via": "spicetify", "mode": mode}
            if use_mpris and self.mpris.set_prop("LoopStatus", "s", mode):
                return {"ok": True, "via": "mpris", "mode": mode}
            if self.webapi.is_authenticated():
                dev_id = self.resolve_playback_device(allow_launch=False)
                q = {"state": api_map.get(mode, "off")}
                if dev_id:
                    q["device_id"] = dev_id
                self.webapi.request("PUT", "/me/player/repeat", q)
                self.invalidate_now_playing()
                return {"ok": True, "via": "webapi", "mode": mode}

        return {"ok": False, "error": f"Could not perform action '{action}'"}


def make_handler(state: SpotifyDaemonState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, code: int, title: str, message: str, ok: bool) -> None:
            accent = "#22c55e" if ok else "#ef4444"
            body = f"""<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>
<style>body{{font-family:system-ui,sans-serif;background:#111;color:#eee;display:flex;align-items:center;
justify-content:center;height:100vh;margin:0}}main{{background:#1b1b1f;padding:28px 36px;border-radius:16px;
border:1px solid {accent};max-width:460px;text-align:center}}h1{{margin:0 0 10px;color:{accent};font-size:20px}}
p{{margin:0;line-height:1.5;color:#ccc}}</style></head><body><main><h1>{html.escape(title)}</h1>
<p>{html.escape(message)}</p></main></body></html>""".encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 256 * 1024))
            try:
                val = json.loads(raw.decode("utf-8"))
                return val if isinstance(val, dict) else {}
            except ValueError:
                return {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            def q(name: str, default: str = "") -> str:
                vals = qs.get(name)
                return vals[0] if vals else default

            if path == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
                state.bridge.accept_websocket(self.connection, self.headers)
                return

            if path == "/auth/callback":
                err = q("error")
                if err:
                    self._send_html(400, "Spotify Login Cancelled", f"Spotify returned: {err}", False)
                    return
                code = q("code")
                st = q("state")
                ok, msg = state.webapi.finish_pkce_callback(code, st)
                self._send_html(200 if ok else 400, "Noctalia Spotify Player", msg, ok)
                return

            try:
                if path == "/api/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    snap = state.soloist.ws.get_snapshot()
                    if snap is not None:
                        init_line = json.dumps({"event": "now_playing", "data": snap}, ensure_ascii=False)
                        self.wfile.write((init_line + "\n").encode("utf-8"))
                        self.wfile.flush()
                    sub = state.events.subscribe()
                    cond, q_lines = sub
                    try:
                        while True:
                            with cond:
                                if not q_lines:
                                    cond.wait(timeout=20.0)
                                batch = list(q_lines)
                                q_lines.clear()
                            if not batch:
                                self.wfile.write(b'{"event":"ping"}\n')
                                self.wfile.flush()
                                continue
                            for ln in batch:
                                self.wfile.write((ln + "\n").encode("utf-8"))
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        state.events.unsubscribe(sub)
                    return
                if path == "/api/status":
                    self._send_json(200, state.status_payload())
                elif path == "/api/now-playing":
                    self._send_json(200, state.get_now_playing(force=(q("force") == "1")))
                elif path == "/api/devices":
                    self._send_json(200, {"devices": state.webapi.list_devices() if state.webapi.is_authenticated() else []})
                elif path == "/api/playlists":
                    self._send_json(200, state.get_playlists())
                elif path == "/api/playlist":
                    pid = q("id")
                    if not pid:
                        self._send_json(400, {"error": "Missing playlist id"})
                        return
                    limit = int(q("limit", "50") or 50)
                    offset = int(q("offset", "0") or 0)
                    self._send_json(200, state.get_playlist_tracks(pid, limit=limit, offset=offset))
                elif path == "/api/liked":
                    limit = int(q("limit", "50") or 50)
                    offset = int(q("offset", "0") or 0)
                    self._send_json(200, state.get_liked(limit=limit, offset=offset))
                elif path == "/api/search":
                    query = q("q").strip()
                    if not query:
                        self._send_json(200, {"backend": state.active_backend(), "tracks": [], "artists": [], "albums": []})
                        return
                    limit = int(q("limit", "10") or 10)
                    wait_covers = int(q("wait_covers", "0") or 0)
                    rich = q("rich") == "1"
                    self._send_json(200, state.search(query, limit=limit, wait_covers=wait_covers, rich=rich))
                elif path == "/api/artist":
                    aid = q("id").strip()
                    if not aid:
                        self._send_json(400, {"error": "Missing artist id"})
                        return
                    self._send_json(200, state.get_artist(aid, q("name").strip()))
                elif path == "/api/album":
                    alid = q("id").strip()
                    if not alid:
                        self._send_json(400, {"error": "Missing album id"})
                        return
                    self._send_json(200, state.get_album(alid))
                elif path == "/api/queue":
                    self._send_json(200, state.get_queue())
                elif path == "/api/lyrics":
                    res = state.lyrics.get_lyrics(
                        title=q("title"),
                        artist=q("artist"),
                        album=q("album"),
                        duration_ms=int(q("duration_ms", "0") or 0),
                        track_id=q("track_id"),
                        bridge=state.bridge,
                    )
                    self._send_json(200, res)
                elif path == "/api/cover":
                    local = state.covers.resolve(q("url"), wait=True)
                    self._send_json(200, {"path": local})
                else:
                    self._send_json(404, {"error": "Not found"})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()
            try:
                if path == "/api/config":
                    if "mode" in body and body["mode"] in ("auto", "spicetify", "webapi"):
                        state.mode = body["mode"]
                    if "clientId" in body and isinstance(body["clientId"], str):
                        state.webapi.set_client_id(body["clientId"])
                    if "playbackEngine" in body and body["playbackEngine"] in ("soloist", "spotify_desktop", "auto"):
                        state.playback_engine = body["playbackEngine"]
                    if "autoLaunchSpotify" in body:
                        state.auto_launch_spotify = bool(body["autoLaunchSpotify"])
                    if "smartShuffleCount" in body and isinstance(body["smartShuffleCount"], (int, float)):
                        state.smart_shuffle_count = max(1, min(int(body["smartShuffleCount"]), 10))
                    state.soloist.configure(
                        device_name=body.get("soloistName") if isinstance(body.get("soloistName"), str) else None,
                        api_key=body.get("soloistApiKey") if isinstance(body.get("soloistApiKey"), str) else None,
                    )
                    if state.playback_engine == "spotify_desktop" and state.soloist.is_running():
                        state.soloist.stop()
                    else:
                        state.maybe_autostart_soloist()
                        if state.port > 0:
                            state.ensure_soloist_active_async(initial_delay=1.5, allow_spotify_fallback=True)
                    self._send_json(200, state.status_payload())
                elif path == "/api/soloist/start":
                    info = state.soloist.start()
                    if state.port > 0:
                        state.ensure_soloist_active_async(initial_delay=1.0, allow_spotify_fallback=True)
                    self._send_json(200, info)
                elif path == "/api/soloist/activate":
                    res = state.ensure_soloist_active(
                        allow_spotify_fallback=bool(body.get("allowSpotifyFallback", True)),
                        headless_wait_sec=float(body.get("waitSec", 8.0)),
                    )
                    self._send_json(200, res)
                elif path == "/api/soloist/stop":
                    state.soloist.stop()
                    self._send_json(200, state.soloist.info())
                elif path == "/api/covers/resolve":
                    urls = body.get("urls") if isinstance(body.get("urls"), list) else []
                    paths: dict[str, str] = {}
                    for u in urls[:200]:
                        if isinstance(u, str) and u:
                            p = state.covers.resolve(u, wait=False)
                            if p:
                                paths[u] = p
                    self._send_json(200, {"paths": paths})
                elif path == "/api/open-url":
                    target_url = str(body.get("url") or "")
                    if target_url.startswith("https://") or target_url.startswith("http://"):
                        try:
                            subprocess.Popen(
                                ["xdg-open", target_url],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                        except Exception:
                            webbrowser.open(target_url)
                        self._send_json(200, {"ok": True})
                    else:
                        self._send_json(400, {"error": "Invalid URL"})
                elif path == "/api/play":
                    uris_param = body.get("uris") if isinstance(body.get("uris"), list) else None
                    self._send_json(
                        200,
                        state.play(
                            body.get("uri"),
                            body.get("contextUri"),
                            body.get("albumUri"),
                            uris=uris_param,
                        ),
                    )
                elif path == "/api/queue/add":
                    uri = str(body.get("uri") or "")
                    if not uri:
                        self._send_json(400, {"error": "Missing uri"})
                        return
                    self._send_json(200, state.add_to_queue(uri))
                elif path == "/api/queue/remove":
                    uri = str(body.get("uri") or "")
                    if not uri:
                        self._send_json(400, {"error": "Missing uri"})
                        return
                    self._send_json(200, state.remove_from_queue(uri))
                elif path == "/api/liked/contains":
                    uris = body.get("uris") if isinstance(body.get("uris"), list) else []
                    self._send_json(200, {"ok": True, "liked": state.check_liked(uris)})
                elif path == "/api/liked/toggle":
                    uri = str(body.get("uri") or "")
                    if not uri:
                        self._send_json(400, {"error": "Missing uri"})
                        return
                    self._send_json(200, state.set_liked(uri, bool(body.get("saved", True))))
                elif path == "/api/radio/track":
                    uri = str(body.get("uri") or "")
                    if not uri:
                        self._send_json(400, {"error": "Missing uri"})
                        return
                    self._send_json(
                        200,
                        state.start_track_radio(
                            uri,
                            seed_name=str(body.get("name") or ""),
                            seed_artists=str(body.get("artists") or ""),
                        ),
                    )
                elif path == "/api/player":
                    self._send_json(200, state.player_action(str(body.get("action") or ""), body))
                elif path == "/api/auth/start":
                    self._send_json(200, state.webapi.start_pkce_auth(body.get("clientId")))
                elif path == "/api/auth/logout":
                    state.webapi.logout()
                    self._send_json(200, {"ok": True})
                elif path == "/api/shutdown":
                    self._send_json(200, {"ok": True})
                    state.close()
                    if state.server is not None:
                        threading.Thread(target=state.server.shutdown, daemon=True).start()
                else:
                    self._send_json(404, {"error": "Not found"})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})

    return Handler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> int:
    parser = argparse.ArgumentParser(description="Noctalia Spotify Player local daemon")
    parser.add_argument("--port", type=int, default=19731)
    parser.add_argument("--mode", default="auto", choices=["auto", "spicetify", "webapi"])
    parser.add_argument("--client-id", default="")
    parser.add_argument("--playback-engine", default="soloist", choices=["soloist", "spotify_desktop", "auto"])
    parser.add_argument("--soloist-name", default="Noctalia")
    parser.add_argument("--soloist-api-key", default="")
    parser.add_argument("--auto-launch-spotify", default="true")
    parser.add_argument("--smart-shuffle-count", type=int, default=3)
    parser.add_argument(
        "--data-dir",
        default=str(Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "noctalia-spotify-player"),
    )
    parser.add_argument(
        "--cache-dir",
        default=str(Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "noctalia-spotify-player"),
    )
    args = parser.parse_args()

    state = SpotifyDaemonState(
        data_dir=Path(args.data_dir),
        cache_dir=Path(args.cache_dir),
        port=args.port,
        mode=args.mode,
        client_id=args.client_id,
        playback_engine=args.playback_engine,
        soloist_name=args.soloist_name,
        soloist_api_key=args.soloist_api_key,
        auto_launch_spotify=(str(args.auto_launch_spotify).lower() != "false"),
        smart_shuffle_count=args.smart_shuffle_count,
    )

    try:
        server = ReusableThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    except OSError as exc:
        print(f"spotify_daemon: bind 127.0.0.1:{args.port} failed: {exc}", file=sys.stderr)
        return 1

    state.server = server

    def handle_sig(_signum: int, _frame: Any) -> None:
        state.close()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        state.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
