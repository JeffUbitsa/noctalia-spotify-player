# Noctalia Spotify Player (`makes/spotify-player`)

Нативный плагин Spotify для **Noctalia Shell v5** (+ **Niri**):
- **Динамические цвета от обоев:** использует живые семантические роли палитры Noctalia (`surface_container`, `primary`, `on_surface` и др.) и нативный `shell.corner_radius_scale`. При смене обоев цвета обновляются автоматически.
- **Быстрый нативный UI без Electron:** C++ UI-движок Noctalia + лёгкий Luau + локальный кэш обложек и текстов.
- **100% оригинальное качество звука:** аудио воспроизводит ваш официальный клиент Spotify.
- **Весь нужный функционал:** лента ваших плейлистов слева, «Любимые треки», выбор и запуск треков в контексте плейлиста, очередь и добавление в неё, поиск треков (в панели и через лаунчер `/sp`), синхронизированные тексты песен с подсветкой (`ui.fillLabel`), автоскроллом и перемоткой по клику на строку, плюс виджет в баре.

## Два режима подключения (переключаются в настройках)

### Вариант 1: Локальный мост Spicetify (без Spotify Web API и Client ID)
Напрямую отправляет команды в запущенный клиент Spotify через локальный WebSocket (`ws://127.0.0.1:19731/ws`):
1. Установите `spicetify-cli` (например, `paru -S spicetify-cli`).
2. Выполните:
   ```bash
   bash spotify-player/spicetify/install-bridge.sh
   ```
3. Перезапустите Spotify — в панели автоматически загорится статус **Spicetify мост**.

### Вариант 2: Официальный Spotify Web API (OAuth 2.0 PKCE, без патчинга Spotify)
1. Откройте [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) и создайте приложение (Web API).
2. В настройках приложения добавьте Redirect URI:
   ```
   http://127.0.0.1:19731/auth/callback
   ```
3. Скопируйте **Client ID** и вставьте его в настройках плагина в Noctalia.
4. Откройте панель Spotify → вкладка **Подключение** → нажмите **Войти через Spotify**.

## Установка и включение в Noctalia

```bash
noctalia msg plugins source add local-spotify path /home/makes/.gemini/antigravity/scratch/noctalia-spotify-player
noctalia msg plugins enable makes/spotify-player
```

## Открытие панели и горячая клавиша для Niri

Открыть панель вручную или повесить на бинд в `~/.config/niri/config.kdl`:
```kdl
Mod+M { spawn "noctalia" "msg" "panel-toggle" "makes/spotify-player:player"; }
```

Поиск из лаунчера Noctalia:
- `/sp <запрос>` — найти и сразу включить трек
- `/sp + <запрос>` — найти и добавить трек в очередь
