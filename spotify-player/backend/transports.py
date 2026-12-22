"""Local playback and control transports: Soloist (WS + CLI), Spicetify Bridge, and MPRIS."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import shutil
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from storage import CoverCache, EventBroadcaster, atomic_write_json, read_json

MPRIS_BUS = "org.mpris.MediaPlayer2.spotify"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"
WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("EOF")
        buf.extend(chunk)
    return bytes(buf)


class SoloistWsClient:
    """Persistent pure-stdlib RFC 6455 WebSocket client to Soloist's local WS."""

    def __init__(
        self,
        host: str,
        port: int,
        covers: CoverCache,
        events: EventBroadcaster,
    ) -> None:
        self.host = host
        self.port = port
        self.covers = covers
        self.events = events
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._stop = False
        self._connected = False
        self._logged_in = False
        self._is_active = False
        self._device_name = ""
        self._snapshot: dict[str, Any] = {}
        self._snapshot_mono = 0.0
        self._smart_shuffle = False
        self._expected_uri = ""
        self._expected_until = 0.0
        self._thread: threading.Thread | None = None
        self.on_track_loading: Any = None
        self.on_track_started: Any = None
        self.on_auth_state: Any = None

    def set_expected_track(self, uri: str, ttl: float = 5.0) -> None:
        if not uri or not uri.startswith("spotify:track:"):
            return
        with self._lock:
            self._expected_uri = uri
            self._expected_until = time.monotonic() + max(0.5, ttl)

    def _is_stale_for_expected_locked(self, snap_uri: str) -> bool:
        if not self._expected_uri or time.monotonic() >= self._expected_until:
            return False
        if snap_uri == self._expected_uri:
            self._expected_until = 0.0
            return False
        return True

    def set_smart_shuffle(self, enabled: bool) -> None:
        with self._lock:
            self._smart_shuffle = bool(enabled)

    def is_smart_shuffle(self) -> bool:
        with self._lock:
            return self._smart_shuffle

    def _parse_options_locked(self, opts: dict[str, Any]) -> tuple[bool, str, str]:
        shuf = bool(opts.get("shuffle"))
        modes = opts.get("modes") if isinstance(opts.get("modes"), dict) else {}
        ctx_enh = str(modes.get("context_enhancement") or "NONE").upper()
        native_smart = ctx_enh in ("RECOMMENDATION", "SMART_SHUFFLE")
        if not shuf:
            self._smart_shuffle = False
        elif native_smart:
            self._smart_shuffle = True
        shuf_mode = "smart" if (shuf and (native_smart or self._smart_shuffle)) else ("on" if shuf else "off")
        repeat_map = {"off": "None", "context": "Playlist", "track": "Track"}
        loop = repeat_map.get(str(opts.get("repeat", "off")).lower(), "None")
        return shuf, shuf_mode, loop

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = False
            self._thread = threading.Thread(target=self._run_loop, daemon=True, name="soloist-ws")
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop = True
            sock = self._sock
            self._sock = None
            self._connected = False
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def auth_info(self) -> tuple[bool, bool]:
        with self._lock:
            return self._logged_in, self._is_active

    def _project_locked(self) -> dict[str, Any] | None:
        if not self._snapshot:
            return None
        snap = dict(self._snapshot)
        age = max(0.0, time.monotonic() - self._snapshot_mono)
        if snap.get("active") and snap.get("isPlaying"):
            dur = int(snap.get("durationMs") or 0)
            speed = float(snap.get("speed") or 1.0)
            proj = int(snap.get("basePositionMs", 0) + age * 1000.0 * speed)
            snap["positionMs"] = min(proj, dur) if dur > 0 else proj
        return snap

    def get_snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._connected or not self._snapshot:
                return None
            return self._project_locked()

    def send_command(self, command: str, **params: Any) -> bool:
        msg: dict[str, Any] = {"type": "command", "command": command}
        msg.update(params)
        payload = json.dumps(msg).encode("utf-8")
        with self._lock:
            sock = self._sock
            if sock is None or not self._connected:
                return False
            try:
                self._send_masked_frame(sock, 0x1, payload)
                return True
            except OSError:
                self._connected = False
                self._sock = None
                return False

    @staticmethod
    def _send_masked_frame(sock: socket.socket, opcode: int, data: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytearray(data)
        for i in range(length):
            masked[i] ^= mask[i & 3]
        sock.sendall(bytes(header) + bytes(masked))

    @staticmethod
    def _read_frame(sock: socket.socket) -> tuple[bool, int, bytes]:
        head = _ws_recv_exact(sock, 2)
        fin = (head[0] & 0x80) != 0
        opcode = head[0] & 0x0F
        masked = (head[1] & 0x80) != 0
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", _ws_recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _ws_recv_exact(sock, 8))[0]
        if length > 8 * 1024 * 1024:
            raise ConnectionError("Frame too large")
        mask = _ws_recv_exact(sock, 4) if masked else b""
        payload = bytearray(_ws_recv_exact(sock, length)) if length > 0 else bytearray()
        if masked and length > 0:
            for i in range(length):
                payload[i] ^= mask[i & 3]
        return fin, opcode, bytes(payload)

    def _run_loop(self) -> None:
        while not self._stop:
            sock: socket.socket | None = None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=3.0)
                key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
                req = (
                    f"GET / HTTP/1.1\r\n"
                    f"Host: {self.host}:{self.port}\r\n"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                )
                sock.sendall(req.encode("ascii"))
                resp = b""
                while b"\r\n\r\n" not in resp and len(resp) < 8192:
                    chunk = sock.recv(1024)
                    if not chunk:
                        raise ConnectionError("Handshake EOF")
                    resp += chunk
                if b" 101 " not in resp.split(b"\r\n", 1)[0]:
                    raise ConnectionError("WS upgrade rejected")

                sock.settimeout(None)
                with self._lock:
                    self._sock = sock
                    self._connected = True

                frag_buf = bytearray()
                frag_op: int | None = None
                while not self._stop:
                    fin, opcode, payload = self._read_frame(sock)
                    if opcode == 0x8:
                        break
                    if opcode == 0x9:
                        self._send_masked_frame(sock, 0xA, payload)
                        continue
                    if opcode == 0xA:
                        continue
                    if opcode in (0x1, 0x2):
                        if fin:
                            self._handle_frame(payload.decode("utf-8", errors="replace"))
                        else:
                            frag_op = opcode
                            frag_buf = bytearray(payload)
                    elif opcode == 0x0 and frag_op is not None:
                        frag_buf.extend(payload)
                        if fin:
                            full = bytes(frag_buf)
                            frag_buf.clear()
                            frag_op = None
                            self._handle_frame(full.decode("utf-8", errors="replace"))
            except Exception:
                pass
            finally:
                with self._lock:
                    if self._sock is sock:
                        self._sock = None
                    self._connected = False
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            if not self._stop:
                time.sleep(1.0)

    @staticmethod
    def _anchor_position(pos_obj: dict[str, Any], is_playing: bool, duration_ms: int) -> tuple[int, float]:
        raw_pos = int(pos_obj.get("position_ms") or 0)
        speed = float(pos_obj.get("speed", 1.0 if is_playing else 0.0))
        ts_ms = int(pos_obj.get("timestamp_ms") or 0)
        if speed > 0 and ts_ms > 0:
            now_epoch_ms = int(time.time() * 1000)
            elapsed = max(0, now_epoch_ms - ts_ms)
            if elapsed < 6 * 3600 * 1000:
                raw_pos = int(raw_pos + elapsed * speed)
        if duration_ms > 0:
            raw_pos = max(0, min(raw_pos, duration_ms))
        else:
            raw_pos = max(0, raw_pos)
        return raw_pos, speed

    def _on_cover_ready(self, cover_url: str, local_path: str) -> None:
        push_snap = None
        with self._lock:
            if self._snapshot.get("coverUrl") == cover_url:
                self._snapshot["coverPath"] = local_path
                push_snap = self._project_locked()
        if push_snap is not None:
            self.events.publish("now_playing", push_snap)

    def _handle_frame(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        if mtype == "auth_state":
            logged_in = bool(msg.get("logged_in"))
            is_active = bool(msg.get("is_active"))
            with self._lock:
                self._logged_in = logged_in
                self._is_active = is_active
                if msg.get("device_name"):
                    self._device_name = str(msg["device_name"])
            if callable(self.on_auth_state):
                try:
                    self.on_auth_state(logged_in, is_active)
                except Exception:
                    pass
            return

        if mtype == "volume_changed":
            vol = msg.get("volume")
            if isinstance(vol, (int, float)):
                with self._lock:
                    if self._snapshot:
                        self._snapshot["volume"] = max(0.0, min(1.0, float(vol) / 100.0))
                        snap = self._project_locked()
                    else:
                        snap = None
                if snap is not None:
                    self.events.publish("now_playing", snap)
            return

        if mtype == "options_changed":
            opts = msg.get("options") if isinstance(msg.get("options"), dict) else msg
            if isinstance(opts, dict):
                with self._lock:
                    if self._snapshot:
                        shuf, shuf_mode, loop_mode = self._parse_options_locked(opts)
                        self._snapshot["shuffle"] = shuf
                        self._snapshot["shuffleMode"] = shuf_mode
                        self._snapshot["loop"] = loop_mode
                        snap = self._project_locked()
                    else:
                        snap = None
                if snap is not None:
                    self.events.publish("now_playing", snap)
            return

        if mtype == "position_sync":
            pos_obj = msg.get("position") if isinstance(msg.get("position"), dict) else msg
            if isinstance(pos_obj, dict) and "position_ms" in pos_obj:
                with self._lock:
                    if self._snapshot:
                        dur = int(self._snapshot.get("durationMs") or 0)
                        has_speed = "speed" in pos_obj
                        speed_val = float(pos_obj.get("speed", 1.0 if self._snapshot.get("isPlaying") else 0.0))
                        if has_speed:
                            self._snapshot["speed"] = speed_val
                            if speed_val > 0:
                                self._snapshot["isPlaying"] = True
                                self._snapshot["status"] = "Playing"
                            elif speed_val == 0 and self._snapshot.get("rawStatus") != "buffering":
                                self._snapshot["isPlaying"] = False
                                self._snapshot["status"] = "Paused"
                        pos_ms, eff_speed = self._anchor_position(
                            pos_obj,
                            bool(self._snapshot.get("isPlaying")),
                            dur,
                        )
                        self._snapshot["basePositionMs"] = pos_ms
                        self._snapshot["positionMs"] = pos_ms
                        self._snapshot["speed"] = eff_speed
                        self._snapshot_mono = time.monotonic()
                        snap_uri = str(self._snapshot.get("uri") or "")
                        snap = None if self._is_stale_for_expected_locked(snap_uri) else self._project_locked()
                    else:
                        snap = None
                if snap is not None:
                    self.events.publish("now_playing", snap)
            return

        if mtype == "playback_changed":
            status_raw = str(msg.get("status") or "").lower()
            with self._lock:
                if status_raw == "idle":
                    self._snapshot = {"active": False, "isPlaying": False, "status": "Stopped"}
                    self._snapshot_mono = time.monotonic()
                    snap = None if self._is_stale_for_expected_locked("") else dict(self._snapshot)
                elif self._snapshot and self._snapshot.get("active"):
                    self._snapshot["rawStatus"] = status_raw
                    if status_raw == "playing":
                        self._snapshot["isPlaying"] = True
                        self._snapshot["status"] = "Playing"
                        self._snapshot["speed"] = 1.0
                    elif status_raw == "paused":
                        cur = self._project_locked()
                        if cur is not None:
                            self._snapshot["basePositionMs"] = cur["positionMs"]
                            self._snapshot["positionMs"] = cur["positionMs"]
                            self._snapshot_mono = time.monotonic()
                        self._snapshot["isPlaying"] = False
                        self._snapshot["status"] = "Paused"
                        self._snapshot["speed"] = 0.0
                    snap_uri = str(self._snapshot.get("uri") or "")
                    if status_raw in ("playing", "paused") and not self._is_stale_for_expected_locked(snap_uri):
                        snap = self._project_locked()
                    else:
                        snap = None
                else:
                    snap = None
            if snap is not None:
                self.events.publish("now_playing", snap)
            return

        if mtype == "playback_state":
            item = msg.get("item") if isinstance(msg.get("item"), dict) else None
            is_active = bool(msg.get("is_active", True))
            if not item or not item.get("uri"):
                snap = {"active": False, "isPlaying": False, "status": "Stopped"}
                with self._lock:
                    self._is_active = is_active
                    self._snapshot = snap
                    self._snapshot_mono = time.monotonic()
                self.events.publish("now_playing", snap)
                return

            dec = item.get("decorations") if isinstance(item.get("decorations"), dict) else {}
            ident = dec.get("identity") if isinstance(dec.get("identity"), dict) else {}
            vis = dec.get("visual_identity") if isinstance(dec.get("visual_identity"), dict) else {}
            covers_list = vis.get("cover") if isinstance(vis.get("cover"), list) else []
            cover_url = ""
            for pref in ("default", "large", "small"):
                for c in covers_list:
                    if isinstance(c, dict) and c.get("size") == pref and c.get("url"):
                        cover_url = str(c["url"])
                        break
                if cover_url:
                    break
            if not cover_url and covers_list and isinstance(covers_list[0], dict):
                cover_url = str(covers_list[0].get("url") or "")

            parent = dec.get("parent") if isinstance(dec.get("parent"), dict) else {}
            p_ent = parent.get("entity") if isinstance(parent.get("entity"), dict) else {}
            p_dec = p_ent.get("decorations") if isinstance(p_ent.get("decorations"), dict) else {}
            p_id = p_dec.get("identity") if isinstance(p_dec.get("identity"), dict) else {}
            album_name = str(p_id.get("name") or "")

            creators = dec.get("creators") if isinstance(dec.get("creators"), list) else []
            artist_names: list[str] = []
            for cr in creators:
                if not isinstance(cr, dict):
                    continue
                ent = cr.get("entity") if isinstance(cr.get("entity"), dict) else cr
                cdec = ent.get("decorations") if isinstance(ent.get("decorations"), dict) else {}
                cid = cdec.get("identity") if isinstance(cdec.get("identity"), dict) else {}
                if cid.get("name"):
                    artist_names.append(str(cid["name"]))

            pb = dec.get("playback") if isinstance(dec.get("playback"), dict) else {}
            duration_ms = int(pb.get("duration_ms") or 0)
            pos_obj = msg.get("position") if isinstance(msg.get("position"), dict) else {}
            status_raw = str(msg.get("status") or "").lower()
            pos_speed = float(pos_obj.get("speed") or 0.0)
            is_playing = status_raw == "playing" or pos_speed > 0
            opts = msg.get("options") if isinstance(msg.get("options"), dict) else {}
            uri = str(item.get("uri") or "")
            if uri and callable(self.on_track_loading):
                try:
                    if self.on_track_loading(uri, status_raw):
                        self.send_command("skip_next")
                        return
                except Exception:
                    pass
            vol = float(msg.get("volume", 85)) / 100.0
            cover_path = self.covers.resolve(cover_url, wait=False, on_ready=self._on_cover_ready)

            prev_uri = ""
            with self._lock:
                dev_name = self._device_name or "Noctalia"
                prev_uri = str(self._snapshot.get("uri") or "")
                prev = self._snapshot if prev_uri == uri else {}
                prev_proj = self._project_locked() if prev else None
                shuf, shuf_mode, loop_mode = self._parse_options_locked(opts)
                artists_str = ", ".join(artist_names) or str(prev.get("artists") or "")
                eff_duration = duration_ms if duration_ms > 0 else int(prev.get("durationMs") or 0)
                eff_cover_url = cover_url or str(prev.get("coverUrl") or "")
                eff_cover_path = cover_path or (
                    str(prev.get("coverPath") or "") if eff_cover_url == prev.get("coverUrl") else ""
                )
                pos_ms, eff_speed = self._anchor_position(pos_obj, is_playing, eff_duration)
                if status_raw == "buffering" and pos_ms == 0 and prev_proj is not None:
                    pos_ms = int(prev_proj.get("positionMs") or 0)
                snap = {
                    "active": True,
                    "isPlaying": is_playing,
                    "status": "Playing" if is_playing else "Paused",
                    "rawStatus": status_raw,
                    "speed": eff_speed,
                    "trackId": uri.split(":")[-1] if uri else "",
                    "uri": uri,
                    "title": str(ident.get("name") or prev.get("title") or ""),
                    "artists": artists_str,
                    "album": album_name or str(prev.get("album") or ""),
                    "durationMs": eff_duration,
                    "basePositionMs": pos_ms,
                    "positionMs": pos_ms,
                    "coverUrl": eff_cover_url,
                    "coverPath": eff_cover_path,
                    "volume": max(0.0, min(1.0, vol)),
                    "shuffle": shuf,
                    "shuffleMode": shuf_mode,
                    "loop": loop_mode,
                    "deviceName": dev_name,
                    "deviceType": "Speaker",
                    "source": "soloist",
                }
                self._is_active = is_active
                self._snapshot = snap
                self._snapshot_mono = time.monotonic()
                stale_for_expected = self._is_stale_for_expected_locked(uri)

            if uri and uri != prev_uri and callable(self.on_track_started):
                try:
                    self.on_track_started(uri, artists_str)
                except Exception:
                    pass

            if status_raw != "buffering" and not stale_for_expected:
                self.events.publish("now_playing", snap)


class SoloistManager:
    """Supervises a user-installed headless Spotify Soloist binary (PipeWire, Lossless)."""

    def __init__(
        self,
        data_dir: Path,
        cache_dir: Path,
        ws_port: int,
        covers: CoverCache,
        events: EventBroadcaster,
        device_name: str = "Noctalia",
        api_key: str = "",
    ) -> None:
        self.data_dir = data_dir / "soloist"
        self.cache_dir = cache_dir / "soloist"
        self.meta_path = data_dir / "soloist_meta.json"
        self.local_bin = Path.home() / ".local" / "bin" / "soloist"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ws_port = ws_port
        self.ws_addr = f"127.0.0.1:{ws_port}"
        self.device_name = device_name.strip() or "Noctalia"
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._last_line = ""
        self._login_failed = False
        self._started_mono = 0.0
        self._meta: dict[str, Any] = read_json(self.meta_path) or {}
        self.ws = SoloistWsClient("127.0.0.1", ws_port, covers, events)
        if api_key.strip():
            self.save_api_key(api_key.strip())

    def binary_path(self) -> str | None:
        if self.local_bin.is_file() and os.access(self.local_bin, os.X_OK):
            return str(self.local_bin)
        return shutil.which("soloist")

    def is_installed(self) -> bool:
        return self.binary_path() is not None

    def has_api_key(self) -> bool:
        cred_dir = self.data_dir / "credentials"
        if cred_dir.is_dir():
            for p in cred_dir.iterdir():
                if p.is_file() and p.stat().st_size > 0:
                    return True
        return bool(self._meta.get("has_api_key"))

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def get_version(self) -> str:
        bin_path = self.binary_path()
        if not bin_path:
            return ""
        try:
            res = subprocess.run(
                [bin_path, "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=3.0,
                check=False,
            )
            return res.stdout.strip().splitlines()[0] if res.stdout.strip() else ""
        except Exception:
            return ""

    def save_api_key(self, api_key: str) -> bool:
        key = api_key.strip()
        if not key:
            return False
        bin_path = self.binary_path()
        if not bin_path:
            return False
        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        if self._meta.get("api_key_hash") == key_hash and self.has_api_key():
            return True
        try:
            res = subprocess.run(
                [bin_path, "setup-api-key", "--data-dir", str(self.data_dir)],
                input=key + "\n",
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=8.0,
                check=False,
            )
            if res.returncode == 0:
                self._meta["has_api_key"] = True
                self._meta["api_key_hash"] = key_hash
                atomic_write_json(self.meta_path, self._meta, private=True)
                return True
        except Exception:
            pass
        return False

    def ctl(self, *args: str, timeout: float = 4.0) -> tuple[bool, str]:
        bin_path = self.binary_path()
        if not bin_path or not self.is_running():
            return False, "Soloist is not running"
        cmd = [bin_path, "ctl", "--data-dir", str(self.data_dir), "--ws", self.ws_addr, *args]
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
                check=False,
            )
            return res.returncode == 0, res.stdout.strip()
        except Exception as exc:
            return False, str(exc)

    def ctl_status(self) -> dict[str, Any]:
        ok, out = self.ctl("status", timeout=2.0)
        if not ok:
            return {"ok": False, "raw": out}
        low = out.lower()
        paired = "logged in: yes" in low or "logged in: true" in low
        if "logged in: no" in low or "logged in: false" in low:
            paired = False
        active = "active: yes" in low or "active: true" in low
        return {"ok": True, "paired": paired, "active": active, "raw": out}

    def ctl_now(self) -> dict[str, Any] | None:
        ok, out = self.ctl("now", "--json", timeout=2.5)
        if not ok or not out:
            return None
        try:
            data = json.loads(out)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def info(self) -> dict[str, Any]:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            last_line = self._last_line
        version = str(self._meta.get("version") or "")
        if not version and self.is_installed():
            version = self.get_version()
            if version:
                self._meta["version"] = version
                atomic_write_json(self.meta_path, self._meta, private=True)
        ws_connected = self.ws.is_connected()
        ws_logged_in, ws_active = self.ws.auth_info()
        if running and ws_connected:
            paired = ws_logged_in
            status_text = (
                f"ws: connected ({self.ws_addr}), "
                f"logged in: {'yes' if paired else 'no'}, "
                f"active: {'yes' if ws_active else 'no'}"
            )
        else:
            ctl_st = self.ctl_status() if running else {"ok": False, "paired": False, "raw": ""}
            paired = bool(ctl_st.get("paired"))
            status_text = str(ctl_st.get("raw") or "")
        return {
            "installed": self.is_installed(),
            "running": running,
            "hasApiKey": self.has_api_key(),
            "paired": paired,
            "wsConnected": ws_connected,
            "statusText": status_text,
            "deviceName": self.device_name,
            "wsAddr": self.ws_addr,
            "version": version,
            "lastLine": last_line,
        }

    def configure(
        self,
        device_name: str | None = None,
        api_key: str | None = None,
    ) -> bool:
        changed = False
        if api_key and api_key.strip():
            old_hash = self._meta.get("api_key_hash")
            if self.save_api_key(api_key.strip()) and self._meta.get("api_key_hash") != old_hash:
                changed = True
        with self._lock:
            if device_name is not None:
                clean = device_name.strip() or "Noctalia"
                if clean != self.device_name:
                    self.device_name = clean
                    changed = True
            was_running = self._proc is not None and self._proc.poll() is None
        if changed and was_running:
            self.stop()
            self.start()
        return changed

    def start(self) -> dict[str, Any]:
        bin_path = self.binary_path()
        if not bin_path:
            raise RuntimeError(
                "Spotify Soloist binary was not found on PATH or at ~/.local/bin/soloist. "
                "Install it following https://developer.spotify.com/documentation/soloist."
            )
        if not self.has_api_key():
            raise RuntimeError("Spotify Soloist API Key is not set in plugin settings.")
        with self._lock:
            already_running = self._proc is not None and self._proc.poll() is None
        if already_running:
            return self.info()

        cmd = [
            bin_path,
            "--device-name",
            self.device_name,
            "--data-dir",
            str(self.data_dir),
            "--cache-dir",
            str(self.cache_dir),
            "--initial-volume",
            "85",
            "--ws",
            self.ws_addr,
        ]
        with self._lock:
            self._last_line = "Starting Spotify Soloist..."
            self._login_failed = False
            self._started_mono = time.monotonic()
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            self._proc = proc

        threading.Thread(target=self._watch_output, args=(proc,), daemon=True).start()
        self.ws.start()
        return self.info()

    def needs_login_restart(self) -> bool:
        if not self.is_running():
            return False
        logged_in, _ = self.ws.auth_info()
        if logged_in:
            return False
        with self._lock:
            failed = self._login_failed
            age = time.monotonic() - self._started_mono if self._started_mono > 0 else 0.0
        return failed or (self.ws.is_connected() and age >= 3.0) or age >= 6.0

    def restart(self) -> dict[str, Any]:
        self.stop()
        time.sleep(0.4)
        return self.start()

    def _watch_output(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                low = line.lower()
                with self._lock:
                    self._last_line = line[:240]
                    if "login failed" in low:
                        self._login_failed = True
        except Exception:
            pass

    def stop(self) -> None:
        self.ws.stop()
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


class SpicetifyBridge:
    """Minimal RFC 6455 WebSocket bridge to the Spicetify extension inside Spotify."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn: socket.socket | None = None
        self._client_info: dict[str, Any] = {}
        self._pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._connected_at = 0.0

    def is_connected(self) -> bool:
        with self._lock:
            return self._conn is not None

    def info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "connected": self._conn is not None,
                "connectedAt": self._connected_at,
                "client": dict(self._client_info),
            }

    def accept_websocket(self, sock: socket.socket, headers: Any) -> None:
        ws_key = headers.get("Sec-WebSocket-Key", "").strip()
        if not ws_key:
            return
        accept = base64.b64encode(
            hashlib.sha1((ws_key + WS_MAGIC).encode("ascii")).digest()
        ).decode("ascii")
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            "\r\n"
        )
        sock.sendall(handshake.encode("ascii"))
        sock.settimeout(None)

        with self._lock:
            old = self._conn
            self._conn = sock
            self._connected_at = time.time()
            self._client_info = {}
        if old is not None:
            try:
                old.close()
            except OSError:
                pass

        try:
            while True:
                opcode, payload = self._read_frame(sock)
                if opcode is None or opcode == 0x8:
                    break
                if opcode == 0x9:
                    self._send_frame(sock, 0xA, payload)
                    continue
                if opcode in (0x1, 0x2):
                    self._handle_message(payload.decode("utf-8", errors="replace"))
        except OSError:
            pass
        finally:
            with self._lock:
                if self._conn is sock:
                    self._conn = None
                    self._client_info = {}
                for req_id, (ev, box) in list(self._pending.items()):
                    box["error"] = "Spicetify bridge disconnected"
                    ev.set()
                    self._pending.pop(req_id, None)
            try:
                sock.close()
            except OSError:
                pass

    @staticmethod
    def _read_frame(sock: socket.socket) -> tuple[int | None, bytes]:
        head = _ws_recv_exact(sock, 2)
        b0, b1 = head[0], head[1]
        opcode = b0 & 0x0F
        masked = (b1 & 0x80) != 0
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _ws_recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _ws_recv_exact(sock, 8))[0]
        if length > 16 * 1024 * 1024:
            raise ConnectionError("Frame too large")
        mask = _ws_recv_exact(sock, 4) if masked else b""
        payload = bytearray(_ws_recv_exact(sock, length)) if length > 0 else bytearray()
        if masked and length > 0:
            for i in range(length):
                payload[i] ^= mask[i & 3]
        return opcode, bytes(payload)

    @staticmethod
    def _send_frame(sock: socket.socket, opcode: int, data: bytes) -> None:
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(data)
        if length < 126:
            header.append(length)
        elif length < 65536:
            header.append(126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", length))
        sock.sendall(bytes(header) + data)

    def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") == "hello":
            with self._lock:
                self._client_info = {
                    "version": msg.get("version", ""),
                    "user": msg.get("user", ""),
                    "product": msg.get("product", ""),
                }
            return
        req_id = msg.get("id")
        if not isinstance(req_id, str):
            return
        with self._lock:
            entry = self._pending.pop(req_id, None)
        if entry is not None:
            ev, box = entry
            if msg.get("ok"):
                box["result"] = msg.get("result")
            else:
                box["error"] = str(msg.get("error") or "Bridge request failed")
            ev.set()

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 8.0) -> Any:
        req_id = secrets.token_hex(8)
        ev = threading.Event()
        box: dict[str, Any] = {}
        payload = json.dumps({"id": req_id, "method": method, "params": params or {}}).encode("utf-8")
        with self._lock:
            conn = self._conn
            if conn is None:
                raise RuntimeError("Spicetify bridge is not connected")
            self._pending[req_id] = (ev, box)
            try:
                self._send_frame(conn, 0x1, payload)
            except OSError as exc:
                self._pending.pop(req_id, None)
                self._conn = None
                raise RuntimeError(f"Spicetify bridge write failed: {exc}") from exc
        if not ev.wait(timeout):
            with self._lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"Spicetify bridge timed out on '{method}'")
        if "error" in box:
            raise RuntimeError(box["error"])
        return box.get("result")


class MprisController:
    """Direct local D-Bus MPRIS controller for the running Spotify desktop app."""

    @staticmethod
    def is_running() -> bool:
        try:
            res = subprocess.run(
                ["busctl", "--user", "status", MPRIS_BUS],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
                check=False,
            )
            return res.returncode == 0
        except Exception:
            return False

    @staticmethod
    def call(method: str, sig: str = "", *args: str) -> bool:
        cmd = ["busctl", "--user", "call", MPRIS_BUS, MPRIS_PATH, MPRIS_PLAYER, method]
        if sig:
            cmd.append(sig)
            cmd.extend(args)
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
            return res.returncode == 0
        except Exception:
            return False

    @staticmethod
    def set_prop(prop: str, sig: str, value: str) -> bool:
        cmd = ["busctl", "--user", "set-property", MPRIS_BUS, MPRIS_PATH, MPRIS_PLAYER, prop, sig, value]
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                check=False,
            )
            return res.returncode == 0
        except Exception:
            return False

    @staticmethod
    def get_prop(prop: str) -> Any:
        cmd = ["busctl", "--user", "--json=short", "get-property", MPRIS_BUS, MPRIS_PATH, MPRIS_PLAYER, prop]
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
                check=False,
            )
            if res.returncode != 0:
                return None
            return json.loads(res.stdout).get("data")
        except Exception:
            return None

    def get_controls(self) -> dict[str, Any]:
        if not self.is_running():
            return {"running": False, "volume": 1.0, "shuffle": False, "loop": "None"}
        vol = self.get_prop("Volume")
        shuf = self.get_prop("Shuffle")
        loop = self.get_prop("LoopStatus")
        return {
            "running": True,
            "volume": float(vol) if isinstance(vol, (int, float)) else 1.0,
            "shuffle": bool(shuf) if isinstance(shuf, bool) else False,
            "loop": str(loop) if isinstance(loop, str) else "None",
        }

    def seek_ms(self, position_ms: int, track_id: str | None = None) -> bool:
        pos_us = max(0, int(position_ms)) * 1000
        if not track_id:
            meta = self.get_prop("Metadata")
            if isinstance(meta, dict):
                tid_obj = meta.get("mpris:trackid")
                if isinstance(tid_obj, dict):
                    track_id = tid_obj.get("data")
                elif isinstance(tid_obj, str):
                    track_id = tid_obj
        if track_id and track_id.startswith("/"):
            return self.call("SetPosition", "ox", track_id, str(pos_us))
        cur_us = self.get_prop("Position")
        if isinstance(cur_us, (int, float)):
            return self.call("Seek", "x", str(pos_us - int(cur_us)))
        return False

    def open_uri(self, uri: str) -> bool:
        return self.call("OpenUri", "s", uri)

    def quit(self) -> bool:
        if not self.is_running():
            return True
        if shutil.which("busctl"):
            try:
                subprocess.run(
                    ["busctl", "--user", "call", MPRIS_BUS, MPRIS_PATH, "org.mpris.MediaPlayer2", "Quit"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
            except Exception:
                pass
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if not self.is_running():
                    return True
                time.sleep(0.25)
        if shutil.which("pkill"):
            try:
                subprocess.run(
                    ["pkill", "-TERM", "-x", "spotify"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                    check=False,
                )
            except Exception:
                pass
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                if not self.is_running():
                    return True
                time.sleep(0.25)
            try:
                subprocess.run(
                    ["pkill", "-KILL", "-x", "spotify"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                    check=False,
                )
            except Exception:
                pass
        return not self.is_running()
