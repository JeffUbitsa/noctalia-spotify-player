<!-- noctalia-pr-template:v1 -->

## Plugin

- **Id:** `jeffubitsa/spotify-player`
- [x] New plugin
- [ ] Update to an existing plugin (version bumped in `plugin.toml`)

## What it does

Adds **Spotify Player**, a native Noctalia Shell v5 client for Spotify with dynamic wallpaper-driven semantic colors:

- **Panel (`player`):** Liked Songs, user playlists, rich search (tracks, artist pages with discography, album views), queue management (add/remove), Track Radio, 3-state Shuffle (Off / Shuffle / Smart Shuffle), synced karaoke lyrics (`ui.fillLabel`) with click-to-seek, and configurable keyboard shortcuts (`Space`, `q`, `e`).
- **Bar widget (`bar`):** Live now-playing indicator with optional inline play/pause and next controls.
- **Launcher provider (`search`, `/sp`):** Search Spotify tracks and play or queue (`+ `) directly from the launcher.
- **Background service (`service`):** Supervises the local stdlib-only Python helper daemon (`backend/spotify_daemon.py`), streams real-time playback events over loopback NDJSON, and pre-caches cover art and lyrics.

### Network calls, filesystem writes, and spawned processes

- **Network calls:**
  - `https://accounts.spotify.com/authorize` & `https://accounts.spotify.com/api/token` — OAuth 2.0 PKCE authentication and token refresh (Web API mode).
  - `https://api.spotify.com/v1/*` — playlists, Liked Songs, search, artist/album details, queue, playback state/control, device transfer, and top tracks for Smart Shuffle / Track Radio.
  - Spotify CDN artwork URLs (e.g., `https://i.scdn.co/image/*`) — downloaded into the local cover cache (strict 4 MiB per-file and 80 MiB total cap).
  - `https://lrclib.net/api/*` — synced/plain lyrics lookup when native Spicetify lyrics are unavailable.
  - Local loopback only (`127.0.0.1:<daemon_port>` and `127.0.0.1:<daemon_port + 1>`) — HTTP/NDJSON/WebSocket IPC between Luau entries, `spotify_daemon.py`, optional user-installed `soloist`, and optional Spicetify extension.
  - No remote code or binaries are downloaded or executed.
- **Filesystem writes:**
  - Plugin data directory (`noctalia.pluginDataDir()`): `webapi_tokens.json` (`0600`), `webapi_config.json`, `soloist/`, `soloist_meta.json`.
  - User cache directory (`$XDG_CACHE_HOME/noctalia-spotify-player` or `~/.cache/noctalia-spotify-player`): `covers/` (80 MiB LRU cap), `lyrics/`, `soloist/`.
- **Spawned processes:**
  - `python3 backend/spotify_daemon.py` — pure Python 3 stdlib helper daemon bound to `127.0.0.1`.
  - Optional user-installed `soloist` binary (only if already installed on `PATH` or `~/.local/bin/soloist` and configured with an API key).
  - Optional `busctl` (MPRIS2 control/quit), `xdg-open` (OAuth login and documentation links), `gtk-launch spotify` / `spotify` (when auto-launch fallback is enabled), and `pkill -x spotify` (only to close a fallback Spotify instance launched by the plugin itself).

## External dependencies

- `python3` (required; listed in `dependencies` in `plugin.toml`; standard library only, no third-party packages).
- Optional user-installed `soloist` (official headless Spotify Connect engine for PipeWire).
- Optional `spotify` desktop client + `busctl` (`systemd`) for MPRIS control.
- Optional `spicetify-cli` (for local WebSocket bridge mode without Web API).
- Optional `xdg-open` (for opening OAuth sign-in and documentation URLs).

## Testing

Exercised all entries live on Niri + Noctalia v5.6.0: opened the `player` panel via `noctalia msg panel-toggle jeffubitsa/spotify-player:player` and bar widget click; tested `bar` widget inline controls; tested `/sp` and `/sp +` launcher search; tested IPC actions (`toggle`, `play-pause`, `next`, `previous`); tested playlist playback, Liked Songs toggle/refresh, rich search (artist & album views), queue add/remove, Track Radio, 3-state Shuffle, synced lyrics seek, configurable hotkeys (`Space`, `q`, `e`), and automatic Soloist activation across restarts. Also ran `noctalia plugins lint`, `validate-plugins.py --profile community`, and 10/10 backend unit tests (`backend/test_daemon.py`).

- [x] Tested on Niri
- [ ] Tested on Hyprland
- [ ] Tested on Sway
- [ ] Tested on another compositor:
- **Noctalia version tested against:** v5.6.0
- **Plugin API level:** 51

## Screenshots / Videos

![Spotify Player search view and bar widget](https://raw.githubusercontent.com/JeffUbitsa/community-plugins/add-spotify-player/spotify-player/screenshots/search.webp)

![Spotify Player synced lyrics view](https://raw.githubusercontent.com/JeffUbitsa/community-plugins/add-spotify-player/spotify-player/screenshots/lyrics.webp)

## Checklist
**Ready-for-review requirement:** Every box in this section must be checked. If any statement is not true, keep the
pull request as Draft. An explanation does not replace a required check.

Manifest descriptions and all README prose must be English; no translated sections or localized README copies.

- [x] The directory name matches the part of `id` after the `/` in `plugin.toml` exactly.
- [x] It ships `plugin.toml`, `README.md`, `thumbnail.webp`, and `translations/en.json`.
- [x] `README.md` follows the
      [README template](https://github.com/noctalia-dev/community-plugins/blob/main/README_TEMPLATE.md), documents
      every entry id and dependency, and includes exact panel IPC commands and launcher prefixes where applicable.
- [x] `thumbnail.webp` is present and relevant; for a new plugin I created it with the [thumbnail generator](https://assets.noctalia.dev/plugins/thumbnail-generator.html), and for an update I regenerated it with the generator if the visual identity or user-facing appearance changed.
- [x] `version` follows semver and is bumped in this PR; `plugin_api` is the oldest API level this plugin requires.
- [x] Every non-English translation in this PR uses a locale supported by Noctalia core, and I can read, write, and
      understand that language well enough to review and maintain it (no unreviewed machine/LLM translations).
- [x] I did not edit `catalog.toml`; CI generates it.
- [x] This PR touches exactly one plugin directory.

## Code review attestation

Plugins run as trusted, unsandboxed Luau in the user's session. Confirm:
**Ready-for-review requirement:** Every attestation below must be checked.

- [x] The code is readable and not obfuscated, minified, or generated.
- [x] Code identifiers and code comments are in English.
- [x] It does not download and execute remote code.
- [x] Every network call, filesystem write, and spawned process is something the description above accounts for.
- [x] I have the right to publish this code under the `license` declared in `plugin.toml`.
