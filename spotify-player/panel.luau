--!nonstrict
-- Full-featured native Noctalia panel for Spotify Player.
-- Uses Noctalia's live semantic palette roles so colors adapt dynamically to
-- the active wallpaper, with zero Electron overhead and full original audio.

local common = require("./common.luau")

local cornerRadiusScale = 1.0
local showCloseButton = true

-- Navigation & content state
local activeView = "liked" -- "liked" | "playlist" | "search" | "queue" | "lyrics" | "setup"
local selectedPlaylist = nil -- { id, uri, name, owner, total, coverPath }
local playlists = {}
local playlistsLoading = false

local trackList = {}
local trackListTitle = ""
local trackListContextUri = ""
local trackListCover = ""
local trackListTotal = 0
local trackListOffset = 0
local trackListHasMore = false
local tracksLoading = false
local contentError = ""

local searchQuery = ""
local searchResults = {}
local searchArtists = {}
local searchAlbums = {}
local searchLoading = false
local searchInputKey = "search-input-0"

local artistViewData = nil -- { artist, tracks, albums }
local artistLoading = false
local albumViewData = nil -- { album, tracks }
local albumLoading = false
local albumReturnView = "search"
local radioViewData = nil -- { seed, tracks }
local radioLoading = false
local radioReturnView = "liked"
local likedDirty = false

local queueCurrent = nil
local queueItems = {}
local queueLoading = false

local daemonUp = false
local daemonStatus = nil
local nowCoverUrl = ""
local nowCoverPath = ""
local lyricsData = nil
local remotePlayer = nil

-- Playback control state (cached from MPRIS / daemon)
local volumePct = 100
local lastNonZeroVolumePct = 80
local shuffleMode = "off" -- "off" | "on" | "smart"
local loopMode = "None" -- "None" | "Playlist" | "Track"
local seekDraftMs = nil
local seekLockUntilMs = 0
local seekTargetMs = 0
local seekSetAtMs = 0
local seekTrackId = ""
local seekSentVal1 = -1
local seekSentVal2 = -1
local seekSentAtMs = 0
local volumeDraftPct = nil
local volSentVal1 = -1
local volSentVal2 = -1
local volSentAtMs = 0
local hoveredTrackKey = nil
local hoveredPlaylistId = nil

-- Memoization state (keeps scrolling smooth & CPU near 0% without spacer glitches)
local TRACK_ROW_HEIGHT = 52
local TRACK_ROW_GAP = 3
local trackListRev = 0
local playlistsRev = 0
local openRev = 0
local likedMap: { [string]: boolean } = {}
local likedRev = 0
local verifiedCovers: { [string]: boolean } = {}
local cachedSidebarKey = ""
local cachedSidebarNode = nil
local cachedTracksKey = ""
local cachedTracksRows = nil
local cachedRowNodesByList: { [string]: { [number]: { key: string, node: any } } } = {}
local cachedLikedUrisRev = -1
local cachedLikedUris: { string }? = nil

-- Context menu payload map (id -> track)
local contextTracks = {}

-- Frame tick accumulator
local frameAccumMs = 0
local coverRetryPending = false
local coverRetryTimerMs = 0
local coverRetryCount = 0
local openRevealPending = false
local openRevealTimerMs = 0
local startupRetryAtMs = 0
local startupRetryCount = 0
local optimisticTrackId = ""
local optimisticUntilMs = 0
local playReqSeq = 0
local listReqSeq = 0
local lastObservedTrackId = ""
local frameTickEnabled = false

-- Client-side view caches & per-list scroll position memory
local CACHE_TTL_MS = 5 * 60 * 1000
local SCROLL_VIEWPORT_H = 463
local likedCache: { [string]: any }? = nil
local playlistCache: { [string]: { [string]: any } } = {}
local albumCache: { [string]: { [string]: any } } = {}
local artistCache: { [string]: { [string]: any } } = {}
local queueFetchedAtMs = 0
local scrollPosByList: { [string]: { offset: number, bottomIdx: number } } = {}
local pendingRevealListKey = ""
local revealIgnoreListKey = ""
local revealIgnoreTargetOff = 0
local revealIgnoreUntilMs = 0

local render
local updateTickMode
local scheduleCoverRefresh
local loadPlaylists
local loadLiked
local openLikedView
local loadPlaylistTracks
local openPlaylistView
local runSearch
local loadQueue
local openQueueView
local startTrackRadio

local function tr(key: string, subst: { [string]: any }?): string
  return noctalia.tr(key, subst)
end

local function rad(px: number): number
  return math.floor(px * (cornerRadiusScale or 1.0) + 0.5)
end

local function activeBackend(): string
  if type(daemonStatus) == "table" and type(daemonStatus.activeBackend) == "string" then
    return daemonStatus.activeBackend
  end
  return "none"
end

local function applyRemoteControls(data: any)
  if type(data) ~= "table" or data.active ~= true then
    return
  end
  if volumeDraftPct == nil and type(data.volume) == "number" then
    volumePct = math.clamp(math.floor(data.volume * 100 + 0.5), 0, 100)
    if volumePct > 0 then
      lastNonZeroVolumePct = volumePct
    end
  end
  if type(data.shuffleMode) == "string" and (data.shuffleMode == "off" or data.shuffleMode == "on" or data.shuffleMode == "smart") then
    shuffleMode = data.shuffleMode
  elseif type(data.shuffle) == "boolean" then
    shuffleMode = data.shuffle and "on" or "off"
  end
  if type(data.loop) == "string" then
    loopMode = data.loop
  end
end

local function extractTrackKey(raw: any): string
  local s = tostring(raw or "")
  if s == "" then
    return ""
  end
  local id = string.match(s, "spotify:track:([%w]+)")
  if id ~= nil and id ~= "" then
    return id
  end
  if string.find(s, ":", 1, true) ~= nil then
    local tail = string.match(s, ":([^:]+)$")
    if tail ~= nil and tail ~= "" then
      return tail
    end
  end
  return s
end

local function refreshRemotePlayer(force: boolean?)
  local url = force and "/api/now-playing?force=1" or "/api/now-playing"
  common.httpGetJson(url, function(data, err)
    if err == nil and type(data) == "table" then
      if data.source == "optimistic" then
        return
      end
      local now = noctalia.nowMs()
      local incomingKey = extractTrackKey(data.trackId or data.uri)
      if now < optimisticUntilMs and optimisticTrackId ~= "" then
        if incomingKey ~= "" and incomingKey ~= optimisticTrackId then
          return
        end
        if incomingKey == optimisticTrackId then
          optimisticUntilMs = 0
        end
      end
      data.fetchedAtMs = now
      remotePlayer = data
      applyRemoteControls(data)
      render()
    end
  end)
end

local function sendPlayerAction(payload: { [string]: any })
  common.httpPostJson("/api/player", payload, function(data, err)
    if err ~= nil then
      noctalia.notifyError(tr("title"), err)
    elseif type(data) ~= "table" or data.via ~= "soloist-ws" then
      refreshRemotePlayer(true)
    end
  end)
end

local function effectivePositionMs(cur: any): number
  if type(cur) ~= "table" then
    return 0
  end
  local lengthMs = math.max(0, math.floor(tonumber(cur.lengthMs) or 0))
  local rawPos = math.floor(tonumber(cur.positionMs) or 0)
  local now = noctalia.nowMs()
  if now < seekLockUntilMs and tostring(cur.trackId or "") == seekTrackId then
    if math.abs(rawPos - seekTargetMs) > 2500 then
      rawPos = seekTargetMs
      if cur.status == "Playing" and seekSetAtMs > 0 then
        rawPos += math.max(0, math.floor(now - seekSetAtMs))
      end
    else
      seekLockUntilMs = 0
    end
  end
  if lengthMs > 0 then
    return math.clamp(rawPos, 0, lengthMs)
  end
  return math.max(0, rawPos)
end

local function seekToPosition(targetMs: number, mprisTrackId: string, curTrackId: string?)
  local target = math.max(0, math.floor(targetMs))
  local now = noctalia.nowMs()
  seekDraftMs = nil
  seekTargetMs = target
  seekSetAtMs = now
  seekLockUntilMs = now + 900
  seekTrackId = tostring(curTrackId or (type(remotePlayer) == "table" and remotePlayer.trackId) or "")
  if type(remotePlayer) == "table" and remotePlayer.active == true then
    remotePlayer.positionMs = target
    remotePlayer.fetchedAtMs = now
  end
  sendPlayerAction({ action = "seek", positionMs = target, trackId = mprisTrackId })
  render()
end

local function playTrack(
  uri: string,
  contextUri: string?,
  albumUri: string?,
  uris: { string }?,
  trackMeta: { [string]: any }?
)
  if uri == "" then
    return
  end
  seekDraftMs = nil
  seekLockUntilMs = 0
  playReqSeq += 1
  local mySeq = playReqSeq

  -- Client-side optimistic update: highlight the clicked track and show its
  -- title, artist, duration, and cached cover immediately in 0ms while Spotify
  -- buffers/switches over the network (cover loads asynchronously if uncached).
  local nextKey = extractTrackKey((trackMeta and (trackMeta.id or trackMeta.uri)) or uri)
  if nextKey ~= "" and (string.find(uri, "spotify:track:", 1, true) ~= nil or trackMeta ~= nil) then
    optimisticTrackId = nextKey
    optimisticUntilMs = noctalia.nowMs() + 6000
  end
  if type(trackMeta) == "table" and tostring(trackMeta.name or "") ~= "" then
    local prev = type(remotePlayer) == "table" and remotePlayer or {}
    local metaCoverUrl = tostring(trackMeta.coverUrl or "")
    local metaCoverPath = tostring(trackMeta.coverPath or "")
    if metaCoverPath == "" and type(albumViewData) == "table" and type(albumViewData.album) == "table" then
      local albUrl = tostring(albumViewData.album.coverUrl or "")
      local albPath = tostring(albumViewData.album.coverPath or "")
      if albPath ~= "" and (metaCoverUrl == "" or metaCoverUrl == albUrl) then
        metaCoverPath = albPath
        if metaCoverUrl == "" then
          metaCoverUrl = albUrl
        end
      end
    end
    remotePlayer = {
      active = true,
      isPlaying = true,
      status = "Playing",
      trackId = nextKey,
      uri = uri,
      title = tostring(trackMeta.name or ""),
      artists = tostring(trackMeta.artists or ""),
      album = tostring(trackMeta.album or ""),
      durationMs = tonumber(trackMeta.durationMs) or 0,
      basePositionMs = 0,
      positionMs = 0,
      fetchedAtMs = noctalia.nowMs(),
      coverUrl = metaCoverUrl,
      coverPath = metaCoverPath,
      volume = tonumber(prev.volume) or (volumePct / 100.0),
      shuffle = prev.shuffle == true or shuffleMode ~= "off",
      shuffleMode = shuffleMode,
      loop = loopMode,
      deviceName = tostring(prev.deviceName or "Noctalia"),
      source = "optimistic",
    }
    if metaCoverPath ~= "" then
      nowCoverUrl = metaCoverUrl
      nowCoverPath = metaCoverPath
    elseif metaCoverUrl ~= "" then
      nowCoverUrl = metaCoverUrl
      nowCoverPath = ""
    end
    noctalia.state.set("remote_player", remotePlayer)
    render()
    if metaCoverUrl ~= "" and metaCoverPath == "" then
      coverRetryCount = 0
      scheduleCoverRefresh(280)
    end
  elseif nextKey ~= "" then
    render()
  end

  local payload: { [string]: any } = { uri = uri }
  if type(contextUri) == "string" and contextUri ~= "" then
    payload.contextUri = contextUri
  end
  if type(albumUri) == "string" and albumUri ~= "" then
    payload.albumUri = albumUri
  end
  if type(uris) == "table" and #uris > 0 then
    payload.uris = uris
  end
  common.httpPostJson("/api/play", payload, function(data, err)
    if mySeq ~= playReqSeq then
      -- Ignore stale responses from earlier rapid clicks
      return
    end
    if err ~= nil then
      optimisticUntilMs = 0
      noctalia.notifyError(tr("title"), err)
      refreshRemotePlayer(true)
    elseif type(data) ~= "table" or (data.backend ~= "soloist-ws" and data.superseded ~= true) then
      refreshRemotePlayer(true)
    end
  end)
end

local function removeFromQueue(track: { [string]: any }, idx: number)
  local uri = tostring(track.uri or "")
  if uri == "" then
    return
  end
  if idx >= 1 and idx <= #queueItems then
    table.remove(queueItems, idx)
    render()
  end
  common.httpPostJson("/api/queue/remove", { uri = uri }, function(_data, err)
    if err ~= nil then
      noctalia.notifyError(tr("title"), err)
      loadQueue()
    else
      noctalia.notify(tr("queue.removed"), tostring(track.name or ""))
    end
  end)
end

local function normalizeTrackUri(uriOrId: string?): string
  local s = noctalia.string.trim(tostring(uriOrId or ""))
  if s == "" then
    return ""
  end
  if s:sub(1, 14) == "spotify:track:" then
    return s
  end
  if s:find(":", 1, true) == nil then
    return `spotify:track:{s}`
  end
  return ""
end

local function isTrackLiked(uriOrId: string?): boolean
  local u = normalizeTrackUri(uriOrId)
  if u == "" then
    return false
  end
  return likedMap[u] == true
end

local function checkLikedUris(uris: { string })
  if activeBackend() == "none" then
    return
  end
  local pending = {}
  local seen = {}
  for _, raw in ipairs(uris) do
    local u = normalizeTrackUri(raw)
    if u ~= "" and not seen[u] and likedMap[u] == nil then
      seen[u] = true
      table.insert(pending, u)
    end
  end
  if #pending == 0 then
    return
  end
  common.httpPostJson("/api/liked/contains", { uris = pending }, function(data, err)
    if err ~= nil or type(data) ~= "table" or type(data.liked) ~= "table" then
      return
    end
    local changed = false
    for u, flag in pairs(data.liked) do
      local b = flag == true
      if likedMap[u] ~= b then
        likedMap[u] = b
        changed = true
      end
    end
    if changed then
      likedRev += 1
      render()
    end
  end)
end

local function checkLikedTracks(tracks: { any })
  local uris = {}
  for _, t in ipairs(tracks) do
    if type(t) == "table" then
      local u = normalizeTrackUri(t.uri or t.id)
      if u ~= "" then
        table.insert(uris, u)
      end
    end
  end
  if #uris > 0 then
    checkLikedUris(uris)
  end
end

local function toggleLikeTrack(uriOrId: string?, trackName: string?)
  local u = normalizeTrackUri(uriOrId)
  if u == "" then
    return
  end
  if activeBackend() == "none" then
    noctalia.notifyError(tr("title"), tr("launcher.not_connected"))
    return
  end
  local prev = likedMap[u] == true
  local nextSaved = not prev
  likedMap[u] = nextSaved
  likedRev += 1
  if not nextSaved and activeView == "liked" then
    for i = #trackList, 1, -1 do
      if normalizeTrackUri(trackList[i].uri or trackList[i].id) == u then
        table.remove(trackList, i)
        trackListTotal = math.max(0, trackListTotal - 1)
        trackListOffset = #trackList
        trackListRev += 1
      end
    end
    if likedCache ~= nil then
      likedCache.tracks = trackList
      likedCache.total = trackListTotal
      likedCache.offset = trackListOffset
    end
  elseif not nextSaved and likedCache ~= nil and type(likedCache.tracks) == "table" then
    for i = #likedCache.tracks, 1, -1 do
      if normalizeTrackUri(likedCache.tracks[i].uri or likedCache.tracks[i].id) == u then
        table.remove(likedCache.tracks, i)
        likedCache.total = math.max(0, (tonumber(likedCache.total) or 1) - 1)
        likedCache.offset = #likedCache.tracks
      end
    end
  end
  render()
  common.httpPostJson("/api/liked/toggle", { uri = u, saved = nextSaved }, function(_data, err)
    if err ~= nil then
      likedMap[u] = prev
      likedRev += 1
      noctalia.notifyError(tr("title"), err)
      if activeView == "liked" then
        loadLiked(false, true)
      else
        render()
      end
    else
      noctalia.notify(nextSaved and tr("tracks.liked") or tr("tracks.unliked"), tostring(trackName or ""))
      if nextSaved then
        likedDirty = true
        if activeView == "liked" then
          loadLiked(false, true)
        end
      end
    end
  end)
end

local function togglePlayPause()
  local cur = common.currentPlayer(remotePlayer)
  local hasTrack = type(cur) == "table" and tostring(cur.title or "") ~= ""
  local playing = hasTrack and cur.status == "Playing"
  local livePosMs = hasTrack and effectivePositionMs(cur) or 0
  if type(remotePlayer) == "table" and remotePlayer.active == true then
    remotePlayer.positionMs = livePosMs
    remotePlayer.fetchedAtMs = noctalia.nowMs()
    remotePlayer.isPlaying = not playing
    remotePlayer.status = remotePlayer.isPlaying and "Playing" or "Paused"
    render()
  end
  sendPlayerAction({ action = "toggle" })
end

local function skipPrevious()
  seekDraftMs = nil
  seekLockUntilMs = 0
  sendPlayerAction({ action = "previous" })
end

local function skipNext()
  seekDraftMs = nil
  seekLockUntilMs = 0
  sendPlayerAction({ action = "next" })
end

local function enqueueTrack(track: { [string]: any })
  local uri = tostring(track.uri or "")
  if uri == "" then
    return
  end
  common.httpPostJson("/api/queue/add", { uri = uri }, function(_data, err)
    if err ~= nil then
      noctalia.notifyError(tr("title"), err)
    else
      noctalia.notify(tr("tracks.added_queue"), tostring(track.name or ""))
      if activeView == "queue" then
        loadQueue()
      end
    end
  end)
end

local function hasUncachedCovers(items: { any }): boolean
  for _, item in ipairs(items) do
    if type(item.coverUrl) == "string" and item.coverUrl ~= "" then
      if type(item.coverPath) ~= "string" or item.coverPath == "" or not noctalia.fileExists(item.coverPath) then
        return true
      end
    end
  end
  return false
end

local function coverExists(path: string?): boolean
  if type(path) ~= "string" or path == "" then
    return false
  end
  if verifiedCovers[path] then
    return true
  end
  if noctalia.fileExists(path) then
    verifiedCovers[path] = true
    return true
  end
  return false
end

updateTickMode = function()
  local cur = common.currentPlayer(remotePlayer)
  local playing = cur ~= nil and cur.status == "Playing"
  local wantFrame = (activeView == "lyrics" and playing) or coverRetryPending or openRevealPending
  if wantFrame ~= frameTickEnabled then
    frameTickEnabled = wantFrame
    panel.setNeedsFrameTick(wantFrame)
  end
end

local function collectUncachedUrls(items: { any }, out: { string }, seen: { [string]: boolean })
  for _, item in ipairs(items) do
    local url = item.coverUrl
    if type(url) == "string" and url ~= "" and not seen[url] then
      if not coverExists(item.coverPath) then
        seen[url] = true
        table.insert(out, url)
      end
    end
  end
end

local function applyResolvedCovers(items: { any }, paths: { [string]: string }): boolean
  local updated = false
  for _, item in ipairs(items) do
    local url = item.coverUrl
    if type(url) == "string" and type(paths[url]) == "string" and paths[url] ~= "" then
      if item.coverPath ~= paths[url] then
        item.coverPath = paths[url]
        verifiedCovers[paths[url]] = true
        updated = true
      end
    end
  end
  return updated
end

local function collectSingleUncachedUrl(item: any, out: { string }, seen: { [string]: boolean })
  if type(item) ~= "table" then
    return
  end
  local url = item.coverUrl
  if type(url) == "string" and url ~= "" and not coverExists(item.coverPath) and not seen[url] then
    seen[url] = true
    table.insert(out, url)
  end
end

local function refreshUncachedCoversInPlace()
  local urls = {}
  local seen = {}
  collectUncachedUrls(playlists, urls, seen)
  collectUncachedUrls(trackList, urls, seen)
  collectUncachedUrls(searchResults, urls, seen)
  collectUncachedUrls(searchArtists, urls, seen)
  collectUncachedUrls(searchAlbums, urls, seen)
  collectUncachedUrls(queueItems, urls, seen)
  if type(artistViewData) == "table" then
    collectSingleUncachedUrl(artistViewData.artist, urls, seen)
    collectUncachedUrls(artistViewData.tracks or {}, urls, seen)
    collectUncachedUrls(artistViewData.albums or {}, urls, seen)
  end
  if type(albumViewData) == "table" then
    collectSingleUncachedUrl(albumViewData.album, urls, seen)
    collectUncachedUrls(albumViewData.tracks or {}, urls, seen)
  end
  if type(radioViewData) == "table" then
    collectSingleUncachedUrl(radioViewData.seed, urls, seen)
    collectUncachedUrls(radioViewData.tracks or {}, urls, seen)
  end
  if type(remotePlayer) == "table" then
    collectSingleUncachedUrl(remotePlayer, urls, seen)
  end
  if #urls == 0 then
    coverRetryCount = 0
    return
  end
  common.httpPostJson("/api/covers/resolve", { urls = urls }, function(data, err)
    if err ~= nil or type(data) ~= "table" or type(data.paths) ~= "table" then
      return
    end
    local paths = data.paths
    local changed = false
    if applyResolvedCovers(playlists, paths) then
      playlistsRev += 1
      changed = true
    end
    if applyResolvedCovers(trackList, paths) then
      trackListRev += 1
      changed = true
    end
    if applyResolvedCovers(searchResults, paths) then
      trackListRev += 1
      changed = true
    end
    if applyResolvedCovers(searchArtists, paths) then
      changed = true
    end
    if applyResolvedCovers(searchAlbums, paths) then
      changed = true
    end
    if applyResolvedCovers(queueItems, paths) then
      trackListRev += 1
      changed = true
    end
    if type(artistViewData) == "table" then
      if type(artistViewData.artist) == "table" then
        local u = artistViewData.artist.coverUrl
        if type(u) == "string" and type(paths[u]) == "string" and paths[u] ~= "" and artistViewData.artist.coverPath ~= paths[u] then
          artistViewData.artist.coverPath = paths[u]
          verifiedCovers[paths[u]] = true
          changed = true
        end
      end
      if applyResolvedCovers(artistViewData.tracks or {}, paths) then
        changed = true
      end
      if applyResolvedCovers(artistViewData.albums or {}, paths) then
        changed = true
      end
    end
    if type(albumViewData) == "table" then
      if type(albumViewData.album) == "table" then
        local u = albumViewData.album.coverUrl
        if type(u) == "string" and type(paths[u]) == "string" and paths[u] ~= "" and albumViewData.album.coverPath ~= paths[u] then
          albumViewData.album.coverPath = paths[u]
          verifiedCovers[paths[u]] = true
          changed = true
        end
      end
      if applyResolvedCovers(albumViewData.tracks or {}, paths) then
        changed = true
      end
    end
    if type(radioViewData) == "table" then
      if type(radioViewData.seed) == "table" then
        local u = radioViewData.seed.coverUrl
        if type(u) == "string" and type(paths[u]) == "string" and paths[u] ~= "" and radioViewData.seed.coverPath ~= paths[u] then
          radioViewData.seed.coverPath = paths[u]
          verifiedCovers[paths[u]] = true
          changed = true
        end
      end
      if applyResolvedCovers(radioViewData.tracks or {}, paths) then
        changed = true
      end
    end
    if type(remotePlayer) == "table" and type(remotePlayer.coverUrl) == "string" then
      local p = paths[remotePlayer.coverUrl]
      if type(p) == "string" and p ~= "" and remotePlayer.coverPath ~= p then
        remotePlayer.coverPath = p
        nowCoverUrl = remotePlayer.coverUrl
        nowCoverPath = p
        verifiedCovers[p] = true
        noctalia.state.set("remote_player", remotePlayer)
        changed = true
      end
    end
    if selectedPlaylist ~= nil and type(selectedPlaylist.coverUrl) == "string" and paths[selectedPlaylist.coverUrl] then
      trackListCover = paths[selectedPlaylist.coverUrl]
      trackListRev += 1
      changed = true
    end
    if changed then
      render()
    end

    -- If some covers are still downloading in the background, keep polling briefly
    local remaining = 0
    for _, u in ipairs(urls) do
      local p = paths[u]
      if type(p) ~= "string" or p == "" then
        remaining += 1
      end
    end
    if remaining > 0 and coverRetryCount < 6 then
      coverRetryCount += 1
      local nextDelay = coverRetryCount == 1 and 450 or (coverRetryCount == 2 and 750 or 1200)
      scheduleCoverRefresh(nextDelay)
    elseif remaining == 0 then
      coverRetryCount = 0
    end
  end)
end

scheduleCoverRefresh = function(delayMs: number?)
  if delayMs == nil then
    coverRetryCount = 0
  end
  coverRetryPending = true
  coverRetryTimerMs = delayMs or 320
  updateTickMode()
end

local function syncStatusAndData(autoOpenSetup: boolean)
  common.httpGetJson("/api/status", function(data, err)
    if err == nil and type(data) == "table" and data.ok then
      daemonUp = true
      daemonStatus = data
      if type(data.mpris) == "table" and data.mpris.running == true then
        if volumeDraftPct == nil and type(data.mpris.volume) == "number" then
          volumePct = math.clamp(math.floor(data.mpris.volume * 100 + 0.5), 0, 100)
        end
        shuffleMode = data.mpris.shuffle == true and "on" or "off"
        if type(data.mpris.loop) == "string" then
          loopMode = data.mpris.loop
        end
      end
      if activeBackend() == "none" then
        if autoOpenSetup then
          activeView = "setup"
        end
      else
        if #playlists == 0 and not playlistsLoading then
          loadPlaylists()
        end
        if activeView == "setup" and autoOpenSetup then
          activeView = "liked"
        end
        if activeView == "liked" and #trackList == 0 and not tracksLoading then
          loadLiked(false)
        elseif activeView == "queue" and not queueLoading then
          loadQueue(queueCurrent ~= nil or #queueItems > 0)
        end
      end
    else
      daemonUp = false
    end
    render()
  end)
end

local function isTransientNetError(err: any): boolean
  local s = string.lower(tostring(err or ""))
  return string.find(s, "temporary network", 1, true) ~= nil
    or string.find(s, "urlopen", 1, true) ~= nil
    or string.find(s, "ssl", 1, true) ~= nil
    or string.find(s, "eof", 1, true) ~= nil
    or string.find(s, "timed out", 1, true) ~= nil
    or string.find(s, "timeout", 1, true) ~= nil
    or string.find(s, "connection", 1, true) ~= nil
    or string.find(s, "network", 1, true) ~= nil
end

local function scheduleStartupRetry()
  if startupRetryCount >= 12 then
    return
  end
  startupRetryCount += 1
  local target = noctalia.nowMs() + 3000
  if startupRetryAtMs == 0 or target < startupRetryAtMs then
    startupRetryAtMs = target
  end
end

loadPlaylists = function()
  if activeBackend() == "none" then
    return
  end
  playlistsLoading = true
  render()
  common.httpGetJson("/api/playlists", function(data, err)
    playlistsLoading = false
    if err == nil and type(data) == "table" and type(data.playlists) == "table" then
      playlists = data.playlists
      playlistsRev += 1
      if hasUncachedCovers(playlists) then
        scheduleCoverRefresh()
      end
    elseif #playlists == 0 and isTransientNetError(err) then
      scheduleStartupRetry()
    end
    render()
  end)
end

local function scheduleRevealForList(listKey: string)
  local saved = scrollPosByList[listKey]
  if type(saved) == "table" and (tonumber(saved.offset) or 0) >= 25 and (tonumber(saved.bottomIdx) or 1) > 1 then
    pendingRevealListKey = listKey
    revealIgnoreListKey = listKey
    revealIgnoreTargetOff = tonumber(saved.offset) or 0
    revealIgnoreUntilMs = noctalia.nowMs() + 1800
  else
    pendingRevealListKey = ""
    revealIgnoreListKey = ""
    revealIgnoreTargetOff = 0
    revealIgnoreUntilMs = 0
  end
end

local function recordListScroll(listKey: string, off: number, maxOff: number, itemCount: number, hasExtraRow: boolean)
  local now = noctalia.nowMs()
  if revealIgnoreListKey == listKey then
    if now >= revealIgnoreUntilMs or math.abs(off - revealIgnoreTargetOff) <= 95 then
      -- Reveal animation arrived (or settled); resume tracking genuine user scroll
      revealIgnoreListKey = ""
      revealIgnoreUntilMs = 0
    else
      -- Ignore intermediate animateScrollTo frames so saved position is never corrupted
      return
    end
  end
  if off < 25 or itemCount <= 0 then
    scrollPosByList[listKey] = { offset = 0, bottomIdx = 1 }
    return
  end
  local denom = math.max(1, itemCount + (hasExtraRow and 1 or 0))
  local avgStep = (maxOff > 0) and ((maxOff + SCROLL_VIEWPORT_H) / denom) or (TRACK_ROW_HEIGHT + TRACK_ROW_GAP + 12)
  if avgStep < 32 then
    avgStep = TRACK_ROW_HEIGHT + TRACK_ROW_GAP + 12
  end
  -- Noctalia's revealKey scrolls the minimal distance from 0 to bring the target row
  -- onto the bottom edge of the viewport, so saving the bottom-visible row restores
  -- the exact same viewport slice without drifting or overshooting on long lists.
  local bottomIdx = math.clamp(math.floor((off + SCROLL_VIEWPORT_H - avgStep * 0.5) / avgStep) + 1, 1, itemCount)
  scrollPosByList[listKey] = { offset = off, bottomIdx = bottomIdx }
end

local function packScrollChildren(rows: { any }, listKey: string): ({ any }, boolean)
  -- Noctalia caps any single UI container at 256 direct children.
  -- When a list grows beyond 250 items, group into 10-row columns so tracks #257+
  -- and the "Load more" button are never dropped.
  if #rows <= 250 then
    return rows, false
  end
  local chunks = {}
  local chunkSize = 10
  local cIdx = 0
  for startIdx = 1, #rows, chunkSize do
    cIdx += 1
    local group = {}
    local endIdx = math.min(#rows, startIdx + chunkSize - 1)
    for j = startIdx, endIdx do
      table.insert(group, rows[j])
    end
    table.insert(chunks, ui.column({
      key = `chunk-{listKey}-{cIdx}`,
      gap = TRACK_ROW_GAP,
      align = "stretch",
    }, group))
  end
  return chunks, true
end

local function extractNodeKey(node: any): string?
  if type(node) ~= "table" then
    return nil
  end
  if type(node.props) == "table" and type(node.props.key) == "string" and node.props.key ~= "" then
    return node.props.key
  end
  if type(node.key) == "string" and node.key ~= "" then
    return node.key
  end
  return nil
end

local function findNearestRowKey(rows: { any }, targetIdx: number): string?
  local n = #rows
  if n == 0 then
    return nil
  end
  local idx = math.clamp(targetIdx, 1, n)
  local direct = extractNodeKey(rows[idx])
  if direct ~= nil then
    return direct
  end
  for delta = 1, 4 do
    if idx - delta >= 1 then
      local k = extractNodeKey(rows[idx - delta])
      if k ~= nil then
        return k
      end
    end
    if idx + delta <= n then
      local k = extractNodeKey(rows[idx + delta])
      if k ~= nil then
        return k
      end
    end
  end
  return nil
end

local function currentScrollListKey(): string?
  if activeView == "liked" then
    return "liked"
  elseif activeView == "playlist" then
    if selectedPlaylist ~= nil then
      return `pl:{tostring(selectedPlaylist.id or "")}`
    end
    if trackListContextUri ~= "" then
      return `pl:{trackListContextUri}`
    end
  elseif activeView == "album" then
    if type(albumViewData) == "table" and type(albumViewData.album) == "table" then
      local alid = tostring(albumViewData.album.id or "")
      if alid ~= "" then
        return `alb:{alid}`
      end
    end
  elseif activeView == "search" then
    return "search"
  elseif activeView == "artist" then
    if type(artistViewData) == "table" and type(artistViewData.artist) == "table" then
      local aid = tostring(artistViewData.artist.id or "")
      if aid ~= "" then
        return `artist:{aid}`
      end
    end
  elseif activeView == "queue" then
    return "queue"
  elseif activeView == "radio" then
    if type(radioViewData) == "table" and type(radioViewData.seed) == "table" then
      local sid = tostring(radioViewData.seed.id or radioViewData.seed.uri or "")
      if sid ~= "" then
        return `radio:{sid}`
      end
    end
  end
  return nil
end

local function scheduleDeferredOpenReveal()
  local k = currentScrollListKey()
  if k == nil then
    openRevealPending = false
    openRevealTimerMs = 0
    return
  end
  local saved = scrollPosByList[k]
  if type(saved) == "table" and (tonumber(saved.offset) or 0) >= 25 and (tonumber(saved.bottomIdx) or 1) > 1 then
    -- Protect saved scroll position against fresh 0x0 surface mount events, then trigger
    -- revealKey after Noctalia has finished configuring and laying out the layer-shell panel.
    pendingRevealListKey = ""
    revealIgnoreListKey = k
    revealIgnoreTargetOff = tonumber(saved.offset) or 0
    revealIgnoreUntilMs = noctalia.nowMs() + 2200
    openRevealPending = true
    openRevealTimerMs = 140
    updateTickMode()
  else
    openRevealPending = false
    openRevealTimerMs = 0
  end
end

local function restoreActiveViewScroll()
  local k = currentScrollListKey()
  if k ~= nil then
    scheduleRevealForList(k)
  end
end

-- Universal scroll container used by every scrollable view (Liked Songs, Playlists,
-- Albums, Search, Artist, Queue, Track Radio): caches scroll position per listKey,
-- restores it accurately with a one-shot revealKey, and auto-chunks >250 rows.
local function buildCachedScroll(
  listKey: string,
  rows: { any },
  gap: number,
  onScrollExtra: ((number, number) -> ())?
)
  local scrollChildren, isChunked = packScrollChildren(rows, listKey)
  local revealTarget: string? = nil
  if pendingRevealListKey == listKey and #rows > 0 then
    pendingRevealListKey = ""
    local savedPos = scrollPosByList[listKey]
    if type(savedPos) == "table" and (tonumber(savedPos.offset) or 0) >= 25 then
      local targetIdx = math.clamp(tonumber(savedPos.bottomIdx) or 1, 1, #rows)
      if isChunked then
        local chunkIdx = math.floor((targetIdx - 1) / 10) + 1
        revealTarget = `chunk-{listKey}-{chunkIdx}`
      else
        revealTarget = findNearestRowKey(rows, targetIdx)
      end
    end
  end
  local scrollProps: { [string]: any } = {
    key = `cached-scroll-{listKey}`,
    flexGrow = 1,
    gap = gap,
    align = "stretch",
    onScroll = function(offsetStr: string, maxOffsetStr: string)
      local off = tonumber(offsetStr) or 0
      local maxOff = tonumber(maxOffsetStr) or 0
      recordListScroll(listKey, off, maxOff, #rows, false)
      if onScrollExtra ~= nil then
        onScrollExtra(off, maxOff)
      end
    end,
  }
  if revealTarget ~= nil then
    scrollProps.revealKey = revealTarget
  end
  return ui.scroll(scrollProps, scrollChildren)
end

local function mergeFirstPage(existing: { any }, incoming: { any }): { any }
  if #existing <= #incoming then
    return incoming
  end
  -- Keep appended pages intact while updating page 1 cleanly
  local merged = {}
  local seen: { [string]: boolean } = {}
  for _, t in ipairs(incoming) do
    local k = normalizeTrackUri(t.uri or t.id)
    if k ~= "" then
      seen[k] = true
    end
    table.insert(merged, t)
  end
  for i = #incoming + 1, #existing do
    local t = existing[i]
    local k = normalizeTrackUri(t.uri or t.id)
    if k == "" or not seen[k] then
      if k ~= "" then
        seen[k] = true
      end
      table.insert(merged, t)
    end
  end
  return merged
end

loadLiked = function(append: boolean, silent: boolean?)
  if activeBackend() == "none" then
    if not silent then
      activeView = "setup"
      render()
    end
    return
  end
  local isSilent = silent == true and not append
  listReqSeq += 1
  local myListSeq = listReqSeq
  local offset = append and trackListOffset or 0
  if not append and not isSilent then
    likedDirty = false
    trackList = {}
    trackListTitle = tr("nav.liked")
    trackListContextUri = ""
    trackListCover = ""
    trackListOffset = 0
    trackListHasMore = false
    trackListRev += 1
  end
  if not isSilent then
    tracksLoading = true
    contentError = ""
    render()
  end
  common.httpGetJson(`/api/liked?limit=50&offset={offset}`, function(data, err)
    if not isSilent then
      tracksLoading = false
    end
    if err ~= nil or type(data) ~= "table" then
      if not isSilent then
        if not append and #trackList == 0 and isTransientNetError(err) and startupRetryCount < 12 then
          scheduleStartupRetry()
          contentError = ""
        else
          contentError = tostring(err or "Failed to load liked tracks")
        end
        trackListRev += 1
        render()
      end
      return
    end
    startupRetryCount = 0
    startupRetryAtMs = 0
    likedDirty = false
    local incoming = type(data.tracks) == "table" and data.tracks or {}
    for _, t in ipairs(incoming) do
      local u = normalizeTrackUri(t.uri or t.id)
      if u ~= "" then
        likedMap[u] = true
      end
    end
    likedRev += 1

    local prevTracks = (likedCache ~= nil and type(likedCache.tracks) == "table") and likedCache.tracks or trackList
    local nextTracks
    if append then
      nextTracks = {}
      for _, t in ipairs(trackList) do
        table.insert(nextTracks, t)
      end
      for _, t in ipairs(incoming) do
        table.insert(nextTracks, t)
      end
    elseif isSilent and #prevTracks > 0 then
      nextTracks = mergeFirstPage(prevTracks, incoming)
    else
      nextTracks = incoming
    end

    local nextCtx = (type(data.contextUri) == "string" and data.contextUri ~= "") and data.contextUri
      or (likedCache ~= nil and tostring(likedCache.contextUri or ""))
      or trackListContextUri
    local nextTotal = tonumber(data.total) or #nextTracks
    local nextHasMore = (append or not isSilent or #nextTracks <= #incoming) and (data.hasMore == true)
      or (#nextTracks < nextTotal)

    likedCache = {
      tracks = nextTracks,
      total = nextTotal,
      offset = #nextTracks,
      hasMore = nextHasMore,
      contextUri = nextCtx,
      fetchedAtMs = noctalia.nowMs(),
    }

    if activeView == "liked" and (isSilent or myListSeq == listReqSeq) then
      trackList = nextTracks
      trackListTitle = tr("nav.liked")
      trackListContextUri = nextCtx
      trackListCover = ""
      trackListTotal = nextTotal
      trackListOffset = #nextTracks
      trackListHasMore = nextHasMore
      trackListRev += 1
      if hasUncachedCovers(incoming) then
        scheduleCoverRefresh()
      end
      render()
    end
  end)
end

openLikedView = function(forceRefresh: boolean?)
  activeView = "liked"
  contentError = ""
  updateTickMode()
  if not forceRefresh and likedCache ~= nil and type(likedCache.tracks) == "table" and #likedCache.tracks > 0 then
    trackList = likedCache.tracks
    trackListTitle = tr("nav.liked")
    trackListContextUri = tostring(likedCache.contextUri or "")
    trackListCover = ""
    trackListTotal = tonumber(likedCache.total) or #trackList
    trackListOffset = #trackList
    trackListHasMore = likedCache.hasMore == true
    tracksLoading = false
    trackListRev += 1
    scheduleRevealForList("liked")
    render()
    local age = noctalia.nowMs() - (tonumber(likedCache.fetchedAtMs) or 0)
    if likedDirty or age > CACHE_TTL_MS then
      loadLiked(false, true)
    end
    return
  end
  loadLiked(false, false)
end

loadPlaylistTracks = function(pl: { [string]: any }, append: boolean, silent: boolean?)
  if activeBackend() == "none" then
    if not silent then
      activeView = "setup"
      render()
    end
    return
  end
  local pidRaw = tostring(pl.id or "")
  local isSilent = silent == true and not append
  listReqSeq += 1
  local myListSeq = listReqSeq
  local offset = append and trackListOffset or 0
  if not append and not isSilent then
    selectedPlaylist = pl
    trackList = {}
    trackListTitle = tostring(pl.name or "")
    trackListContextUri = tostring(pl.uri or "")
    trackListCover = tostring(pl.coverPath or "")
    trackListOffset = 0
    trackListHasMore = false
    trackListRev += 1
  end
  if not isSilent then
    tracksLoading = true
    contentError = ""
    render()
  end
  local pid = noctalia.string.urlEncode(pidRaw)
  common.httpGetJson(`/api/playlist?id={pid}&limit=50&offset={offset}`, function(data, err)
    if not isSilent then
      tracksLoading = false
    end
    if err ~= nil or type(data) ~= "table" then
      if not isSilent then
        local errStr = tostring(err or "Failed to load playlist")
        if errStr:find("403", 1, true) ~= nil then
          contentError = tr("tracks.foreign_playlist_403")
        else
          contentError = errStr
        end
        trackListRev += 1
        render()
      end
      return
    end
    local incoming = type(data.tracks) == "table" and data.tracks or {}
    local existingEntry = pidRaw ~= "" and playlistCache[pidRaw] or nil
    local prevTracks = (existingEntry ~= nil and type(existingEntry.tracks) == "table") and existingEntry.tracks or trackList
    local nextTracks
    if append then
      nextTracks = {}
      for _, t in ipairs(trackList) do
        table.insert(nextTracks, t)
      end
      for _, t in ipairs(incoming) do
        table.insert(nextTracks, t)
      end
    elseif isSilent and #prevTracks > 0 then
      nextTracks = mergeFirstPage(prevTracks, incoming)
    else
      nextTracks = incoming
    end

    local nextCtx = (type(data.contextUri) == "string" and data.contextUri ~= "") and data.contextUri
      or tostring(pl.uri or "")
    local nextTotal = tonumber(data.total) or #nextTracks
    local nextHasMore = (append or not isSilent or #nextTracks <= #incoming) and (data.hasMore == true)
      or (#nextTracks < nextTotal)
    local nextCover = tostring(pl.coverPath or "")
    local nextTitle = tostring(pl.name or "")

    if pidRaw ~= "" then
      playlistCache[pidRaw] = {
        tracks = nextTracks,
        total = nextTotal,
        offset = #nextTracks,
        hasMore = nextHasMore,
        contextUri = nextCtx,
        cover = nextCover,
        title = nextTitle,
        fetchedAtMs = noctalia.nowMs(),
      }
    end

    local stillSelected = activeView == "playlist"
      and selectedPlaylist ~= nil
      and tostring(selectedPlaylist.id or "") == pidRaw
    if stillSelected and (isSilent or myListSeq == listReqSeq) then
      trackList = nextTracks
      trackListTitle = nextTitle
      trackListContextUri = nextCtx
      trackListCover = nextCover
      trackListTotal = nextTotal
      trackListOffset = #nextTracks
      trackListHasMore = nextHasMore
      trackListRev += 1
      checkLikedTracks(incoming)
      if hasUncachedCovers(incoming) then
        scheduleCoverRefresh()
      end
      render()
    end
  end)
end

openPlaylistView = function(pl: { [string]: any }, forceRefresh: boolean?)
  local pidRaw = tostring(pl.id or "")
  activeView = "playlist"
  selectedPlaylist = pl
  contentError = ""
  updateTickMode()
  local cached = pidRaw ~= "" and playlistCache[pidRaw] or nil
  if not forceRefresh and cached ~= nil and type(cached.tracks) == "table" and #cached.tracks > 0 then
    trackList = cached.tracks
    trackListTitle = tostring(pl.name or cached.title or "")
    trackListContextUri = tostring(cached.contextUri or pl.uri or "")
    trackListCover = coverExists(pl.coverPath) and tostring(pl.coverPath) or tostring(cached.cover or "")
    trackListTotal = tonumber(cached.total) or #trackList
    trackListOffset = #trackList
    trackListHasMore = cached.hasMore == true
    tracksLoading = false
    trackListRev += 1
    scheduleRevealForList(`pl:{pidRaw}`)
    render()
    local age = noctalia.nowMs() - (tonumber(cached.fetchedAtMs) or 0)
    if age > CACHE_TTL_MS then
      loadPlaylistTracks(pl, false, true)
    end
    return
  end
  loadPlaylistTracks(pl, false, false)
end

runSearch = function(query: string)
  local q = noctalia.string.trim(query)
  searchQuery = q
  activeView = "search"
  scrollPosByList["search"] = nil
  if q == "" then
    searchResults = {}
    searchLoading = false
    contentError = ""
    render()
    return
  end
  if activeBackend() == "none" then
    contentError = tr("launcher.not_connected")
    render()
    return
  end
  searchLoading = true
  contentError = ""
  render()
  local lim = common.searchLimit()
  common.httpGetJson(`/api/search?q={noctalia.string.urlEncode(q)}&limit={lim}&wait_covers=0&rich=1`, function(data, err)
    searchLoading = false
    if err ~= nil or type(data) ~= "table" then
      contentError = tostring(err or "Search failed")
      render()
      return
    end
    searchResults = type(data.tracks) == "table" and data.tracks or {}
    searchArtists = type(data.artists) == "table" and data.artists or {}
    searchAlbums = type(data.albums) == "table" and data.albums or {}
    checkLikedTracks(searchResults)
    if hasUncachedCovers(searchResults) or hasUncachedCovers(searchArtists) or hasUncachedCovers(searchAlbums) then
      scheduleCoverRefresh()
    end
    render()
  end)
end

local function openArtist(artist: { [string]: any }, forceRefresh: boolean?)
  local aid = tostring(artist.id or "")
  if aid == "" then
    return
  end
  activeView = "artist"
  contentError = ""
  updateTickMode()

  local cached = artistCache[aid]
  if not forceRefresh and cached ~= nil and type(cached.data) == "table" then
    artistViewData = cached.data
    artistLoading = false
    scheduleRevealForList(`artist:{aid}`)
    render()
    local age = noctalia.nowMs() - (tonumber(cached.fetchedAtMs) or 0)
    if age <= CACHE_TTL_MS then
      return
    end
  else
    artistViewData = { artist = artist, tracks = {}, albums = {} }
    artistLoading = true
    render()
  end

  local qs = `id={noctalia.string.urlEncode(aid)}&name={noctalia.string.urlEncode(tostring(artist.name or ""))}`
  common.httpGetJson(`/api/artist?{qs}`, function(data, err)
    artistLoading = false
    if err ~= nil or type(data) ~= "table" then
      if cached == nil then
        contentError = tostring(err or "Failed to load artist")
        render()
      end
      return
    end
    if type(data.artist) == "table" and not coverExists(data.artist.coverPath) and coverExists(artist.coverPath) then
      data.artist.coverPath = artist.coverPath
    end
    artistCache[aid] = { data = data, fetchedAtMs = noctalia.nowMs() }
    if activeView == "artist" and type(artistViewData) == "table" and type(artistViewData.artist) == "table" and tostring(artistViewData.artist.id or "") == aid then
      artistViewData = data
      checkLikedTracks(data.tracks or {})
      local needCovers = (type(data.artist) == "table" and type(data.artist.coverUrl) == "string" and data.artist.coverUrl ~= "" and not coverExists(data.artist.coverPath))
        or hasUncachedCovers(data.tracks or {})
        or hasUncachedCovers(data.albums or {})
      if needCovers then
        scheduleCoverRefresh()
      end
      render()
    end
  end)
end

local function openAlbum(album: { [string]: any }, returnView: string, forceRefresh: boolean?)
  local alid = tostring(album.id or "")
  if alid == "" then
    return
  end
  albumReturnView = returnView
  activeView = "album"
  contentError = ""
  updateTickMode()

  local cached = albumCache[alid]
  if not forceRefresh and cached ~= nil and type(cached.data) == "table" then
    albumViewData = cached.data
    albumLoading = false
    scheduleRevealForList(`alb:{alid}`)
    render()
    local age = noctalia.nowMs() - (tonumber(cached.fetchedAtMs) or 0)
    if age <= CACHE_TTL_MS then
      return
    end
  else
    albumViewData = { album = album, tracks = {} }
    albumLoading = true
    render()
  end

  common.httpGetJson(`/api/album?id={noctalia.string.urlEncode(alid)}`, function(data, err)
    albumLoading = false
    if err ~= nil or type(data) ~= "table" then
      if cached == nil then
        contentError = tostring(err or "Failed to load album")
        render()
      end
      return
    end
    if type(data.album) == "table" and not coverExists(data.album.coverPath) and coverExists(album.coverPath) then
      data.album.coverPath = album.coverPath
    end
    -- Inherit already-cached album cover onto album tracks so track thumbnails render immediately
    local readyAlbumCover = type(data.album) == "table" and coverExists(data.album.coverPath) and tostring(data.album.coverPath) or ""
    if readyAlbumCover ~= "" and type(data.tracks) == "table" then
      for _, t in ipairs(data.tracks) do
        if type(t) == "table" and not coverExists(t.coverPath) then
          t.coverPath = readyAlbumCover
        end
      end
    end
    albumCache[alid] = { data = data, fetchedAtMs = noctalia.nowMs() }
    if activeView == "album" and type(albumViewData) == "table" and type(albumViewData.album) == "table" and tostring(albumViewData.album.id or "") == alid then
      albumViewData = data
      checkLikedTracks(data.tracks or {})
      local needCovers = (type(data.album) == "table" and type(data.album.coverUrl) == "string" and data.album.coverUrl ~= "" and not coverExists(data.album.coverPath))
        or hasUncachedCovers(data.tracks or {})
      if needCovers then
        scheduleCoverRefresh()
      end
      render()
    end
  end)
end

startTrackRadio = function(track: { [string]: any })
  local u = normalizeTrackUri(track.uri or track.id)
  if u == "" then
    return
  end
  if activeBackend() == "none" then
    noctalia.notifyError(tr("title"), tr("launcher.not_connected"))
    return
  end
  if activeView ~= "radio" then
    radioReturnView = activeView
  end
  activeView = "radio"
  radioViewData = { seed = track, tracks = {} }
  radioLoading = true
  contentError = ""
  updateTickMode()
  render()
  common.httpPostJson("/api/radio/track", {
    uri = u,
    name = tostring(track.name or track.title or ""),
    artists = tostring(track.artists or track.artist or ""),
  }, function(data, err)
    radioLoading = false
    if err ~= nil or type(data) ~= "table" then
      contentError = tostring(err or "Failed to start Track Radio")
      noctalia.notifyError(tr("title"), contentError)
      render()
      return
    end
    radioViewData = data
    checkLikedTracks(data.tracks or {})
    if hasUncachedCovers(data.tracks or {}) then
      scheduleCoverRefresh()
    end
    local seedTitle = type(data.seed) == "table" and tostring(data.seed.name or "") or tostring(track.name or track.title or "")
    noctalia.notify(tr("radio.started"), seedTitle)
    render()
  end)
end

loadQueue = function(silent: boolean?)
  if activeBackend() == "none" then
    if not silent then
      activeView = "setup"
      render()
    end
    return
  end
  local isSilent = silent == true and (queueCurrent ~= nil or #queueItems > 0)
  if not isSilent then
    queueLoading = true
    contentError = ""
    render()
  end
  common.httpGetJson("/api/queue", function(data, err)
    queueLoading = false
    if err ~= nil or type(data) ~= "table" then
      if not isSilent then
        contentError = tostring(err or "Queue unavailable")
        render()
      end
      return
    end
    queueCurrent = type(data.current) == "table" and data.current or nil
    queueItems = type(data.queue) == "table" and data.queue or {}
    queueFetchedAtMs = noctalia.nowMs()
    if queueCurrent ~= nil then
      checkLikedTracks({ queueCurrent })
    end
    checkLikedTracks(queueItems)
    if hasUncachedCovers(queueItems) then
      scheduleCoverRefresh()
    end
    render()
  end)
end

openQueueView = function(forceRefresh: boolean?)
  activeView = "queue"
  contentError = ""
  updateTickMode()
  local hasCached = queueCurrent ~= nil or #queueItems > 0
  if not forceRefresh and hasCached then
    scheduleRevealForList("queue")
    render()
    -- Refresh queue silently in background without wiping the list or resetting scroll
    loadQueue(true)
    return
  end
  loadQueue(false)
end

-- ── UI Components ────────────────────────────────────────────────────────────

local function coverThumb(path: string?, size: number, fallbackGlyph: string, radiusPx: number)
  if coverExists(path) then
    return ui.image({
      path = path,
      width = size,
      height = size,
      radius = rad(radiusPx),
      fit = "cover",
    })
  end
  return ui.row({
    width = size,
    height = size,
    radius = rad(radiusPx),
    fill = "surface",
    align = "center",
    justify = "center",
  }, {
    ui.glyph({ name = fallbackGlyph, size = math.floor(size * 0.48), color = "on_surface_variant" }),
  })
end

local function navItem(id: string, label: string, glyphName: string)
  local active = activeView == id
  return ui.row({
    key = `nav-{id}-{if active then "on" else "off"}`,
    gap = 10,
    paddingH = 10,
    paddingV = 8,
    radius = rad(8),
    align = "center",
    fill = active and "primary/0.18" or "surface_container",
    onClick = function()
      if id == "liked" then
        openLikedView(false)
        return
      elseif id == "queue" then
        openQueueView(false)
        return
      end
      activeView = id
      contentError = ""
      updateTickMode()
      if id == "search" then
        scheduleRevealForList("search")
        render()
      elseif id == "setup" then
        syncStatusAndData(false)
      else
        render()
      end
    end,
  }, {
    ui.glyph({
      name = glyphName,
      size = 16,
      color = active and "primary" or "on_surface_variant",
    }),
    ui.label({
      text = label,
      fontSize = 13,
      fontWeight = active and "semibold" or "normal",
      color = active and "primary" or "on_surface",
      maxLines = 1,
      flexGrow = 1,
    }),
  })
end

local function buildSidebar()
  local selId = selectedPlaylist ~= nil and tostring(selectedPlaylist.id or "") or ""
  local selAlbumId = (type(albumViewData) == "table" and type(albumViewData.album) == "table")
      and tostring(albumViewData.album.id or "")
    or ""
  local retryingPl = startupRetryAtMs > 0 and #playlists == 0
  local key = `{activeView}|{selId}|{selAlbumId}|{playlistsRev}|{if playlistsLoading then "1" else "0"}|{if retryingPl then "1" else "0"}|{activeBackend()}|{cornerRadiusScale}`
  if key == cachedSidebarKey and cachedSidebarNode ~= nil then
    return cachedSidebarNode
  end

  local playlistNodes = {}
  if (playlistsLoading or retryingPl) and #playlists == 0 then
    table.insert(playlistNodes, ui.label({
      text = tr("common.loading"),
      fontSize = 12,
      color = "on_surface_variant",
    }))
  elseif #playlists == 0 then
    table.insert(playlistNodes, ui.label({
      text = activeBackend() == "none" and tr("status.offline") or tr("tracks.empty"),
      fontSize = 12,
      color = "on_surface_variant",
    }))
  else
    for _, pl in ipairs(playlists) do
      local pid = tostring(pl.id or "")
      local isAlbum = pl.kind == "album"
      local isSelected = (not isAlbum and activeView == "playlist" and selId == pid)
        or (isAlbum and activeView == "album" and selAlbumId == pid)
      table.insert(playlistNodes, ui.row({
        key = `pl-{isAlbum and "a" or "p"}-{pid}-{if isSelected then "s" else "n"}`,
        gap = 8,
        paddingH = 8,
        paddingV = 6,
        radius = rad(8),
        align = "center",
        fill = isSelected and "primary/0.18" or "surface_container",
        onClick = function()
          if isAlbum then
            openAlbum(pl, activeView == "album" and albumReturnView or activeView)
          else
            openPlaylistView(pl, false)
          end
        end,
      }, {
        coverThumb(pl.coverPath, 24, isAlbum and "disc" or "playlist", 5),
        ui.label({
          text = tostring(pl.name or ""),
          fontSize = 12,
          fontWeight = isSelected and "semibold" or "normal",
          color = isSelected and "primary" or "on_surface",
          maxLines = 1,
          flexGrow = 1,
        }),
      }))
    end
  end

  local node = ui.column({
    width = 235,
    fill = "surface_container",
    radius = rad(12),
    padding = 10,
    gap = 6,
    align = "stretch",
  }, {
    navItem("search", tr("nav.search"), "search"),
    navItem("liked", tr("nav.liked"), "heart"),
    navItem("queue", tr("nav.queue"), "list-details"),
    navItem("lyrics", tr("nav.lyrics"), "microphone-2"),
    navItem("setup", tr("nav.setup"), activeBackend() ~= "none" and "plug-connected" or "plug-connected-x"),
    ui.separator({ color = "outline_variant", spacing = 4 }),
    ui.row({ align = "center", justify = "space_between", paddingH = 4 }, {
      ui.label({
        text = tr("nav.playlists"),
        fontSize = 11,
        fontWeight = "semibold",
        color = "on_surface_variant",
        flexGrow = 1,
      }),
      ui.button({
        key = "pl-refresh",
        glyph = "refresh",
        glyphSize = 13,
        variant = "ghost",
        controlSize = "sm",
        tooltip = tr("common.refresh"),
        onClick = function()
          loadPlaylists()
        end,
      }),
    }),
    ui.scroll({ key = "sidebar-playlists", flexGrow = 1, gap = 2, align = "stretch" }, playlistNodes),
  })
  cachedSidebarKey = key
  cachedSidebarNode = node
  return node
end

local function buildTrackRow(track: { [string]: any }, idx: number, contextUri: string?, playingTrackId: string, listUris: { string }?)
  local uri = tostring(track.uri or "")
  local tid = tostring(track.id or "")
  local ctxKey = `trk-{idx}-{uri}`
  local rowTrackKey = extractTrackKey(tid ~= "" and tid or uri)
  local activeKey = extractTrackKey(playingTrackId)
  local isPlaying = activeKey ~= "" and (rowTrackKey == activeKey or (uri ~= "" and uri:find(activeKey, 1, true) ~= nil))
  local liked = isTrackLiked(uri ~= "" and uri or tid)
  contextTracks[ctxKey] = { track = track, contextUri = contextUri, listUris = listUris }

  local subtitle = tostring(track.artists or "")
  if type(track.album) == "string" and track.album ~= "" then
    subtitle ..= ` · {track.album}`
  end

  local titleNodes = {}
  if isPlaying then
    table.insert(titleNodes, ui.glyph({ name = "volume", size = 14, color = "primary" }))
  end
  table.insert(titleNodes, ui.label({
    text = tostring(track.name or ""),
    fontSize = 13,
    fontWeight = isPlaying and "bold" or "medium",
    color = isPlaying and "primary" or "on_surface",
    maxLines = 1,
    flexGrow = 1,
  }))

  return ui.row({
    key = `{ctxKey}-{if isPlaying then "a" else "i"}`,
    height = TRACK_ROW_HEIGHT,
    gap = 10,
    paddingH = 10,
    paddingV = 6,
    radius = rad(8),
    align = "center",
    fill = isPlaying and "primary/0.24" or "surface_container",
    border = isPlaying and "primary" or nil,
    borderWidth = isPlaying and 1 or 0,
    onClick = function()
      playTrack(uri, contextUri, tostring(track.albumUri or ""), listUris, track)
    end,
  }, {
    coverThumb(track.coverPath, 38, "music", 6),
    ui.column({ flexGrow = 1, gap = 2, align = "stretch" }, {
      ui.row({ gap = 6, align = "center" }, titleNodes),
      ui.label({
        text = subtitle,
        fontSize = 11,
        color = isPlaying and "on_surface" or "on_surface_variant",
        maxLines = 1,
      }),
    }),
    ui.label({
      text = common.formatMs(track.durationMs),
      fontSize = 11,
      fontWeight = isPlaying and "semibold" or "normal",
      color = isPlaying and "primary" or "on_surface_variant",
    }),
    ui.button({
      key = `lbtn-{idx}-{uri}-{if liked then "1" else "0"}`,
      glyph = liked and "heart-filled" or "heart",
      glyphSize = 15,
      variant = liked and "secondary" or "ghost",
      controlSize = "sm",
      tooltip = liked and tr("tracks.unlike") or tr("tracks.like"),
      onClick = function()
        toggleLikeTrack(uri ~= "" and uri or tid, tostring(track.name or ""))
      end,
    }),
    ui.button({
      key = `rbtn-{idx}-{uri}`,
      glyph = "radio",
      glyphSize = 15,
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("tracks.radio"),
      onClick = function()
        startTrackRadio(track)
      end,
    }),
    ui.button({
      key = `qbtn-{idx}-{uri}`,
      glyph = "playlist-add",
      glyphSize = 15,
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("tracks.add_queue"),
      onClick = function()
        enqueueTrack(track)
      end,
      onRightClick = function()
        panel.openContextMenu({
          items = {
            { id = "play", label = tr("menu.play") },
            { id = "like", label = liked and tr("tracks.unlike") or tr("tracks.like") },
            { id = "radio", label = tr("tracks.radio") },
            { id = "queue", label = tr("menu.queue") },
            { kind = "separator" },
            { id = "copy_uri", label = tr("menu.copy_uri") },
          },
          onActivate = "onTrackMenuAction",
          context = ctxKey,
        })
      end,
    }),
  })
end

local function buildTrackListView(playingTrackId: string)
  local headerChildren = {
    coverThumb(
      trackListCover,
      54,
      activeView == "liked" and "heart-filled" or "playlist",
      10
    ),
    ui.column({ flexGrow = 1, gap = 3, align = "stretch" }, {
      ui.label({
        text = trackListTitle ~= "" and trackListTitle or tr("nav.liked"),
        fontSize = 18,
        fontWeight = "bold",
        color = "on_surface",
        maxLines = 1,
      }),
      ui.label({
        text = tr("tracks.count", { count = trackListTotal }),
        fontSize = 12,
        color = "on_surface_variant",
      }),
    }),
  }

  table.insert(headerChildren, ui.button({
    key = `trk-refresh-{activeView}`,
    glyph = "refresh",
    glyphSize = 15,
    variant = "ghost",
    controlSize = "sm",
    tooltip = tr("common.refresh"),
    onClick = function()
      if activeView == "liked" then
        openLikedView(true)
      elseif selectedPlaylist ~= nil then
        openPlaylistView(selectedPlaylist, true)
      end
    end,
  }))

  if trackListContextUri ~= "" or #trackList > 0 then
    table.insert(headerChildren, ui.button({
      key = "play-collection",
      text = tr("tracks.play_all"),
      glyph = "player-play-filled",
      variant = "primary",
      controlSize = "sm",
      onClick = function()
        if activeView == "liked" and #trackList > 0 then
          local likedUris = {}
          local cap = math.min(#trackList, 100)
          for j = 1, cap do
            local u = tostring(trackList[j].uri or "")
            if u ~= "" then
              table.insert(likedUris, u)
            end
          end
          playTrack(
            tostring(trackList[1].uri or ""),
            trackListContextUri ~= "" and trackListContextUri or nil,
            nil,
            likedUris,
            trackList[1]
          )
        elseif trackListContextUri ~= "" then
          playTrack(trackListContextUri, nil, nil, nil, #trackList > 0 and trackList[1] or nil)
        elseif #trackList > 0 then
          playTrack(tostring(trackList[1].uri or ""), nil, nil, nil, trackList[1])
        end
      end,
    }))
  end

  local totalLoaded = #trackList
  local retryingLoad = startupRetryAtMs > 0 and totalLoaded == 0 and contentError == ""
  local listKey = activeView == "liked" and "liked"
    or (selectedPlaylist ~= nil and `pl:{tostring(selectedPlaylist.id or "")}` or `pl:{trackListContextUri}`)
  local rowsCacheKey = `{listKey}|{trackListRev}|{likedRev}|{playingTrackId}|{if tracksLoading then "1" else "0"}|{if retryingLoad then "1" else "0"}|{if trackListHasMore then "1" else "0"}|{contentError}|{cornerRadiusScale}`

  local rows
  if rowsCacheKey == cachedTracksKey and cachedTracksRows ~= nil then
    rows = cachedTracksRows
  else
    rows = {}
    if contentError ~= "" then
      table.insert(rows, ui.label({ text = contentError, color = "error", fontSize = 13 }))
    elseif (tracksLoading or retryingLoad) and totalLoaded == 0 then
      table.insert(rows, ui.label({ text = tr("common.loading"), color = "on_surface_variant", fontSize = 13 }))
    elseif totalLoaded == 0 then
      table.insert(rows, ui.label({ text = tr("tracks.empty"), color = "on_surface_variant", fontSize = 13 }))
    else
      local ctxUri = trackListContextUri ~= "" and trackListContextUri or nil
      local listUris: { string }? = nil
      if activeView == "liked" then
        if cachedLikedUrisRev ~= trackListRev or cachedLikedUris == nil then
          local uList = {}
          local cap = math.min(totalLoaded, 100)
          for j = 1, cap do
            local u = tostring(trackList[j].uri or "")
            if u ~= "" then
              table.insert(uList, u)
            end
          end
          cachedLikedUris = uList
          cachedLikedUrisRev = trackListRev
        end
        listUris = cachedLikedUris
      end
      -- Per-list, per-row memoization: switching tracks or tabs even with 200-500 tracks
      -- only rebuilds the 1-2 rows whose active/liked/cover state changed (< 1ms).
      local rowPool = cachedRowNodesByList[listKey]
      if rowPool == nil then
        rowPool = {}
        cachedRowNodesByList[listKey] = rowPool
      end
      local activeKey = extractTrackKey(playingTrackId)
      for i = 1, totalLoaded do
        local t = trackList[i]
        local u = tostring(t.uri or "")
        local tid = tostring(t.id or "")
        local rkId = extractTrackKey(tid ~= "" and tid or u)
        local isP = activeKey ~= "" and (rkId == activeKey or (u ~= "" and u:find(activeKey, 1, true) ~= nil))
        local isL = isTrackLiked(u ~= "" and u or tid)
        local rKey = `{u}|{if isP then "1" else "0"}|{if isL then "1" else "0"}|{tostring(t.coverPath or "")}|{cornerRadiusScale}`
        local cached = rowPool[i]
        if cached ~= nil and cached.key == rKey then
          table.insert(rows, cached.node)
        else
          local node = buildTrackRow(t, i, ctxUri, playingTrackId, listUris)
          rowPool[i] = { key = rKey, node = node }
          table.insert(rows, node)
        end
      end
      for extra = totalLoaded + 1, #rowPool do
        rowPool[extra] = nil
      end
      if trackListHasMore then
        table.insert(rows, ui.row({ key = "load-more-row", justify = "center", paddingV = 8 }, {
          ui.button({
            key = `load-more-{trackListOffset}`,
            text = tracksLoading and tr("common.loading") or tr("tracks.load_more"),
            variant = "ghost",
            controlSize = "sm",
            enabled = not tracksLoading,
            onClick = function()
              if activeView == "liked" then
                loadLiked(true)
              elseif selectedPlaylist ~= nil then
                loadPlaylistTracks(selectedPlaylist, true)
              end
            end,
          }),
        }))
      end
    end
    cachedTracksKey = rowsCacheKey
    cachedTracksRows = rows
  end

  return ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, {
    ui.row({ gap = 12, align = "center" }, headerChildren),
    ui.separator({ color = "outline_variant", spacing = 2 }),
    buildCachedScroll(listKey, rows, TRACK_ROW_GAP, function(off: number, maxOff: number)
      if maxOff > 0 and (maxOff - off) <= 260 and trackListHasMore and not tracksLoading then
        if activeView == "liked" then
          loadLiked(true)
        elseif selectedPlaylist ~= nil then
          loadPlaylistTracks(selectedPlaylist, true)
        end
      end
    end),
  })
end

local function albumTypeLabel(atype: string?): string
  if atype == "single" then
    return tr("album.type_single")
  elseif atype == "compilation" then
    return tr("album.type_compilation")
  end
  return tr("album.type_album")
end

local function buildAlbumRow(album: { [string]: any }, idx: number, returnView: string)
  local alUri = tostring(album.uri or "")
  local metaParts = {}
  if type(album.artists) == "string" and album.artists ~= "" then
    table.insert(metaParts, album.artists)
  end
  if type(album.year) == "string" and album.year ~= "" then
    table.insert(metaParts, album.year)
  end
  table.insert(metaParts, albumTypeLabel(album.albumType))
  local sub = table.concat(metaParts, " · ")

  return ui.row({
    key = `alb-{idx}-{alUri}`,
    height = 56,
    gap = 10,
    paddingH = 10,
    paddingV = 6,
    radius = rad(8),
    align = "center",
    fill = "surface",
    onClick = function()
      openAlbum(album, returnView)
    end,
  }, {
    coverThumb(album.coverPath, 42, "disc", 6),
    ui.column({ flexGrow = 1, gap = 2, align = "stretch" }, {
      ui.label({
        text = tostring(album.name or ""),
        fontSize = 13,
        fontWeight = "semibold",
        color = "on_surface",
        maxLines = 1,
      }),
      ui.label({
        text = sub,
        fontSize = 11,
        color = "on_surface_variant",
        maxLines = 1,
      }),
    }),
    ui.button({
      key = `alb-play-{idx}-{alUri}`,
      glyph = "player-play-filled",
      glyphSize = 14,
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("tracks.play_all"),
      onClick = function()
        playTrack(alUri, nil)
      end,
    }),
    ui.glyph({ name = "chevron-right", size = 15, color = "on_surface_variant" }),
  })
end

local function buildSearchView(playingTrackId: string)
  local rows = {}
  if contentError ~= "" then
    table.insert(rows, ui.label({ text = contentError, color = "error", fontSize = 13 }))
  elseif searchLoading then
    table.insert(rows, ui.label({ text = tr("common.loading"), color = "on_surface_variant", fontSize = 13 }))
  elseif searchQuery == "" then
    table.insert(rows, ui.column({ paddingV = 40, gap = 8, align = "center" }, {
      ui.glyph({ name = "search", size = 36, color = "on_surface_variant" }),
      ui.label({ text = tr("search.empty"), color = "on_surface_variant", fontSize = 13 }),
    }))
  elseif #searchResults == 0 and #searchArtists == 0 and #searchAlbums == 0 then
    table.insert(rows, ui.column({ paddingV = 40, gap = 8, align = "center" }, {
      ui.glyph({ name = "music", size = 36, color = "on_surface_variant" }),
      ui.label({ text = tr("search.no_results"), color = "on_surface_variant", fontSize = 13 }),
    }))
  else
    -- Top matching artist hero card (Spotify-style)
    if #searchArtists > 0 then
      local top = searchArtists[1]
      table.insert(rows, ui.row({
        key = `top-artist-{top.id}`,
        gap = 12,
        padding = 12,
        radius = rad(10),
        fill = "surface",
        border = "outline_variant",
        borderWidth = 1,
        align = "center",
        onClick = function()
          openArtist(top)
        end,
      }, {
        coverThumb(top.coverPath, 56, "headphones", 28),
        ui.column({ flexGrow = 1, gap = 4, align = "stretch" }, {
          ui.label({
            text = tostring(top.name or ""),
            fontSize = 17,
            fontWeight = "bold",
            color = "on_surface",
            maxLines = 1,
          }),
          ui.row({ gap = 6, align = "center" }, {
            ui.row({ fill = "primary/0.16", radius = rad(6), paddingH = 7, paddingV = 2 }, {
              ui.label({ text = tr("search.top_artist"), fontSize = 11, fontWeight = "semibold", color = "primary" }),
            }),
          }),
        }),
        ui.button({
          key = `top-artist-play-{top.id}`,
          text = tr("tracks.play_all"),
          glyph = "player-play-filled",
          variant = "primary",
          controlSize = "sm",
          onClick = function()
            playTrack(tostring(top.uri or ""), nil)
          end,
        }),
        ui.glyph({ name = "chevron-right", size = 18, color = "on_surface_variant" }),
      }))

      if #searchArtists > 1 then
        local moreArtists = {}
        for i = 2, math.min(#searchArtists, 5) do
          local a = searchArtists[i]
          table.insert(moreArtists, ui.row({
            key = `artist-chip-{a.id}`,
            gap = 6,
            paddingH = 8,
            paddingV = 5,
            radius = rad(14),
            fill = "surface",
            align = "center",
            onClick = function()
              openArtist(a)
            end,
          }, {
            coverThumb(a.coverPath, 22, "headphones", 11),
            ui.label({ text = tostring(a.name or ""), fontSize = 12, color = "on_surface", maxLines = 1 }),
          }))
        end
        table.insert(rows, ui.row({ gap = 6, align = "center" }, moreArtists))
      end
    end

    if #searchResults > 0 then
      table.insert(rows, ui.label({
        text = tr("search.tracks"),
        fontSize = 13,
        fontWeight = "bold",
        color = "on_surface",
      }))
      for i, t in ipairs(searchResults) do
        table.insert(rows, buildTrackRow(t, i, nil, playingTrackId))
      end
    end

    if #searchAlbums > 0 then
      table.insert(rows, ui.separator({ color = "outline_variant", spacing = 4 }))
      table.insert(rows, ui.label({
        text = tr("search.albums"),
        fontSize = 13,
        fontWeight = "bold",
        color = "on_surface",
      }))
      for i, alb in ipairs(searchAlbums) do
        table.insert(rows, buildAlbumRow(alb, i, "search"))
      end
    end
  end

  return ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, {
    ui.label({
      text = searchQuery ~= "" and `{tr("nav.search")}: {searchQuery}` or tr("nav.search"),
      fontSize = 16,
      fontWeight = "bold",
      color = "on_surface",
      maxLines = 1,
    }),
    buildCachedScroll("search", rows, 5, nil),
  })
end

local function buildArtistView(playingTrackId: string)
  local artist = type(artistViewData) == "table" and artistViewData.artist or {}
  local tracks = type(artistViewData) == "table" and artistViewData.tracks or {}
  local albums = type(artistViewData) == "table" and artistViewData.albums or {}
  local artistUri = tostring(artist.uri or "")

  local header = ui.row({ gap = 12, align = "center" }, {
    ui.button({
      key = "artist-back",
      glyph = "chevron-left",
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("common.back"),
      onClick = function()
        activeView = "search"
        restoreActiveViewScroll()
        render()
      end,
    }),
    coverThumb(artist.coverPath, 58, "headphones", 29),
    ui.column({ flexGrow = 1, gap = 3, align = "stretch" }, {
      ui.label({
        text = tostring(artist.name or ""),
        fontSize = 19,
        fontWeight = "bold",
        color = "on_surface",
        maxLines = 1,
      }),
      ui.label({ text = tr("search.top_artist"), fontSize = 12, color = "primary" }),
    }),
    if artistUri ~= ""
      then ui.button({
        key = "artist-play",
        text = tr("tracks.play_all"),
        glyph = "player-play-filled",
        variant = "primary",
        controlSize = "sm",
        onClick = function()
          playTrack(artistUri, nil)
        end,
      })
      else ui.spacer({ width = 0, height = 0 }),
  })

  local rows = {}
  if contentError ~= "" then
    table.insert(rows, ui.label({ text = contentError, color = "error", fontSize = 13 }))
  elseif artistLoading and #tracks == 0 and #albums == 0 then
    table.insert(rows, ui.label({ text = tr("common.loading"), color = "on_surface_variant", fontSize = 13 }))
  else
    if #tracks > 0 then
      table.insert(rows, ui.label({
        text = tr("artist.popular"),
        fontSize = 13,
        fontWeight = "bold",
        color = "on_surface",
      }))
      for i, t in ipairs(tracks) do
        table.insert(rows, buildTrackRow(t, i, nil, playingTrackId))
      end
    end
    if #albums > 0 then
      table.insert(rows, ui.separator({ color = "outline_variant", spacing = 4 }))
      table.insert(rows, ui.label({
        text = tr("artist.releases"),
        fontSize = 13,
        fontWeight = "bold",
        color = "on_surface",
      }))
      for i, alb in ipairs(albums) do
        table.insert(rows, buildAlbumRow(alb, i, "artist"))
      end
    end
  end

  return ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, {
    header,
    ui.separator({ color = "outline_variant", spacing = 2 }),
    buildCachedScroll(`artist:{tostring(artist.id or "")}`, rows, 4, nil),
  })
end

local function buildAlbumView(playingTrackId: string)
  local album = type(albumViewData) == "table" and albumViewData.album or {}
  local tracks = type(albumViewData) == "table" and albumViewData.tracks or {}
  local albumUri = tostring(album.uri or "")
  local metaParts = {}
  if type(album.artists) == "string" and album.artists ~= "" then
    table.insert(metaParts, album.artists)
  end
  if type(album.year) == "string" and album.year ~= "" then
    table.insert(metaParts, album.year)
  end
  table.insert(metaParts, albumTypeLabel(album.albumType))
  if #tracks > 0 then
    table.insert(metaParts, tr("tracks.count", { count = #tracks }))
  end

  local header = ui.row({ gap = 12, align = "center" }, {
    ui.button({
      key = "album-back",
      glyph = "chevron-left",
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("common.back"),
      onClick = function()
        activeView = albumReturnView
        restoreActiveViewScroll()
        render()
      end,
    }),
    coverThumb(album.coverPath, 58, "disc", 10),
    ui.column({ flexGrow = 1, gap = 3, align = "stretch" }, {
      ui.label({
        text = tostring(album.name or ""),
        fontSize = 18,
        fontWeight = "bold",
        color = "on_surface",
        maxLines = 1,
      }),
      ui.label({
        text = table.concat(metaParts, " · "),
        fontSize = 12,
        color = "on_surface_variant",
        maxLines = 1,
      }),
    }),
    if albumUri ~= ""
      then ui.button({
        key = "album-play",
        text = tr("tracks.play_all"),
        glyph = "player-play-filled",
        variant = "primary",
        controlSize = "sm",
        onClick = function()
          if #tracks > 0 then
            playTrack(tostring(tracks[1].uri or ""), albumUri, albumUri, nil, tracks[1])
          else
            playTrack(albumUri, nil)
          end
        end,
      })
      else ui.spacer({ width = 0, height = 0 }),
  })

  local rows = {}
  if contentError ~= "" then
    table.insert(rows, ui.label({ text = contentError, color = "error", fontSize = 13 }))
  elseif albumLoading and #tracks == 0 then
    table.insert(rows, ui.label({ text = tr("common.loading"), color = "on_surface_variant", fontSize = 13 }))
  elseif #tracks == 0 then
    table.insert(rows, ui.label({ text = tr("tracks.empty"), color = "on_surface_variant", fontSize = 13 }))
  else
    for i, t in ipairs(tracks) do
      table.insert(rows, buildTrackRow(t, i, albumUri ~= "" and albumUri or nil, playingTrackId))
    end
  end

  local alid = tostring(album.id or "")
  return ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, {
    header,
    ui.separator({ color = "outline_variant", spacing = 2 }),
    buildCachedScroll(`alb:{alid}`, rows, TRACK_ROW_GAP, nil),
  })
end

local function buildRadioView(playingTrackId: string)
  local seed = type(radioViewData) == "table" and radioViewData.seed or {}
  local tracks = type(radioViewData) == "table" and radioViewData.tracks or {}
  local seedName = tostring(seed.name or seed.title or "")
  local seedArtist = tostring(seed.artists or seed.artist or "")
  local subtitle = tr("radio.subtitle", { track = seedName ~= "" and seedName or "..." })
  if seedArtist ~= "" then
    subtitle ..= ` · {seedArtist}`
  end

  local header = ui.row({ gap = 12, align = "center" }, {
    ui.button({
      key = "radio-back",
      glyph = "chevron-left",
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("common.back"),
      onClick = function()
        activeView = radioReturnView
        restoreActiveViewScroll()
        render()
      end,
    }),
    coverThumb(seed.coverPath, 54, "radio", 10),
    ui.column({ flexGrow = 1, gap = 3, align = "stretch" }, {
      ui.label({
        text = tr("radio.title"),
        fontSize = 18,
        fontWeight = "bold",
        color = "on_surface",
        maxLines = 1,
      }),
      ui.label({
        text = subtitle,
        fontSize = 12,
        color = "on_surface_variant",
        maxLines = 1,
      }),
    }),
    ui.button({
      key = "radio-refresh",
      text = tr("tracks.play_all"),
      glyph = "radio",
      variant = "primary",
      controlSize = "sm",
      onClick = function()
        startTrackRadio(seed)
      end,
    }),
  })

  local rows = {}
  if contentError ~= "" then
    table.insert(rows, ui.label({ text = contentError, color = "error", fontSize = 13 }))
  elseif radioLoading and #tracks == 0 then
    table.insert(rows, ui.label({ text = tr("common.loading"), color = "on_surface_variant", fontSize = 13 }))
  elseif #tracks == 0 then
    table.insert(rows, ui.label({ text = tr("tracks.empty"), color = "on_surface_variant", fontSize = 13 }))
  else
    for i, t in ipairs(tracks) do
      table.insert(rows, buildTrackRow(t, i, nil, playingTrackId))
    end
  end

  return ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, {
    header,
    ui.separator({ color = "outline_variant", spacing = 2 }),
    buildCachedScroll(`radio:{tostring(seed.id or seed.uri or "")}`, rows, TRACK_ROW_GAP, nil),
  })
end

local function buildQueueRow(track: { [string]: any }, idx: number, playingTrackId: string)
  local uri = tostring(track.uri or "")
  local tid = tostring(track.id or "")
  local rowTrackKey = extractTrackKey(tid ~= "" and tid or uri)
  local activeKey = extractTrackKey(playingTrackId)
  local isPlaying = activeKey ~= "" and (rowTrackKey == activeKey or (uri ~= "" and uri:find(activeKey, 1, true) ~= nil))
  local liked = isTrackLiked(uri ~= "" and uri or tid)

  local subtitle = tostring(track.artists or "")
  if type(track.album) == "string" and track.album ~= "" then
    subtitle ..= ` · {track.album}`
  end

  local titleNodes = {}
  if isPlaying then
    table.insert(titleNodes, ui.glyph({ name = "volume", size = 14, color = "primary" }))
  end
  table.insert(titleNodes, ui.label({
    text = tostring(track.name or ""),
    fontSize = 13,
    fontWeight = isPlaying and "bold" or "medium",
    color = isPlaying and "primary" or "on_surface",
    maxLines = 1,
    flexGrow = 1,
  }))

  return ui.row({
    key = `qtrk-{idx}-{uri}-{if isPlaying then "a" else "i"}`,
    height = TRACK_ROW_HEIGHT,
    gap = 10,
    paddingH = 10,
    paddingV = 6,
    radius = rad(8),
    align = "center",
    fill = isPlaying and "primary/0.24" or "surface_container",
    border = isPlaying and "primary" or nil,
    borderWidth = isPlaying and 1 or 0,
    onClick = function()
      playTrack(uri, nil, tostring(track.albumUri or ""), nil, track)
    end,
  }, {
    coverThumb(track.coverPath, 38, "music", 6),
    ui.column({ flexGrow = 1, gap = 2, align = "stretch" }, {
      ui.row({ gap = 6, align = "center" }, titleNodes),
      ui.label({
        text = subtitle,
        fontSize = 11,
        color = isPlaying and "on_surface" or "on_surface_variant",
        maxLines = 1,
      }),
    }),
    ui.label({
      text = common.formatMs(track.durationMs),
      fontSize = 11,
      fontWeight = isPlaying and "semibold" or "normal",
      color = isPlaying and "primary" or "on_surface_variant",
    }),
    ui.button({
      key = `qlike-{idx}-{uri}-{if liked then "1" else "0"}`,
      glyph = liked and "heart-filled" or "heart",
      glyphSize = 15,
      variant = liked and "secondary" or "ghost",
      controlSize = "sm",
      tooltip = liked and tr("tracks.unlike") or tr("tracks.like"),
      onClick = function()
        toggleLikeTrack(uri ~= "" and uri or tid, tostring(track.name or ""))
      end,
    }),
    ui.button({
      key = `qrm-{idx}-{uri}`,
      glyph = "trash",
      glyphSize = 15,
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("queue.remove"),
      onClick = function()
        removeFromQueue(track, idx)
      end,
    }),
  })
end

local function buildQueueView(playingTrackId: string)
  local rows = {}
  if contentError ~= "" then
    table.insert(rows, ui.label({ text = contentError, color = "error", fontSize = 13 }))
  elseif queueLoading and #queueItems == 0 and queueCurrent == nil then
    table.insert(rows, ui.label({ text = tr("common.loading"), color = "on_surface_variant", fontSize = 13 }))
  else
    if queueCurrent ~= nil then
      table.insert(rows, ui.label({
        text = tr("queue.now_playing"),
        fontSize = 12,
        fontWeight = "semibold",
        color = "primary",
      }))
      table.insert(rows, buildTrackRow(queueCurrent, 0, nil, playingTrackId))
      table.insert(rows, ui.separator({ color = "outline_variant", spacing = 4 }))
    end
    table.insert(rows, ui.label({
      text = tr("queue.up_next"),
      fontSize = 12,
      fontWeight = "semibold",
      color = "on_surface_variant",
    }))
    if #queueItems == 0 then
      table.insert(rows, ui.label({ text = tr("queue.empty"), color = "on_surface_variant", fontSize = 13 }))
    else
      for i, t in ipairs(queueItems) do
        table.insert(rows, buildQueueRow(t, i, playingTrackId))
      end
    end
  end

  return ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, {
    ui.row({ align = "center", justify = "space_between" }, {
      ui.label({ text = tr("nav.queue"), fontSize = 16, fontWeight = "bold", color = "on_surface" }),
      ui.button({
        key = "queue-refresh",
        glyph = "refresh",
        text = tr("common.refresh"),
        variant = "ghost",
        controlSize = "sm",
        onClick = function()
          loadQueue(false)
        end,
      }),
    }),
    buildCachedScroll("queue", rows, TRACK_ROW_GAP, nil),
  })
end

local function buildLyricsView(cur: any)
  if not cur or cur.title == "" then
    return ui.column({ flexGrow = 1, gap = 10, align = "center", justify = "center" }, {
      ui.glyph({ name = "microphone-2", size = 40, color = "on_surface_variant" }),
      ui.label({ text = tr("lyrics.nothing_playing"), color = "on_surface_variant", fontSize = 13 }),
    })
  end

  local title = tostring(cur.title or "")
  local artist = tostring(cur.artist or "")
  local posMs = effectivePositionMs(cur)
  local trackId = tostring(cur.mprisTrackId or "")
  local curTrackId = tostring(cur.trackId or "")
  local coverPath = if coverExists(cur.coverPath)
    then cur.coverPath
    else nowCoverPath
  local sourceLabel = (type(lyricsData) == "table" and lyricsData.source ~= "") and lyricsData.source or ""

  local header = ui.row({ gap = 12, align = "center" }, {
    coverThumb(coverPath, 44, "music", 8),
    ui.column({ flexGrow = 1, gap = 2, align = "stretch" }, {
      ui.label({ text = title, fontSize = 15, fontWeight = "bold", color = "on_surface", maxLines = 1 }),
      ui.label({ text = artist, fontSize = 12, color = "on_surface_variant", maxLines = 1 }),
    }),
    if sourceLabel ~= ""
      then ui.row({ fill = "primary/0.14", radius = rad(8), paddingH = 8, paddingV = 4 }, {
        ui.label({ text = sourceLabel, fontSize = 11, fontWeight = "medium", color = "primary" }),
      })
      else ui.spacer({ width = 0, height = 0 }),
  })

  if type(lyricsData) ~= "table" or lyricsData.loading then
    return ui.column({ flexGrow = 1, gap = 12, align = "stretch" }, {
      header,
      ui.separator({ color = "outline_variant", spacing = 2 }),
      ui.column({ flexGrow = 1, align = "center", justify = "center" }, {
        ui.label({ text = tr("lyrics.loading"), color = "on_surface_variant", fontSize = 14 }),
      }),
    })
  end

  local lines = type(lyricsData.lines) == "table" and lyricsData.lines or {}
  if #lines == 0 then
    return ui.column({ flexGrow = 1, gap = 12, align = "stretch" }, {
      header,
      ui.separator({ color = "outline_variant", spacing = 2 }),
      ui.column({ flexGrow = 1, gap = 8, align = "center", justify = "center" }, {
        ui.glyph({ name = "microphone-2", size = 34, color = "on_surface_variant" }),
        ui.label({ text = tr("lyrics.empty"), color = "on_surface_variant", fontSize = 13 }),
      }),
    })
  end

  local synced = lyricsData.synced == true
  local activeIdx = 0
  if synced then
    for i, ln in ipairs(lines) do
      if type(ln.timeMs) == "number" and ln.timeMs >= 0 and posMs >= ln.timeMs then
        activeIdx = i
      end
    end
  end

  local lineNodes = {}
  local revealKey = nil
  for i, ln in ipairs(lines) do
    local text = tostring(ln.text or "")
    if text == "" then
      text = "♪"
    end
    local key = `lyr-{i}`
    if synced and i == activeIdx then
      revealKey = key
      local startMs = tonumber(ln.timeMs) or 0
      local nextMs = (i < #lines and tonumber(lines[i + 1].timeMs)) or (startMs + 4000)
      local span = math.max(400, nextMs - startMs)
      local progress = math.clamp((posMs - startMs) / span, 0, 1)
      table.insert(lineNodes, ui.row({
        key = key,
        paddingH = 12,
        paddingV = 6,
        radius = rad(8),
        fill = "primary/0.12",
        onClick = function()
          seekToPosition(startMs, trackId, curTrackId)
        end,
      }, {
        ui.fillLabel({
          text = text,
          fontSize = 19,
          fontWeight = "bold",
          color = "on_surface_variant",
          fillColor = "primary",
          fillProgress = progress,
          flexGrow = 1,
        }),
      }))
    else
      local isPast = synced and activeIdx > 0 and i < activeIdx
      local tMs = tonumber(ln.timeMs) or -1
      table.insert(lineNodes, ui.row({
        key = key,
        paddingH = 12,
        paddingV = 4,
        radius = rad(6),
        onClick = if synced and tMs >= 0
          then function()
            seekToPosition(tMs, trackId, curTrackId)
          end
          else nil,
      }, {
        ui.label({
          text = text,
          fontSize = 15,
          fontWeight = "normal",
          color = isPast and "on_surface_variant/0.55" or "on_surface/0.85",
          flexGrow = 1,
        }),
      }))
    end
  end

  return ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, {
    header,
    if synced
      then ui.label({ text = tr("lyrics.synced_hint"), fontSize = 11, color = "on_surface_variant" })
      else ui.spacer({ width = 0, height = 0 }),
    ui.separator({ color = "outline_variant", spacing = 2 }),
    ui.scroll({
      flexGrow = 1,
      gap = 4,
      paddingV = 8,
      align = "stretch",
      revealKey = revealKey,
    }, lineNodes),
  })
end

local function buildSetupView()
  local spConnected = type(daemonStatus) == "table"
    and type(daemonStatus.spicetify) == "table"
    and daemonStatus.spicetify.connected == true
  local webAuth = type(daemonStatus) == "table"
    and type(daemonStatus.webapi) == "table"
    and daemonStatus.webapi.authenticated == true
  local hasCid = common.clientId() ~= ""
    or (type(daemonStatus) == "table" and type(daemonStatus.webapi) == "table" and daemonStatus.webapi.hasClientId == true)
  local port = common.daemonPort()
  local redirectUri = `http://127.0.0.1:{port}/auth/callback`
  local pdir = noctalia.pluginDir() or ""
  local installCmd = `bash "{pdir}/spicetify/install-bridge.sh"`

  local spicetifyCard = ui.column({
    fill = "surface",
    radius = rad(10),
    padding = 14,
    gap = 8,
    border = spConnected and "primary" or "outline_variant",
    borderWidth = 1,
    align = "stretch",
  }, {
    ui.row({ align = "center", justify = "space_between", gap = 8 }, {
      ui.label({ text = tr("setup.spicetify_title"), fontSize = 14, fontWeight = "bold", color = "on_surface", flexGrow = 1 }),
      ui.row({
        fill = spConnected and "primary/0.18" or "surface_container",
        radius = rad(8),
        paddingH = 8,
        paddingV = 3,
      }, {
        ui.label({
          text = spConnected and tr("status.spicetify") or tr("status.offline"),
          fontSize = 11,
          fontWeight = "semibold",
          color = spConnected and "primary" or "on_surface_variant",
        }),
      }),
    }),
    ui.label({ text = tr("setup.spicetify_desc"), fontSize = 12, color = "on_surface_variant" }),
    ui.label({
      text = spConnected and tr("setup.spicetify_connected") or tr("setup.spicetify_waiting", { port = port }),
      fontSize = 12,
      color = spConnected and "primary" or "on_surface_variant",
    }),
    ui.row({ gap = 8 }, {
      ui.button({
        key = "btn-copy-spicetify",
        text = tr("setup.copy_install"),
        glyph = "external-link",
        variant = spConnected and "outline" or "primary",
        controlSize = "sm",
        onClick = function()
          noctalia.copyToClipboard(installCmd, "text/plain")
          noctalia.notify(tr("title"), tr("setup.copied"))
        end,
      }),
      ui.button({
        key = "btn-sp-refresh",
        text = tr("common.refresh"),
        glyph = "refresh",
        variant = "ghost",
        controlSize = "sm",
        onClick = function()
          syncStatusAndData(false)
        end,
      }),
    }),
  })

  local webApiButtons = {
    ui.button({
      key = "btn-open-settings",
      text = tr("setup.open_settings"),
      glyph = "settings",
      variant = "outline",
      controlSize = "sm",
      onClick = function()
        noctalia.openSettings()
      end,
    }),
    ui.button({
      key = "btn-copy-redirect",
      text = tr("setup.copy_redirect"),
      variant = "ghost",
      controlSize = "sm",
      onClick = function()
        noctalia.copyToClipboard(redirectUri, "text/plain")
        noctalia.notify(tr("title"), redirectUri)
      end,
    }),
  }

  if webAuth then
    table.insert(webApiButtons, ui.button({
      key = "btn-web-logout",
      text = tr("setup.sign_out"),
      glyph = "logout",
      variant = "destructive",
      controlSize = "sm",
      onClick = function()
        common.httpPostJson("/api/auth/logout", {}, function()
          syncStatusAndData(false)
        end)
      end,
    }))
  else
    table.insert(webApiButtons, ui.button({
      key = "btn-web-login",
      text = tr("setup.sign_in"),
      glyph = "login-2",
      variant = "primary",
      controlSize = "sm",
      enabled = hasCid and daemonUp,
      onClick = function()
        common.httpPostJson("/api/auth/start", { clientId = common.clientId() }, function(data, err)
          if err ~= nil then
            noctalia.notifyError(tr("title"), err)
          else
            noctalia.notify(tr("title"), tr("setup.auth_opened"))
            if type(data) == "table" and not data.opened and type(data.authUrl) == "string" then
              noctalia.copyToClipboard(data.authUrl, "text/plain")
            end
          end
        end)
      end,
    }))
  end

  local solInfo = type(daemonStatus) == "table" and type(daemonStatus.soloist) == "table"
    and daemonStatus.soloist
    or {}
  local solInstalled = solInfo.installed == true
  local solRunning = solInfo.running == true
  local solHasKey = solInfo.hasApiKey == true or common.soloistApiKey() ~= ""
  local solName = tostring(solInfo.deviceName or common.soloistName())
  local solVer = tostring(solInfo.version or "")
  local solPaired = solInfo.paired == true
  local engine = common.playbackEngine()
  local engineLabel = tr(`settings.playback_engine.options.{engine}`)

  local solStatusText = if not solInstalled
    then tr("setup.soloist_not_installed")
    elseif not solHasKey then tr("setup.soloist_need_key")
    elseif solRunning then tr("setup.soloist_running", { name = solName, version = solVer ~= "" and solVer or "Soloist" })
    else tr("setup.soloist_stopped")

  local solButtons = {}
  if solInstalled and solHasKey then
    if solRunning then
      table.insert(solButtons, ui.button({
        key = "btn-sol-stop",
        text = tr("setup.soloist_stop"),
        variant = "outline",
        controlSize = "sm",
        onClick = function()
          common.httpPostJson("/api/soloist/stop", {}, function()
            syncStatusAndData(false)
          end)
        end,
      }))
    else
      table.insert(solButtons, ui.button({
        key = "btn-sol-start",
        text = tr("setup.soloist_start"),
        glyph = "player-play-filled",
        variant = "primary",
        controlSize = "sm",
        onClick = function()
          common.httpPostJson("/api/soloist/start", {}, function(_d, err)
            if err ~= nil then
              noctalia.notifyError(tr("title"), err)
            else
              syncStatusAndData(false)
            end
          end)
        end,
      }))
    end
  end
  if not solInstalled then
    table.insert(solButtons, ui.button({
      key = "btn-sol-docs",
      text = tr("setup.soloist_install_docs"),
      glyph = "external-link",
      variant = "primary",
      controlSize = "sm",
      onClick = function()
        common.httpPostJson("/api/open-url", { url = "https://developer.spotify.com/documentation/soloist" })
      end,
    }))
  end
  table.insert(solButtons, ui.button({
    key = "btn-sol-get-key",
    text = tr("setup.soloist_get_key"),
    glyph = "external-link",
    variant = solHasKey and "ghost" or "primary",
    controlSize = "sm",
    onClick = function()
      common.httpPostJson("/api/open-url", { url = "https://developer.spotify.com/documentation/soloist/howtos/authentication" })
    end,
  }))
  table.insert(solButtons, ui.button({
    key = "btn-sol-settings",
    text = tr("setup.open_settings"),
    glyph = "settings",
    variant = "ghost",
    controlSize = "sm",
    onClick = function()
      noctalia.openSettings()
    end,
  }))
  table.insert(solButtons, ui.button({
    key = "btn-restart-plugin",
    text = tr("setup.restart_plugin"),
    glyph = "reload",
    variant = "outline",
    controlSize = "sm",
    onClick = function()
      common.restartPluginAndDaemon()
    end,
  }))

  local primaryConnected = solRunning and webAuth
  local primaryCardChildren = {
    ui.row({ align = "center", justify = "space_between", gap = 8 }, {
      ui.label({ text = tr("setup.primary_title"), fontSize = 14, fontWeight = "bold", color = "on_surface", flexGrow = 1 }),
      ui.row({
        fill = primaryConnected and "primary/0.18" or "surface_container",
        radius = rad(8),
        paddingH = 8,
        paddingV = 3,
      }, {
        ui.label({
          text = primaryConnected and `{solName} · Lossless` or (webAuth and tr("status.webapi") or tr("status.offline")),
          fontSize = 11,
          fontWeight = "semibold",
          color = primaryConnected and "primary" or "on_surface_variant",
        }),
      }),
    }),
    ui.label({ text = tr("setup.primary_desc"), fontSize = 12, color = "on_surface_variant" }),
    ui.separator({ color = "outline_variant", spacing = 2 }),
    ui.row({ gap = 8, align = "center" }, {
      ui.label({ text = tr("setup.soloist_row"), fontSize = 12, fontWeight = "semibold", color = "on_surface" }),
      ui.label({
        text = solStatusText,
        fontSize = 12,
        color = solRunning and "primary" or "on_surface_variant",
        flexGrow = 1,
      }),
    }),
    if solRunning and not solPaired
      then ui.label({
        text = tr("setup.soloist_pair_hint", { name = solName }),
        fontSize = 12,
        color = "on_surface_variant",
      })
      else ui.spacer({ width = 0, height = 0 }),
    ui.row({ gap = 8 }, solButtons),
    ui.separator({ color = "outline_variant", spacing = 2 }),
    ui.row({ gap = 8, align = "center" }, {
      ui.label({ text = tr("setup.webapi_row"), fontSize = 12, fontWeight = "semibold", color = "on_surface" }),
      ui.label({
        text = if webAuth
          then tr("setup.webapi_connected")
          elseif not hasCid then tr("setup.webapi_need_id")
          else `Redirect URI: {redirectUri}`,
        fontSize = 12,
        color = webAuth and "primary" or "on_surface_variant",
        flexGrow = 1,
      }),
    }),
    ui.row({ gap = 8 }, webApiButtons),
  }

  local primaryCard = ui.column({
    fill = "surface",
    radius = rad(10),
    padding = 14,
    gap = 8,
    border = primaryConnected and "primary" or "outline_variant",
    borderWidth = 1,
    align = "stretch",
  }, primaryCardChildren)

  return ui.scroll({ flexGrow = 1, gap = 12, align = "stretch" }, {
    ui.column({ gap = 4 }, {
      ui.label({ text = tr("setup.title"), fontSize = 18, fontWeight = "bold", color = "on_surface" }),
      ui.label({ text = tr("setup.subtitle"), fontSize = 12, color = "on_surface_variant" }),
      ui.label({ text = tr("setup.engine_label", { engine = engineLabel }), fontSize = 12, fontWeight = "medium", color = "primary" }),
    }),
    primaryCard,
    spicetifyCard,
    ui.row({ gap = 8 }, {
      ui.button({
        key = "btn-launch-spotify",
        text = tr("player.open_spotify"),
        glyph = "brand-spotify",
        variant = "outline",
        controlSize = "sm",
        onClick = function()
          common.httpPostJson("/api/player", { action = "launch_spotify" })
        end,
      }),
    }),
  })
end

local function buildNowPlayingBar(cur: any)
  local hasTrack = type(cur) == "table" and tostring(cur.title or "") ~= ""
  local playing = hasTrack and cur.status == "Playing"
  local title = hasTrack and tostring(cur.title or "") or tr("player.idle")
  local artist = hasTrack and tostring(cur.artist or "") or tr("title")
  local lengthMs = hasTrack and math.max(1000, math.floor(tonumber(cur.lengthMs) or 0)) or 1000
  local livePosMs = hasTrack and effectivePositionMs(cur) or 0
  local displayPosMs = seekDraftMs ~= nil and seekDraftMs or livePosMs
  local sliderMaxMs = math.max(1000, math.floor(lengthMs / 1000) * 1000)
  local sliderValMs = math.clamp(math.floor(displayPosMs / 1000) * 1000, 0, sliderMaxMs)
  if sliderValMs ~= seekSentVal1 then
    seekSentVal2 = seekSentVal1
    seekSentVal1 = sliderValMs
    seekSentAtMs = noctalia.nowMs()
  end
  local displayVol = volumeDraftPct ~= nil and volumeDraftPct or volumePct
  local volSliderVal = math.clamp(math.floor(displayVol / 2 + 0.5) * 2, 0, 100)
  if volSliderVal ~= volSentVal1 then
    volSentVal2 = volSentVal1
    volSentVal1 = volSliderVal
    volSentAtMs = noctalia.nowMs()
  end
  local trackId = hasTrack and tostring(cur.mprisTrackId or "") or ""
  local curTrackId = hasTrack and tostring(cur.trackId or "") or ""
  local coverPath = ""
  if hasTrack then
    if coverExists(cur.coverPath) then
      coverPath = cur.coverPath
    elseif coverExists(nowCoverPath) then
      coverPath = nowCoverPath
    end
  end

  local repeatGlyph = if loopMode == "Track" then "repeat-once" else "repeat"
  local repeatActive = loopMode ~= "None"

  local volGlyph = if displayVol == 0
    then "volume-off"
    elseif displayVol < 50 then "volume-2"
    else "volume"

  local curLiked = hasTrack and curTrackId ~= "" and isTrackLiked(curTrackId)

  return ui.row({
    fill = "surface_container",
    radius = rad(12),
    paddingH = 14,
    paddingV = 10,
    gap = 12,
    align = "center",
  }, {
    -- Left: track info & album art (clicks open Lyrics) + Like toggle button
    ui.row({
      width = 250,
      gap = 6,
      align = "center",
    }, {
      ui.row({
        flexGrow = 1,
        gap = 10,
        align = "center",
        onClick = function()
          activeView = "lyrics"
          updateTickMode()
          render()
        end,
      }, {
        coverThumb(coverPath, 46, "brand-spotify", 8),
        ui.column({ flexGrow = 1, gap = 2, align = "stretch" }, {
          ui.label({
            text = title,
            fontSize = 13,
            fontWeight = "semibold",
            color = "on_surface",
            maxLines = 1,
          }),
          ui.label({
            text = artist,
            fontSize = 11,
            color = "on_surface_variant",
            maxLines = 1,
          }),
        }),
      }),
      if hasTrack and curTrackId ~= ""
        then ui.button({
          key = `now-like-{curTrackId}-{if curLiked then "1" else "0"}`,
          glyph = curLiked and "heart-filled" or "heart",
          glyphSize = 16,
          variant = curLiked and "secondary" or "ghost",
          controlSize = "sm",
          tooltip = curLiked and tr("tracks.unlike") or tr("tracks.like"),
          onClick = function()
            toggleLikeTrack(curTrackId, title)
          end,
        })
        else ui.spacer({ width = 0, height = 0 }),
    }),

    -- Center: transport controls + live seek slider
    ui.column({ flexGrow = 1, gap = 4, align = "stretch" }, {
      ui.row({ gap = 6, align = "center", justify = "center" }, {
        ui.button({
          key = `ctl-shuf-{shuffleMode}`,
          glyph = if shuffleMode == "smart" then "sparkles" else "arrows-shuffle",
          glyphSize = 15,
          variant = if shuffleMode == "smart" then "primary" elseif shuffleMode == "on" then "secondary" else "ghost",
          controlSize = "sm",
          tooltip = if shuffleMode == "smart"
            then tr("player.shuffle_smart")
            elseif shuffleMode == "on" then tr("player.shuffle_on")
            else tr("player.shuffle_off"),
          onClick = function()
            if shuffleMode == "off" then
              shuffleMode = "on"
            elseif shuffleMode == "on" then
              shuffleMode = "smart"
            else
              shuffleMode = "off"
            end
            if type(remotePlayer) == "table" and remotePlayer.active == true then
              remotePlayer.shuffle = shuffleMode ~= "off"
              remotePlayer.shuffleMode = shuffleMode
            end
            sendPlayerAction({ action = "shuffle", mode = shuffleMode, enabled = shuffleMode ~= "off" })
            render()
          end,
        }),
        ui.button({
          key = "ctl-prev",
          glyph = "player-skip-back-filled",
          glyphSize = 16,
          variant = "ghost",
          controlSize = "sm",
          onClick = function()
            skipPrevious()
          end,
        }),
        ui.button({
          key = `ctl-play-{if playing then "pause" else "play"}`,
          glyph = playing and "player-pause-filled" or "player-play-filled",
          glyphSize = 17,
          variant = "primary",
          controlSize = "sm",
          onClick = function()
            togglePlayPause()
          end,
        }),
        ui.button({
          key = "ctl-next",
          glyph = "player-skip-forward-filled",
          glyphSize = 16,
          variant = "ghost",
          controlSize = "sm",
          onClick = function()
            skipNext()
          end,
        }),
        ui.button({
          key = `ctl-rep-{loopMode}`,
          glyph = repeatGlyph,
          glyphSize = 15,
          variant = if loopMode == "Track" then "primary" elseif repeatActive then "secondary" else "ghost",
          controlSize = "sm",
          tooltip = if loopMode == "Track"
            then tr("player.repeat_track")
            elseif loopMode == "Playlist" then tr("player.repeat_playlist")
            else tr("player.repeat_off"),
          onClick = function()
            if loopMode == "None" then
              loopMode = "Playlist"
            elseif loopMode == "Playlist" then
              loopMode = "Track"
            else
              loopMode = "None"
            end
            if type(remotePlayer) == "table" and remotePlayer.active == true then
              remotePlayer.loop = loopMode
            end
            sendPlayerAction({ action = "loop", mode = loopMode })
            render()
          end,
        }),
      }),

      ui.row({ gap = 8, align = "center" }, {
        ui.label({
          text = common.formatMs(displayPosMs),
          fontSize = 11,
          color = "on_surface_variant",
          width = 36,
          textAlign = "end",
        }),
        ui.slider({
          key = "seek-slider",
          min = 0,
          max = sliderMaxMs,
          step = 1000,
          value = sliderValMs,
          flexGrow = 1,
          controlSize = "sm",
          enabled = hasTrack,
          onChange = function(val: string)
            local n = math.floor(tonumber(val) or 0)
            local now = noctalia.nowMs()
            -- ui.slider also fires onChange when render() updates `value`
            -- programmatically; ignore those echoes so seekDraftMs never locks.
            if seekDraftMs == nil and (n == seekSentVal1 or (n == seekSentVal2 and (now - seekSentAtMs) < 400)) then
              return
            end
            seekDraftMs = n
            render()
          end,
          onDragEnd = function()
            if seekDraftMs ~= nil then
              seekToPosition(seekDraftMs, trackId, curTrackId)
            end
          end,
        }),
        ui.label({
          text = common.formatMs(hasTrack and lengthMs or 0),
          fontSize = 11,
          color = "on_surface_variant",
          width = 36,
        }),
      }),
    }),

    -- Right: 2-row stack so quick toggles and the full-width volume slider
    -- align cleanly with the center transport/seek rows and never overflow.
    ui.column({ width = 212, gap = 4, align = "stretch" }, {
      ui.row({ gap = 4, align = "center", justify = "end" }, {
        ui.button({
          key = `quick-rad-{if activeView == "radio" then "1" else "0"}`,
          glyph = "radio",
          glyphSize = 15,
          variant = activeView == "radio" and "secondary" or "ghost",
          controlSize = "sm",
          enabled = hasTrack and curTrackId ~= "",
          tooltip = tr("tracks.radio"),
          onClick = function()
            if hasTrack and curTrackId ~= "" then
              startTrackRadio({
                id = curTrackId,
                uri = `spotify:track:{curTrackId}`,
                name = title,
                artists = artist,
                coverPath = coverPath,
              })
            end
          end,
        }),
        ui.button({
          key = `quick-lyr-{if activeView == "lyrics" then "1" else "0"}`,
          glyph = "microphone-2",
          glyphSize = 15,
          variant = activeView == "lyrics" and "secondary" or "ghost",
          controlSize = "sm",
          tooltip = tr("nav.lyrics"),
          onClick = function()
            if activeView == "lyrics" then
              openLikedView(false)
            else
              activeView = "lyrics"
              updateTickMode()
              render()
            end
          end,
        }),
        ui.button({
          key = `quick-q-{if activeView == "queue" then "1" else "0"}`,
          glyph = "list-details",
          glyphSize = 15,
          variant = activeView == "queue" and "secondary" or "ghost",
          controlSize = "sm",
          tooltip = tr("nav.queue"),
          onClick = function()
            if activeView == "queue" then
              openLikedView(false)
            else
              openQueueView(false)
            end
          end,
        }),
        ui.button({
          key = `quick-vol-{volGlyph}`,
          glyph = volGlyph,
          glyphSize = 15,
          variant = "ghost",
          controlSize = "sm",
          onClick = function()
            if volumePct > 0 then
              lastNonZeroVolumePct = volumePct
              volumePct = 0
            else
              volumePct = lastNonZeroVolumePct > 0 and lastNonZeroVolumePct or 80
            end
            volumeDraftPct = nil
            sendPlayerAction({ action = "volume", volume = volumePct / 100.0 })
            render()
          end,
        }),
        ui.label({
          text = `{displayVol}%`,
          fontSize = 11,
          color = "on_surface_variant",
          width = 32,
          textAlign = "end",
        }),
      }),
      ui.slider({
        key = "vol-slider",
        min = 0,
        max = 100,
        step = 2,
        value = volSliderVal,
        flexGrow = 1,
        controlSize = "sm",
        onChange = function(val: string)
          local n = math.floor(tonumber(val) or 0)
          local now = noctalia.nowMs()
          if volumeDraftPct == nil and (n == volSentVal1 or (n == volSentVal2 and (now - volSentAtMs) < 400)) then
            return
          end
          volumeDraftPct = n
          render()
        end,
        onDragEnd = function()
          if volumeDraftPct ~= nil then
            volumePct = volumeDraftPct
            if volumePct > 0 then
              lastNonZeroVolumePct = volumePct
            end
            volumeDraftPct = nil
            sendPlayerAction({ action = "volume", volume = volumePct / 100.0 })
            render()
          end
        end,
      }),
    }),
  })
end

render = function()
  local cur = common.currentPlayer(remotePlayer)
  local playingTrackId = extractTrackKey(cur ~= nil and cur.trackId or "")
  if noctalia.nowMs() < optimisticUntilMs and optimisticTrackId ~= "" then
    playingTrackId = optimisticTrackId
  end

  local headerRow = {
    ui.row({ gap = 8, align = "center" }, {
      ui.glyph({ name = "brand-spotify", size = 22, color = "primary" }),
      ui.label({ text = tr("title"), fontSize = 16, fontWeight = "bold", color = "on_surface" }),
    }),
    ui.input({
      key = searchInputKey,
      placeholder = tr("search.placeholder"),
      controlSize = "sm",
      flexGrow = 1,
      onChange = function(val: string)
        searchQuery = val
      end,
      onSubmit = function(val: string)
        runSearch(val)
      end,
    }),
    ui.button({
      key = "hdr-search-go",
      glyph = "search",
      variant = "secondary",
      controlSize = "sm",
      tooltip = tr("nav.search"),
      onClick = function()
        runSearch(searchQuery)
      end,
    }),
    ui.button({
      key = "hdr-restart",
      glyph = "reload",
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("setup.restart_plugin"),
      onClick = function()
        common.restartPluginAndDaemon()
      end,
    }),
    ui.button({
      key = "hdr-settings",
      glyph = "settings",
      variant = "ghost",
      controlSize = "sm",
      tooltip = tr("setup.open_settings"),
      onClick = function()
        noctalia.openSettings()
      end,
    }),
  }

  if showCloseButton then
    table.insert(headerRow, ui.button({
      key = "hdr-close",
      glyph = "x",
      variant = "ghost",
      controlSize = "sm",
      onClick = "onCloseClicked",
    }))
  end

  local mainBody
  if activeView == "search" then
    mainBody = buildSearchView(playingTrackId)
  elseif activeView == "artist" then
    mainBody = buildArtistView(playingTrackId)
  elseif activeView == "album" then
    mainBody = buildAlbumView(playingTrackId)
  elseif activeView == "radio" then
    mainBody = buildRadioView(playingTrackId)
  elseif activeView == "queue" then
    mainBody = buildQueueView(playingTrackId)
  elseif activeView == "lyrics" then
    mainBody = buildLyricsView(cur)
  elseif activeView == "setup" then
    mainBody = buildSetupView()
  else
    mainBody = buildTrackListView(playingTrackId)
  end

  panel.render(ui.column({ flexGrow = 1, gap = 10, align = "stretch" }, {
    ui.row({ gap = 8, align = "center" }, headerRow),
    ui.row({ flexGrow = 1, gap = 10, align = "stretch" }, {
      buildSidebar(),
      ui.column({
        flexGrow = 1,
        fill = "surface_container",
        radius = rad(12),
        padding = 14,
        align = "stretch",
      }, { mainBody }),
    }),
    buildNowPlayingBar(cur),
  }))
end

-- ── Callbacks & State Watches ────────────────────────────────────────────────

noctalia.state.watch("daemon_status", function(value)
  if type(value) == "table" then
    daemonStatus = value
    daemonUp = value.ok == true
    render()
  end
end)

noctalia.state.watch("remote_player", function(value)
  if type(value) == "table" then
    -- Never let our own optimistic state write clear optimisticUntilMs or overwrite state
    if value.source == "optimistic" then
      return
    end
    local now = noctalia.nowMs()
    local incomingKey = extractTrackKey(value.trackId or value.uri)
    if now < optimisticUntilMs and optimisticTrackId ~= "" then
      if incomingKey ~= "" and incomingKey ~= optimisticTrackId then
        -- Ignore stale snapshots of the previous track while Spotify is switching
        return
      end
      if incomingKey == optimisticTrackId then
        optimisticUntilMs = 0
      end
    end
    local prevUri = type(remotePlayer) == "table" and tostring(remotePlayer.uri or "") or ""
    local nextUri = tostring(value.uri or "")
    if prevUri ~= "" and nextUri ~= "" and prevUri ~= nextUri then
      seekDraftMs = nil
      seekLockUntilMs = 0
    end
    -- Re-anchor timestamp to this VM's own clock so position projection never drifts
    value.fetchedAtMs = now
    if now < seekLockUntilMs and type(remotePlayer) == "table" and value.uri == remotePlayer.uri then
      -- Ignore stale pre-seek position frames during the brief seek confirmation window
      local incoming = tonumber(value.positionMs) or 0
      if math.abs(incoming - seekTargetMs) > 2500 then
        value.positionMs = seekTargetMs
      else
        seekLockUntilMs = 0
      end
    end
    remotePlayer = value
    applyRemoteControls(value)
    render()
  end
end)

noctalia.state.watch("now_cover", function(value)
  if type(value) == "table" then
    nowCoverUrl = tostring(value.url or "")
    nowCoverPath = tostring(value.path or "")
    render()
  end
end)

noctalia.state.watch("lyrics", function(value)
  if type(value) == "table" then
    lyricsData = value
    if activeView == "lyrics" then
      render()
    end
  end
end)

function onTrackMenuAction(actionId: string, context: string)
  local entry = contextTracks[context]
  if type(entry) ~= "table" or type(entry.track) ~= "table" then
    return
  end
  local uri = tostring(entry.track.uri or "")
  if actionId == "play" then
    playTrack(uri, entry.contextUri, tostring(entry.track.albumUri or ""), entry.listUris, entry.track)
  elseif actionId == "like" then
    toggleLikeTrack(uri ~= "" and uri or tostring(entry.track.id or ""), tostring(entry.track.name or ""))
  elseif actionId == "radio" then
    startTrackRadio(entry.track)
  elseif actionId == "queue" then
    enqueueTrack(entry.track)
  elseif actionId == "copy_uri" and uri ~= "" then
    noctalia.copyToClipboard(uri, "text/plain")
    noctalia.notify(tr("title"), tr("setup.copied"))
  end
end

function onCloseClicked()
  panel.close()
end

function onOpen(context: string?)
  cornerRadiusScale = noctalia.getSetting("shell.corner_radius_scale") or 1.0
  showCloseButton = noctalia.getSetting("shell.show_close_buttons") ~= false
  -- Keep scroll position and loaded library pages intact across panel open/close
  -- (only cap extreme memory growth above 500 loaded tracks).
  if #trackList > 500 then
    local trimmed = {}
    for i = 1, 500 do
      trimmed[i] = trackList[i]
    end
    trackList = trimmed
    trackListOffset = #trackList
    trackListHasMore = trackListTotal > #trackList
    trackListRev += 1
  end

  local cachedCover = noctalia.state.get("now_cover")
  if type(cachedCover) == "table" then
    nowCoverUrl = tostring(cachedCover.url or "")
    nowCoverPath = tostring(cachedCover.path or "")
  end
  local cachedLyrics = noctalia.state.get("lyrics")
  if type(cachedLyrics) == "table" then
    lyricsData = cachedLyrics
  end
  local cachedStatus = noctalia.state.get("daemon_status")
  if type(cachedStatus) == "table" then
    daemonStatus = cachedStatus
    daemonUp = cachedStatus.ok == true
  end
  local cachedRemote = noctalia.state.get("remote_player")
  volumeDraftPct = nil
  if type(cachedRemote) == "table" then
    remotePlayer = cachedRemote
    applyRemoteControls(cachedRemote)
  end

  local savedScroll = noctalia.state.get("ui_scroll_pos")
  if type(savedScroll) == "table" then
    for k, v in pairs(savedScroll) do
      if scrollPosByList[k] == nil and type(v) == "table" then
        scrollPosByList[k] = v
      end
    end
  end

  local ctx = noctalia.string.trim(context or "")
  if ctx == "lyrics" or ctx == "queue" or ctx == "search" or ctx == "liked" or ctx == "setup" then
    activeView = ctx
  end

  panel.setWantsSecondTicks(true)
  startupRetryAtMs = 0
  startupRetryCount = 0
  syncStatusAndData(ctx == "")
  if activeView == "liked" and likedDirty and activeBackend() ~= "none" then
    loadLiked(false, #trackList > 0)
  elseif activeView == "queue" and activeBackend() ~= "none" then
    loadQueue(queueCurrent ~= nil or #queueItems > 0)
  end
  -- Panel close destroys Noctalia's layer-shell ScrollView surface; wait until
  -- the new surface finishes its first layout pass before firing revealKey.
  scheduleDeferredOpenReveal()
  updateTickMode()
  refreshRemotePlayer(false)
  local openCur = common.currentPlayer(remotePlayer)
  if openCur ~= nil and tostring(openCur.trackId or "") ~= "" then
    checkLikedUris({ tostring(openCur.trackId) })
  end
  render()
end

function onKey(chord: string, pressed: boolean)
  if not pressed then
    return
  end
  local norm = common.normalizeKeyChord(chord)
  if norm == "" then
    return
  end
  if norm == common.keyPlayPause() then
    togglePlayPause()
  elseif norm == common.keyPrevTrack() then
    skipPrevious()
  elseif norm == common.keyNextTrack() then
    skipNext()
  elseif norm == common.keyRestartPlugin() then
    common.restartPluginAndDaemon()
  end
end

function onClose()
  panel.setWantsSecondTicks(false)
  panel.setNeedsFrameTick(false)
  frameTickEnabled = false
  seekDraftMs = nil
  seekLockUntilMs = 0
  seekSentVal1 = -1
  seekSentVal2 = -1
  volumeDraftPct = nil
  volSentVal1 = -1
  volSentVal2 = -1
  hoveredTrackKey = nil
  hoveredPlaylistId = nil
  startupRetryAtMs = 0
  startupRetryCount = 0
  coverRetryCount = 0
  openRevealPending = false
  openRevealTimerMs = 0
  pendingRevealListKey = ""
  optimisticTrackId = ""
  optimisticUntilMs = 0
  noctalia.state.set("ui_scroll_pos", scrollPosByList)
end

function update()
  updateTickMode()
  if revealIgnoreListKey ~= "" and revealIgnoreUntilMs > 0 and noctalia.nowMs() >= revealIgnoreUntilMs then
    revealIgnoreListKey = ""
    revealIgnoreUntilMs = 0
  end
  if startupRetryAtMs > 0 and noctalia.nowMs() >= startupRetryAtMs then
    startupRetryAtMs = 0
    if not daemonUp then
      syncStatusAndData(false)
    elseif activeBackend() ~= "none" then
      if #playlists == 0 and not playlistsLoading then
        loadPlaylists()
      end
      if activeView == "liked" and #trackList == 0 and not tracksLoading then
        loadLiked(false)
      end
    end
  end
  local cur = common.currentPlayer(remotePlayer)
  local tid = (cur ~= nil and tostring(cur.trackId or "")) or ""
  if tid ~= lastObservedTrackId then
    lastObservedTrackId = tid
    if tid ~= "" then
      checkLikedUris({ tid })
    end
    if activeView == "queue" and activeBackend() ~= "none" then
      loadQueue(true)
    end
    render()
    return
  end
  if cur ~= nil and cur.status == "Playing" and seekDraftMs == nil then
    render()
  end
end

function onFrameTick(deltaMs: number)
  if openRevealPending then
    openRevealTimerMs -= deltaMs
    if openRevealTimerMs <= 0 then
      openRevealPending = false
      restoreActiveViewScroll()
      updateTickMode()
      render()
    end
  end

  if coverRetryPending then
    coverRetryTimerMs -= deltaMs
    if coverRetryTimerMs <= 0 then
      coverRetryPending = false
      refreshUncachedCoversInPlace()
      updateTickMode()
    end
  end

  if activeView ~= "lyrics" then
    return
  end

  local cur = common.currentPlayer(remotePlayer)
  local playing = cur ~= nil and cur.status == "Playing"
  if not playing then
    updateTickMode()
    return
  end

  frameAccumMs += deltaMs
  if frameAccumMs >= 140 then
    frameAccumMs = 0
    render()
  end
end
