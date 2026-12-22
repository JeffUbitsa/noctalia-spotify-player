# Noctalia Spotify Player

[![Noctalia Shell](https://img.shields.io/badge/Noctalia%20Shell-v5%20(API%2051%2B)-1db954?style=flat-square)](https://noctalia.dev)
[![Release](https://img.shields.io/github/v/release/JeffUbitsa/noctalia-spotify-player?style=flat-square&color=blue)](https://github.com/JeffUbitsa/noctalia-spotify-player/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)](LICENSE)

A native **Noctalia Shell v5** Spotify player featuring wallpaper-driven dynamic Material colors, playlists & Liked Songs, rich artist/album search, queue management, Track Radio, 3-state Shuffle (including AI Smart Shuffle), synced karaoke lyrics, a compact bar widget, and a `/sp` launcher provider.

| Field | Value |
| --- | --- |
| **Plugin ID** | `jeffubitsa/spotify-player` |
| **Entries** | Bar widget (`bar`), floating panel (`player`), background service (`service`), launcher provider (`search`) |
| **Launcher Prefix** | `/sp` |
| **Minimum Plugin API** | `51` |

---

## Screenshots

### Search, Artist Cards, Playlists & Playback Bar

![Spotify Player search view, artist card, playlists sidebar, and bar widget](screenshots/search.webp)

### Synced Karaoke Lyrics (LRCLIB)

![Spotify Player synced lyrics view with click-to-seek and active line highlight](screenshots/lyrics.webp)

### Noctalia Bar Widget

![Spotify Player compact bar widget with album art and inline playback controls](screenshots/bar-widget.webp)

---

## Features

- **Native Noctalia UI:** adapts automatically to your active Noctalia wallpaper palette.
- **Full Library Browsing:** browse Liked Songs, user playlists, artist discographies, and album/single pages.
- **Rich Search:** instant search for tracks, top matching artists, related artists, and albums.
- **Track Radio & 3-State Shuffle:** launch radio mixes from any track (`radio` button or right-click menu) and cycle Shuffle between **Off → Shuffle (strictly within playlist/collection) → AI Smart Shuffle**.
- **Queue Management:** inspect Now Playing and Up Next, add tracks to the queue, or remove upcoming tracks.
- **Synced Karaoke Lyrics:** live line highlighting via LRCLIB (or native Spicetify lyrics) — click any line to seek immediately.
- **Headless Audio with Auto-Activation:** integrates with **Spotify Soloist** (PipeWire Lossless) and automatically restarts and activates your `Noctalia` playback device after system reboots.
- **Bar Widget & `/sp` Launcher:** control playback from your bar or search & queue songs straight from the Noctalia launcher.
- **Configurable Panel Hotkeys:** control playback with `Space`, `q`, `e` (customizable; supports both Latin and Cyrillic QWERTY layouts).

---

## Installation (Without the Official Noctalia Repository)

This repository ships a Noctalia-compatible [`catalog.toml`](catalog.toml) at its root, so you can install and update the plugin directly from GitHub without going through `noctalia-dev/community-plugins`.

### Method 1: Direct Git Source (Recommended — 2 Commands)

Register this repository as a custom Noctalia plugin source and enable the plugin:

```sh
noctalia msg plugins source add spotify-player git https://github.com/JeffUbitsa/noctalia-spotify-player
noctalia msg plugins enable jeffubitsa/spotify-player
```

**Updating later:**

```sh
noctalia msg plugins update spotify-player
```

**Uninstalling:**

```sh
noctalia msg plugins disable jeffubitsa/spotify-player
noctalia msg plugins source remove spotify-player
```

### Method 2: Local `git clone` + `path` Source

If you want to inspect or modify the plugin locally before enabling it:

```sh
git clone https://github.com/JeffUbitsa/noctalia-spotify-player.git ~/.local/share/noctalia-spotify-player
noctalia msg plugins source add spotify-player path ~/.local/share/noctalia-spotify-player
noctalia msg plugins enable jeffubitsa/spotify-player
```

**Updating later:**

```sh
git -C ~/.local/share/noctalia-spotify-player pull
```

### Method 3: From GitHub Releases (No `git` Required)

1. Download the latest `spotify-player-v*.tar.gz` archive from the [Releases page](https://github.com/JeffUbitsa/noctalia-spotify-player/releases/latest).
2. Extract it and register the folder as a local Noctalia plugin source:

```sh
mkdir -p ~/.local/share/noctalia-spotify-player
tar -xzf spotify-player-v1.1.0.tar.gz -C ~/.local/share/noctalia-spotify-player
noctalia msg plugins source add spotify-player path ~/.local/share/noctalia-spotify-player
noctalia msg plugins enable jeffubitsa/spotify-player
```

### Post-Install Steps

1. Open **Noctalia Settings → Bar** and add the **Spotify Player (`bar`)** widget to your bar.
2. *(Optional)* Bind the player panel toggle to a hotkey in your Wayland compositor:
   - **Niri** (`~/.config/niri/config.kdl`):
     ```kdl
     Mod+M { spawn "noctalia" "msg" "panel-toggle" "jeffubitsa/spotify-player:player"; }
     ```
   - **Hyprland** (`~/.config/hypr/hyprland.conf`):
     ```conf
     bind = SUPER, M, exec, noctalia msg panel-toggle jeffubitsa/spotify-player:player
     ```
   - **Sway** (`~/.config/sway/config`):
     ```sway
     bindsym $mod+m exec noctalia msg panel-toggle jeffubitsa/spotify-player:player
     ```

---

## Setup Guide

### Prerequisites

- **`python3`** on `PATH` (uses Python's standard library only — no `pip` packages needed).
- **Spotify Premium** account (required by Spotify for Web API playback control and Spotify Soloist).
- Optional: `xdg-open` (used to open the browser for OAuth login).

### Step 1: Connect Spotify Web API (OAuth 2.0 PKCE)

1. Open the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) and create an app.
2. Add the following **Redirect URI** in your app settings (adjust the port if you changed `daemon_port`):
   ```text
   http://127.0.0.1:19731/auth/callback
   ```
3. Copy your app's **Client ID**.
4. Open **Noctalia Settings → Plugins → Spotify Player** and paste the **Client ID** into `client_id`.
5. Open the player panel, go to the **Connection** tab, and click **Sign in with Spotify**.

### Step 2: Choose an Audio Playback Backend

#### Option A: Spotify Soloist (Recommended — Headless PipeWire Audio)

Run Spotify playback natively in the background without keeping the Electron desktop app open:

1. Install the official `soloist` binary manually to `~/.local/bin/soloist` (or anywhere on `PATH`) following the [Spotify Soloist documentation](https://developer.spotify.com/documentation/soloist).
2. Obtain your personal Soloist API key from the [Soloist authentication guide](https://developer.spotify.com/documentation/soloist/howtos/authentication).
3. In **Plugin Settings**, set `playback_engine` to `soloist` (default) and paste your key into `soloist_api_key`.
4. Pair once from any Spotify client by selecting the **`Noctalia`** Spotify Connect device. After initial pairing, the plugin starts and re-activates `Noctalia` automatically — including after PC reboots.

#### Option B: Official Spotify Desktop Client (MPRIS)

1. Ensure `spotify` and `busctl` (provided by `systemd`) are installed.
2. In **Plugin Settings**, set `playback_engine` to `spotify_desktop` (or `auto`).

#### Option C: Spicetify Local Bridge (Optional — No Web API Required)

If you use the desktop Spotify client with `spicetify-cli` and prefer local control without creating a Spotify Developer app:

```sh
# From your cloned/extracted plugin repository:
bash spotify-player/spicetify/install-bridge.sh
```

Then set `backend_mode` to `auto` or `spicetify` in Plugin Settings.

---

## Usage

### Bar Widget

- **Left-click** the track title/artwork to open or close the floating player panel.
- Use the inline **Play/Pause** and **Next** buttons when `show_controls` is enabled.

### Player Panel

Open or toggle the panel with:

```sh
noctalia msg panel-toggle jeffubitsa/spotify-player:player
```

- **Liked Songs & Playlists:** click any track to play within that playlist/collection context; toggle likes with the heart icon; launch **Track Radio** via the radio button or right-click menu.
- **Search:** search tracks, jump into artist discography pages, or browse albums/singles.
- **Queue:** view Now Playing and Up Next, enqueue tracks, or remove upcoming items.
- **Lyrics:** follow synced lyrics line-by-line and click any line to seek.
- **Transport:** click **Shuffle** to cycle `Off → Shuffle → Smart Shuffle (AI)`; click **Repeat** to cycle `Off → Context → Track`.
- **Keyboard Shortcuts (when search input is not focused):**
  - `Space` — Play / Pause
  - `q` — Previous track
  - `e` — Next track

### `/sp` Launcher Provider

Open the Noctalia launcher and type:

- `/sp daft punk` — search Spotify and play the selected track immediately.
- `/sp + daft punk` — search Spotify and append the selected track to your queue.

---

## Settings

| Setting | Type | Default | Description |
| --- | --- | --- | --- |
| `backend_mode` | `select` | `auto` | Library backend: `auto` (prefers Spicetify bridge when connected, otherwise Spotify Web API), `spicetify`, or `webapi`. |
| `client_id` | `string` | `""` | Spotify Developer Dashboard Client ID for OAuth 2.0 PKCE (`webapi` / `auto` modes). |
| `daemon_port` | `int` | `19731` | Loopback port (`127.0.0.1`) for the local Python helper HTTP/WebSocket bridge and OAuth callback (`1024`–`65535`). Soloist uses `daemon_port + 1`. |
| `search_limit` | `int` | `10` | Maximum tracks returned per search (`5`–`25`; Spotify Web API Dev Mode caps at `10`). |
| `smart_shuffle_count` | `int` | `3` | Number of fresh recommended tracks mixed into the queue per AI Smart Shuffle cycle (`1`–`10`). |
| `playback_engine` | `select` | `soloist` | Audio playback engine: `soloist` (headless PipeWire), `spotify_desktop` (official client), or `auto`. |
| `soloist_api_key` | `string` | `""` | Personal Spotify Soloist API key (passed to `soloist setup-api-key` when configured). |
| `soloist_name` | `string` | `Noctalia` | Spotify Connect device name advertised by the managed `soloist` process. |
| `auto_launch_spotify` | `bool` | `true` | Automatically launch the desktop `spotify` client when needed and wait up to 15 seconds for device registration. |
| `key_play_pause` | `string` | `space` | Panel hotkey for play/pause (ignored while typing in the search field). |
| `key_prev_track` | `string` | `q` | Panel hotkey for previous track (supports Latin and Cyrillic QWERTY layouts). |
| `key_next_track` | `string` | `e` | Panel hotkey for next track (supports Latin and Cyrillic QWERTY layouts). |
| `key_restart_plugin` | `string` | `ctrl+r` | Panel hotkey to fully restart the plugin and its background daemon (supports modifiers and Cyrillic layouts). |
| `show_controls` | `bool` (widget) | `true` | Show inline play/pause and next buttons in the `bar` widget. |
| `max_title_length` | `int` (widget) | `32` | Maximum characters shown for the track title in the `bar` widget (`12`–`64`). |

---

## IPC Commands

Send playback or panel commands from scripts or keybindings:

```sh
noctalia msg panel-toggle jeffubitsa/spotify-player:player
noctalia msg plugin jeffubitsa/spotify-player:service all toggle
noctalia msg plugin jeffubitsa/spotify-player:service all play-pause
noctalia msg plugin jeffubitsa/spotify-player:service all next
noctalia msg plugin jeffubitsa/spotify-player:service all previous
noctalia msg plugin jeffubitsa/spotify-player:service all restart
```

---

## Privacy, Network & Local Files

- **Network calls:**
  - `accounts.spotify.com` and `api.spotify.com` — OAuth 2.0 PKCE authentication, library reads, search, playback control, and Connect device transfer.
  - `i.scdn.co` (and Spotify artwork CDN URLs returned by the API) — local caching of album cover art.
  - `lrclib.net` — synced and plain lyrics lookup when native Spicetify lyrics are unavailable.
  - Loopback only (`127.0.0.1:<daemon_port>` and `127.0.0.1:<daemon_port + 1>`) — communication between Luau UI entries, `spotify_daemon.py`, `soloist`, and the optional Spicetify bridge.
- **Local writes:**
  - Plugin data dir (`~/.local/state/noctalia/plugins/data/jeffubitsa/spotify-player`): OAuth tokens (`webapi_tokens.json`, mode `0600`), Web API config (`webapi_config.json`), AI Smart Shuffle anti-repetition history (`smart_shuffle_history.json`), and Soloist state (`soloist/`, `soloist_meta.json`).
  - Cache dir (`$XDG_CACHE_HOME/noctalia-spotify-player` or `~/.cache/noctalia-spotify-player`): cached cover images (`covers/`, capped at 80 MiB), cached lyrics (`lyrics/`), and Soloist audio cache (`soloist/`).
- **Processes spawned:**
  - `python3 backend/spotify_daemon.py` managed by `service.luau`.
  - User-installed `soloist` binary (never auto-downloaded) when `playback_engine` is `soloist` or `auto`.
  - Optional `busctl`, `xdg-open`, `gtk-launch` / `spotify`, and `pkill -x spotify` (only when closing a desktop Spotify instance launched by the plugin as a fallback).

## License

[MIT](LICENSE)
