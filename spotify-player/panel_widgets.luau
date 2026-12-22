--!nonstrict
-- Pure stateless UI & virtualized scroll helpers for the Spotify Player panel.

local W = {}

function W.coverThumb(path: string?, hasFile: boolean, size: number, fallbackGlyph: string, radius: number)
  if hasFile and type(path) == "string" and path ~= "" then
    return ui.image({
      path = path,
      width = size,
      height = size,
      radius = radius,
      fit = "cover",
    })
  end
  return ui.row({
    width = size,
    height = size,
    radius = radius,
    fill = "surface",
    align = "center",
    justify = "center",
  }, {
    ui.glyph({ name = fallbackGlyph, size = math.floor(size * 0.48), color = "on_surface_variant" }),
  })
end

function W.albumTypeLabel(atype: string?): string
  if atype == "single" then
    return noctalia.tr("album.type_single")
  elseif atype == "compilation" then
    return noctalia.tr("album.type_compilation")
  end
  return noctalia.tr("album.type_album")
end

function W.extractNodeKey(node: any): string?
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

function W.findNearestRowKey(rows: { any }, targetIdx: number): string?
  local n = #rows
  if n == 0 then
    return nil
  end
  local idx = math.clamp(targetIdx, 1, n)
  local direct = W.extractNodeKey(rows[idx])
  if direct ~= nil then
    return direct
  end
  for delta = 1, 4 do
    if idx - delta >= 1 then
      local k = W.extractNodeKey(rows[idx - delta])
      if k ~= nil then
        return k
      end
    end
    if idx + delta <= n then
      local k = W.extractNodeKey(rows[idx + delta])
      if k ~= nil then
        return k
      end
    end
  end
  return nil
end

-- Noctalia caps any single UI container at 256 direct children.
-- When a list grows beyond 250 items, group into 10-row columns so tracks #257+
-- and the "Load more" button are never dropped.
function W.packScrollChildren(rows: { any }, listKey: string, rowGap: number): ({ any }, boolean)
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
      gap = rowGap,
      align = "stretch",
    }, group))
  end
  return chunks, true
end

return W
