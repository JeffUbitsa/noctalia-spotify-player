# Add `7-8-psih-7-8/spotify-player`

## Summary

Adds **Spotify Player**, a native Noctalia Shell v5 Spotify client with dynamic wallpaper-driven semantic colors:

- **Panel (`player`):** Liked Songs, user playlists, rich search (tracks, artist pages with discography, album views), queue management (add/remove), Track Radio, 3-state Shuffle (Off / Shuffle / Smart Shuffle), synced karaoke lyrics (`ui.fillLabel`) with click-to-seek, and configurable keyboard shortcuts (`Space`, `q`, `e`).
- **Bar widget (`bar`):** Live now-playing indicator with optional inline play/pause and next controls.
- **Launcher provider (`search`, `/sp`):** Search Spotify tracks and play or queue (`+ `) directly from the launcher.
- **Background service (`service`):** Supervises the local stdlib-only Python helper daemon (`backend/spotify_daemon.py`), streams real-time playback events over loopback NDJSON, and pre-caches cover art and lyrics.

## Screenshots

![Spotify Player search view and bar widget](https://raw.githubusercontent.com/7-8-PSIH-7-8/community-plugins/add-spotify-player/spotify-player/screenshots/search.webp)

![Spotify Player synced lyrics view](https://raw.githubusercontent.com/7-8-PSIH-7-8/community-plugins/add-spotify-player/spotify-player/screenshots/lyrics.webp)

## Security & Side-Effects Disclosure

### Network Calls
- `https://accounts.spotify.com/authorize` & `https://accounts.spotify.com/api/token` — OAuth 2.0 PKCE authentication and token refresh (only when Web API mode is used).
- `https://api.spotify.com/v1/*` — playlists, Liked Songs, search, artist/album details, queue, playback state/control, device transfer, and top tracks for Smart Shuffle / Track Radio.
- Spotify CDN cover image URLs (e.g., `https://i.scdn.co/image/*`) — downloaded into the local cover cache (strict 4 MiB per-file and 80 MiB total cap).
- `https://lrclib.net/api/*` — synced/plain lyrics lookup when native Spicetify lyrics are unavailable.
- Local loopback only (`127.0.0.1:<daemon_port>` and `127.0.0.1:<daemon_port + 1>`) — HTTP/NDJSON/WebSocket IPC between Luau entries, `spotify_daemon.py`, optional `soloist`, and optional Spicetify extension.
- **No remote code or binaries are downloaded or executed.** Users install `soloist` manually if they choose the headless audio engine.

### Filesystem Writes
- Plugin data directory (`noctalia.pluginDataDir()`):
  - `webapi_tokens.json` (written atomically with `0600` permissions)
  - `webapi_config.json`
  - `soloist/` & `soloist_meta.json` (when using `soloist`)
- User cache directory (`$XDG_CACHE_HOME/noctalia-spotify-player` or `~/.cache/noctalia-spotify-player`):
  - `covers/` (album artwork cache, LRU-evicted above 80 MiB)
  - `lyrics/` (cached LRC/plain lyrics JSON)
  - `soloist/` (audio cache passed to `soloist --cache-dir`)

### Spawned Processes
- `python3 backend/spotify_daemon.py` — pure Python 3 stdlib helper daemon bound strictly to `127.0.0.1`.
- Optional user-installed `soloist` binary (only if already installed by the user on `PATH` or `~/.local/bin/soloist` and configured with an API key).
- Optional `busctl` (MPRIS2 control/quit for official Spotify desktop), `xdg-open` (OAuth login and documentation links), `gtk-launch spotify` / `spotify` (when auto-launch fallback is enabled), and `pkill -x spotify` (only to close a fallback Spotify instance launched by the plugin itself).

## Testing

- `noctalia plugins lint ./spotify-player` — `0 errors, 0 warnings`
- `validate-plugins.py --profile community` — passes with 0 errors
- `python3 -m unittest discover -s spotify-player/backend -p 'test_*.py'` — 10/10 tests passing
