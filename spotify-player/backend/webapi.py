"""Spotify Web API OAuth 2.0 PKCE client with resilient retry and library helpers."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import secrets
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from storage import atomic_write_json, read_json

SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_SCOPES = " ".join([
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "user-read-recently-played",
    "playlist-read-private",
    "playlist-read-collaborative",
    "user-library-read",
    "user-library-modify",
    "user-top-read",
])


class SpotifyWebApiClient:
    """Official Spotify Web API client with built-in OAuth 2.0 PKCE auth."""

    def __init__(self, data_dir: Path, port: int) -> None:
        self.data_dir = data_dir
        self.port = port
        self.token_path = data_dir / "webapi_tokens.json"
        self.config_path = data_dir / "webapi_config.json"
        self._user_id = ""
        self._lock = threading.Lock()
        self._token_lock = threading.Lock()
        self._tokens: dict[str, Any] = read_json(self.token_path) or {}
        self._cfg: dict[str, Any] = read_json(self.config_path) or {}
        self._pending_auth: dict[str, Any] | None = None
        self._rate_limit_until = 0.0

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.port}/auth/callback"

    def set_client_id(self, client_id: str) -> None:
        cid = client_id.strip()
        with self._lock:
            if cid and cid != self._cfg.get("client_id"):
                self._cfg["client_id"] = cid
                atomic_write_json(self.config_path, self._cfg, private=True)

    def get_client_id(self) -> str:
        with self._lock:
            return str(self._cfg.get("client_id") or "").strip()

    def is_authenticated(self) -> bool:
        with self._lock:
            return bool(self._tokens.get("refresh_token") or self._tokens.get("access_token"))

    def logout(self) -> None:
        with self._lock:
            self._tokens = {}
            try:
                self.token_path.unlink()
            except OSError:
                pass

    def start_pkce_auth(self, client_id: str | None = None) -> dict[str, Any]:
        if client_id:
            self.set_client_id(client_id)
        cid = self.get_client_id()
        if not cid:
            raise RuntimeError("Spotify Client ID is not configured")
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).decode("ascii").rstrip("=")
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii")).digest()
        ).decode("ascii").rstrip("=")
        state = secrets.token_urlsafe(16)
        with self._lock:
            self._pending_auth = {
                "verifier": verifier,
                "state": state,
                "client_id": cid,
                "created_at": time.time(),
            }
        params = urllib.parse.urlencode({
            "client_id": cid,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
            "state": state,
            "scope": SPOTIFY_SCOPES,
        })
        auth_url = f"{SPOTIFY_AUTH_URL}?{params}"
        opened = False
        try:
            subprocess.Popen(
                ["xdg-open", auth_url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            opened = True
        except Exception:
            try:
                opened = webbrowser.open(auth_url)
            except Exception:
                opened = False
        return {"authUrl": auth_url, "redirectUri": self.redirect_uri, "opened": opened}

    @staticmethod
    def _is_transient_transport_error(exc: BaseException) -> bool:
        if isinstance(exc, urllib.error.HTTPError):
            return False
        return isinstance(
            exc,
            (
                urllib.error.URLError,
                ssl.SSLError,
                TimeoutError,
                socket.timeout,
                ConnectionError,
                http.client.HTTPException,
                OSError,
            ),
        )

    def _urlopen_with_retry(
        self,
        req: urllib.request.Request,
        timeout: float = 12.0,
        retries: int = 4,
        retry_5xx: bool = False,
    ) -> tuple[int, bytes]:
        last_exc: BaseException | None = None
        attempts = max(1, int(retries))
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return int(resp.status), resp.read()
            except urllib.error.HTTPError as exc:
                if retry_5xx and exc.code in (500, 502, 503, 504) and attempt < attempts - 1:
                    last_exc = exc
                    time.sleep(0.45 * (2 ** attempt))
                    continue
                raise
            except Exception as exc:
                if self._is_transient_transport_error(exc):
                    last_exc = exc
                    if attempt < attempts - 1:
                        time.sleep(0.45 * (2 ** attempt))
                        continue
                    raise RuntimeError(
                        "Temporary network/VPN interruption while connecting to Spotify. Retrying..."
                    ) from exc
                raise
        raise RuntimeError(
            f"Temporary network/VPN interruption while connecting to Spotify: {last_exc}"
        )

    def finish_pkce_callback(self, code: str, state: str) -> tuple[bool, str]:
        with self._lock:
            pending = self._pending_auth
            self._pending_auth = None
        if not pending or pending.get("state") != state:
            return False, "Invalid or expired OAuth state. Please start login again from Noctalia."
        body = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": pending["client_id"],
            "code_verifier": pending["verifier"],
        }).encode("utf-8")
        req = urllib.request.Request(
            SPOTIFY_TOKEN_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            _, raw = self._urlopen_with_retry(req, timeout=12, retries=3, retry_5xx=True)
            token_data = json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            return False, f"Spotify token exchange failed ({exc.code}): {err_body}"
        except Exception as exc:
            return False, f"Token exchange failed: {exc}"

        expires_in = int(token_data.get("expires_in", 3600))
        saved = {
            "access_token": token_data.get("access_token", ""),
            "refresh_token": token_data.get("refresh_token", ""),
            "expires_at": time.time() + expires_in,
            "client_id": pending["client_id"],
            "scope": token_data.get("scope", ""),
        }
        with self._lock:
            self._tokens = saved
            atomic_write_json(self.token_path, saved, private=True)
        return True, "Spotify connected! You can close this tab and return to Noctalia."

    def _get_access_token(self) -> str:
        with self._lock:
            tokens = dict(self._tokens)
        access = tokens.get("access_token")
        expires_at = float(tokens.get("expires_at") or 0)
        if access and time.time() < expires_at - 45:
            return access

        with self._token_lock:
            with self._lock:
                tokens = dict(self._tokens)
            access = tokens.get("access_token")
            expires_at = float(tokens.get("expires_at") or 0)
            if access and time.time() < expires_at - 45:
                return access
            refresh = tokens.get("refresh_token")
            cid = tokens.get("client_id") or self.get_client_id()
            if not refresh or not cid:
                raise RuntimeError("Not authenticated with Spotify Web API")
            body = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": cid,
            }).encode("utf-8")
            req = urllib.request.Request(
                SPOTIFY_TOKEN_URL,
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            try:
                _, raw = self._urlopen_with_retry(req, timeout=12, retries=4, retry_5xx=True)
                data = json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Token refresh failed ({exc.code}): {detail}") from exc
            new_tokens = {
                "access_token": data["access_token"],
                "refresh_token": data.get("refresh_token") or refresh,
                "expires_at": time.time() + int(data.get("expires_in", 3600)),
                "client_id": cid,
                "scope": data.get("scope") or tokens.get("scope", ""),
            }
            with self._lock:
                self._tokens = new_tokens
                atomic_write_json(self.token_path, new_tokens, private=True)
            return new_tokens["access_token"]

    def request(
        self,
        method: str,
        path: str,
        query: dict[str, Any] | None = None,
        json_body: Any = None,
    ) -> Any:
        now = time.time()
        if now < self._rate_limit_until:
            wait_s = max(1, int(self._rate_limit_until - now))
            raise RuntimeError(f"Spotify API rate-limited; retry in {wait_s}s")

        token = self._get_access_token()
        url = f"{SPOTIFY_API}{path}"
        if query:
            qs = urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
            if qs:
                url = f"{url}?{qs}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method in ("PUT", "POST"):
            data = b""

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        is_get = method.upper() == "GET"
        try:
            status_code, raw = self._urlopen_with_retry(
                req,
                timeout=12,
                retries=4 if is_get else 3,
                retry_5xx=is_get,
            )
            if status_code == 204 or not raw or not raw.strip():
                return {}
            text = raw.decode("utf-8", errors="replace").strip()
            try:
                return json.loads(text)
            except ValueError:
                return {"ok": True, "raw": text}
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                retry_after = exc.headers.get("Retry-After", "10")
                try:
                    delay = max(1, int(retry_after))
                except ValueError:
                    delay = 10
                self._rate_limit_until = time.time() + delay
                raise RuntimeError(f"Spotify API rate-limited; retry in {delay}s") from exc
            err_text = exc.read().decode("utf-8", errors="replace")
            try:
                err_msg = json.loads(err_text).get("error", {}).get("message") or err_text
            except ValueError:
                err_msg = err_text or f"HTTP {exc.code}"
            raise RuntimeError(f"Spotify API {exc.code}: {err_msg}") from exc

    def list_devices_checked(self) -> tuple[bool, list[dict[str, Any]]]:
        try:
            data = self.request("GET", "/me/player/devices")
            return True, list(data.get("devices") or [])
        except Exception:
            return False, []

    def list_devices(self) -> list[dict[str, Any]]:
        _, devs = self.list_devices_checked()
        return devs

    def get_player_state(self) -> dict[str, Any]:
        try:
            data = self.request("GET", "/me/player")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _pick_cover_url(images: list[Any]) -> str:
        if not images:
            return ""
        valid = [img for img in images if isinstance(img, dict) and img.get("url")]
        if not valid:
            return ""
        valid.sort(key=lambda img: abs((img.get("width") or 300) - 300))
        return str(valid[0].get("url") or "")

    @classmethod
    def _norm_track(cls, raw: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        uri = raw.get("uri") or ""
        if not uri:
            return None
        artists = raw.get("artists") or []
        artist_names = [a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")]
        album_obj = raw.get("album") if isinstance(raw.get("album"), dict) else {}
        images = album_obj.get("images") or raw.get("images") or []
        return {
            "id": raw.get("id") or uri.split(":")[-1],
            "uri": uri,
            "name": raw.get("name") or "",
            "artists": ", ".join(artist_names),
            "album": album_obj.get("name") or "",
            "albumUri": album_obj.get("uri") or "",
            "durationMs": int(raw.get("duration_ms") or 0),
            "coverUrl": cls._pick_cover_url(images),
            "explicit": bool(raw.get("explicit")),
        }

    @classmethod
    def _norm_artist(cls, raw: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        aid = raw.get("id") or ""
        uri = raw.get("uri") or ""
        if not aid or not uri:
            return None
        return {
            "id": aid,
            "uri": uri,
            "name": raw.get("name") or "",
            "coverUrl": cls._pick_cover_url(raw.get("images") or []),
            "genres": [str(g) for g in (raw.get("genres") or []) if isinstance(g, str) and g],
        }

    @classmethod
    def _norm_album(cls, raw: dict[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        alid = raw.get("id") or ""
        uri = raw.get("uri") or ""
        if not alid or not uri:
            return None
        artists = raw.get("artists") or []
        artist_names = [a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")]
        rel_date = str(raw.get("release_date") or "")
        return {
            "id": alid,
            "uri": uri,
            "name": raw.get("name") or "",
            "artists": ", ".join(artist_names),
            "albumType": str(raw.get("album_type") or "album"),
            "releaseDate": rel_date,
            "year": rel_date[:4] if len(rel_date) >= 4 else rel_date,
            "totalTracks": int(raw.get("total_tracks") or 0),
            "coverUrl": cls._pick_cover_url(raw.get("images") or []),
        }

    def get_playlists(self) -> list[dict[str, Any]]:
        playlists: list[dict[str, Any]] = []
        offset = 0
        for _ in range(40):
            data = self.request("GET", "/me/playlists", {"limit": 50, "offset": offset})
            items = data.get("items") or []
            if not items:
                break
            for pl in items:
                if not isinstance(pl, dict):
                    continue
                images = pl.get("images") or []
                cover_url = images[0].get("url", "") if images and isinstance(images[0], dict) else ""
                tracks_meta = pl.get("items") or pl.get("tracks") or {}
                total = tracks_meta.get("total", 0) if isinstance(tracks_meta, dict) else 0
                owner = pl.get("owner") if isinstance(pl.get("owner"), dict) else {}
                playlists.append({
                    "kind": "playlist",
                    "id": pl.get("id", ""),
                    "uri": pl.get("uri", ""),
                    "name": pl.get("name") or "Untitled",
                    "owner": owner.get("display_name") or owner.get("id") or "",
                    "total": int(total),
                    "coverUrl": cover_url,
                })
            if not data.get("next") or len(items) < 50:
                break
            offset += len(items)
        return playlists

    def get_saved_albums(self) -> list[dict[str, Any]]:
        albums: list[dict[str, Any]] = []
        offset = 0
        for _ in range(40):
            data = self.request("GET", "/me/albums", {"limit": 50, "offset": offset})
            items = data.get("items") or []
            if not items:
                break
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                norm = self._norm_album(entry.get("album"))
                if not norm:
                    continue
                norm["kind"] = "album"
                norm["owner"] = norm.get("artists", "")
                norm["total"] = int(norm.get("totalTracks") or 0)
                albums.append(norm)
            if not data.get("next") or len(items) < 50:
                break
            offset += len(items)
        return albums

    def get_playlist_tracks(self, playlist_id: str, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        data = None
        for suffix in ("items", "tracks"):
            try:
                data = self.request(
                    "GET",
                    f"/playlists/{urllib.parse.quote(playlist_id)}/{suffix}",
                    {"limit": min(limit, 50), "offset": offset},
                )
                break
            except RuntimeError as exc:
                if suffix == "items" and ("404" in str(exc) or "400" in str(exc)):
                    continue
                raise
        assert isinstance(data, dict)
        tracks: list[dict[str, Any]] = []
        for entry in data.get("items") or []:
            if not isinstance(entry, dict):
                continue
            raw_track = entry.get("item") or entry.get("track")
            norm = self._norm_track(raw_track)
            if norm:
                tracks.append(norm)
        return {
            "tracks": tracks,
            "total": int(data.get("total") or len(tracks)),
            "offset": offset,
            "hasMore": bool(data.get("next")),
        }

    def get_user_id(self) -> str:
        if self._user_id:
            return self._user_id
        try:
            data = self.request("GET", "/me")
            if isinstance(data, dict) and data.get("id"):
                self._user_id = str(data["id"])
        except Exception:
            pass
        return self._user_id

    def get_liked_tracks(self, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        data = self.request("GET", "/me/tracks", {"limit": min(limit, 50), "offset": offset})
        tracks: list[dict[str, Any]] = []
        for entry in data.get("items") or []:
            if not isinstance(entry, dict):
                continue
            norm = self._norm_track(entry.get("track"))
            if norm:
                tracks.append(norm)
        uid = self.get_user_id()
        return {
            "tracks": tracks,
            "total": int(data.get("total") or len(tracks)),
            "offset": offset,
            "hasMore": bool(data.get("next")),
            "contextUri": f"spotify:user:{uid}:collection" if uid else "",
        }

    def get_recently_played_uris(self, limit: int = 40) -> list[str]:
        try:
            data = self.request("GET", "/me/player/recently-played", {"limit": max(1, min(limit, 50))})
        except Exception:
            return []
        uris: list[str] = []
        for item in (data.get("items") or []) if isinstance(data, dict) else []:
            if not isinstance(item, dict):
                continue
            track = item.get("track")
            u = str(track.get("uri") or "") if isinstance(track, dict) else ""
            if u and u not in uris:
                uris.append(u)
        return uris

    @staticmethod
    def _normalize_track_uri(uri_or_id: str) -> str:
        s = str(uri_or_id or "").strip()
        if not s:
            return ""
        if s.startswith("spotify:track:"):
            return s
        if ":" not in s:
            return f"spotify:track:{s}"
        return s

    @staticmethod
    def _extract_track_id(uri_or_id: str) -> str:
        s = str(uri_or_id or "").strip()
        if s.startswith("spotify:track:"):
            return s.split(":")[-1]
        return s

    def check_saved_tracks(self, uris: list[str]) -> dict[str, bool]:
        norm_uris: list[str] = []
        seen: set[str] = set()
        for raw in uris:
            u = self._normalize_track_uri(raw)
            if u and u.startswith("spotify:track:") and u not in seen:
                seen.add(u)
                norm_uris.append(u)
        result: dict[str, bool] = {}
        for i in range(0, len(norm_uris), 40):
            chunk = norm_uris[i : i + 40]
            try:
                data = self.request("GET", "/me/library/contains", {"uris": ",".join(chunk)})
            except RuntimeError as exc:
                if "404" in str(exc) or "400" in str(exc):
                    ids = [self._extract_track_id(u) for u in chunk]
                    data = self.request("GET", "/me/tracks/contains", {"ids": ",".join(ids)})
                else:
                    raise
            if isinstance(data, list):
                for u, flag in zip(chunk, data):
                    result[u] = bool(flag)
        return result

    def set_track_saved(self, uri_or_id: str, saved: bool) -> None:
        uri = self._normalize_track_uri(uri_or_id)
        if not uri or not uri.startswith("spotify:track:"):
            raise RuntimeError("Invalid Spotify track URI")
        method = "PUT" if saved else "DELETE"
        try:
            self.request(method, "/me/library", {"uris": uri})
        except RuntimeError as exc:
            if "404" in str(exc) or "400" in str(exc):
                tid = self._extract_track_id(uri)
                self.request(method, "/me/tracks", {"ids": tid})
            else:
                raise

    def search(self, query: str, limit: int = 10, rich: bool = False, offset: int = 0) -> dict[str, Any]:
        req_limit = max(1, min(limit, 10))
        req_offset = max(0, min(int(offset), 900))
        params: dict[str, Any] = {"q": query, "limit": req_limit}
        if req_offset > 0:
            params["offset"] = req_offset
        if rich:
            params["type"] = "track,artist,album"
            data = self.request("GET", "/search", params)
            raw_tracks = (data.get("tracks") or {}).get("items") or []
            raw_artists = (data.get("artists") or {}).get("items") or []
            raw_albums = (data.get("albums") or {}).get("items") or []
            return {
                "tracks": [t for t in (self._norm_track(x) for x in raw_tracks) if t],
                "artists": [a for a in (self._norm_artist(x) for x in raw_artists) if a][:6],
                "albums": [al for al in (self._norm_album(x) for x in raw_albums) if al][:8],
            }
        params["type"] = "track"
        data = self.request("GET", "/search", params)
        raw_tracks = (data.get("tracks") or {}).get("items") or []
        tracks = [t for t in (self._norm_track(x) for x in raw_tracks) if t]
        return {"tracks": tracks, "artists": [], "albums": []}

    def get_artist_details(self, artist_id: str, artist_name: str = "") -> dict[str, Any]:
        quoted_id = urllib.parse.quote(artist_id)

        def fetch_artist() -> dict[str, Any]:
            raw_artist = self.request("GET", f"/artists/{quoted_id}")
            return self._norm_artist(raw_artist) or {
                "id": artist_id,
                "uri": f"spotify:artist:{artist_id}",
                "name": artist_name,
                "coverUrl": "",
            }

        def fetch_albums() -> list[dict[str, Any]]:
            albums_data = self.request(
                "GET",
                f"/artists/{quoted_id}/albums",
                {"include_groups": "album,single", "limit": 10},
            )
            raw_albums = albums_data.get("items") or []
            albums = [al for al in (self._norm_album(x) for x in raw_albums) if al]
            albums.sort(key=lambda a: a.get("releaseDate") or "", reverse=True)
            return albums

        def fetch_tracks(name_query: str) -> list[dict[str, Any]]:
            if not name_query:
                return []
            try:
                sr = self.request(
                    "GET",
                    "/search",
                    {"q": f'artist:"{name_query}"', "type": "track", "limit": 10},
                )
                return [
                    norm
                    for raw_t in (sr.get("tracks") or {}).get("items") or []
                    if (norm := self._norm_track(raw_t))
                ]
            except Exception:
                return []

        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_artist = pool.submit(fetch_artist)
            fut_albums = pool.submit(fetch_albums)
            fut_tracks = pool.submit(fetch_tracks, artist_name) if artist_name else None
            artist = fut_artist.result()
            albums = fut_albums.result()
            tracks = fut_tracks.result() if fut_tracks is not None else fetch_tracks(str(artist.get("name") or ""))
        return {"artist": artist, "tracks": tracks, "albums": albums}

    def get_album_details(self, album_id: str) -> dict[str, Any]:
        raw = self.request("GET", f"/albums/{urllib.parse.quote(album_id)}")
        album = self._norm_album(raw) or {
            "id": album_id,
            "uri": f"spotify:album:{album_id}",
            "name": "",
            "artists": "",
            "coverUrl": "",
        }
        raw_tracks = (raw.get("tracks") or {}).get("items") or []
        tracks: list[dict[str, Any]] = []
        for rt in raw_tracks:
            if not isinstance(rt, dict):
                continue
            enriched = dict(rt)
            enriched["album"] = {
                "name": album.get("name", ""),
                "uri": album.get("uri", ""),
                "images": raw.get("images") or [],
            }
            norm = self._norm_track(enriched)
            if norm:
                tracks.append(norm)
        return {"album": album, "tracks": tracks}

    def get_queue(self) -> dict[str, Any]:
        data = self.request("GET", "/me/player/queue")
        current = self._norm_track(data.get("currently_playing"))
        queue = [t for t in (self._norm_track(x) for x in (data.get("queue") or [])) if t]
        return {"current": current, "queue": queue[:50]}

    def add_to_queue(self, uri: str, device_id: str | None = None) -> None:
        query: dict[str, Any] = {"uri": uri}
        if device_id:
            query["device_id"] = device_id
        self.request("POST", "/me/player/queue", query)

    def transfer_playback(self, device_id: str, play: bool = False) -> None:
        self.request("PUT", "/me/player", None, {"device_ids": [device_id], "play": play})

    def play(
        self,
        uri: str | None = None,
        context_uri: str | None = None,
        device_id: str | None = None,
        album_uri: str | None = None,
        uris: list[str] | None = None,
    ) -> None:
        query = {"device_id": device_id} if device_id else None
        effective_context = context_uri
        if not effective_context and isinstance(uri, str) and uri.endswith(":collection"):
            effective_context = uri
            uri = None
        is_collection = isinstance(effective_context, str) and effective_context.endswith(":collection")
        clean_uris = [str(u) for u in (uris or []) if isinstance(u, str) and u.startswith("spotify:track:")]
        if is_collection and not clean_uris:
            liked = self.get_liked_tracks(limit=50, offset=0)
            clean_uris = [str(t["uri"]) for t in liked.get("tracks") or [] if t.get("uri")]
        if not effective_context and not clean_uris and uri and uri.startswith("spotify:track:") and album_uri:
            effective_context = album_uri

        body: dict[str, Any] = {}
        if is_collection and clean_uris:
            if uri and uri.startswith("spotify:track:") and uri not in clean_uris:
                clean_uris = [uri, *clean_uris[:99]]
            body["uris"] = clean_uris[:100]
            if uri and uri.startswith("spotify:track:"):
                body["offset"] = {"uri": uri}
        elif effective_context:
            body["context_uri"] = effective_context
            if uri and uri.startswith("spotify:track:"):
                body["offset"] = {"uri": uri}
        elif clean_uris:
            body["uris"] = clean_uris[:100]
            if uri and uri.startswith("spotify:track:") and uri in body["uris"]:
                body["offset"] = {"uri": uri}
        elif uri:
            if uri.startswith("spotify:track:"):
                body["uris"] = [uri]
            else:
                body["context_uri"] = uri

        try:
            self.request("PUT", "/me/player/play", query, body if body else None)
        except RuntimeError as exc:
            if device_id and ("403" in str(exc) or "404" in str(exc)):
                self.transfer_playback(device_id, play=False)
                time.sleep(0.7)
                if "uris" in body and len(body["uris"]) == 1 and uri and uri.startswith("spotify:track:"):
                    tid = uri.split(":")[-1]
                    try:
                        tr = self.request("GET", f"/tracks/{urllib.parse.quote(tid)}")
                        alb = (tr.get("album") or {}).get("uri") if isinstance(tr, dict) else None
                        if alb:
                            body = {"context_uri": alb, "offset": {"uri": uri}}
                    except Exception:
                        pass
                self.request("PUT", "/me/player/play", query, body if body else None)
            else:
                raise
