local ping = '\nevent: ping\ndata: {"type":"ping"}\n\n'

function heartbeat_transformer()
  local line_kind = "empty"
  local block_comment = false
  local block_field = false
  local previous_cr = false

  return function(bytes)
    local output = {}
    local copied_from = 1
    for offset = 1, #bytes do
      local character = string.byte(bytes, offset)
      if character == 10 and previous_cr then
        previous_cr = false
      elseif character == 10 or character == 13 then
        if line_kind == "empty" then
          if block_comment and not block_field then
            output[#output + 1] = string.sub(bytes, copied_from, offset)
            output[#output + 1] = ping
            copied_from = offset + 1
          end
          block_comment = false
          block_field = false
        elseif line_kind == "comment" then
          block_comment = true
        else
          block_field = true
        end
        line_kind = "empty"
        previous_cr = character == 13
      else
        if line_kind == "empty" then
          line_kind = character == 58 and "comment" or "field"
        end
        previous_cr = false
      end
    end
    if #output == 0 then
      return bytes
    end
    output[#output + 1] = string.sub(bytes, copied_from)
    return table.concat(output)
  end
end

local function safe_code(value)
  if type(value) == "string" and #value <= 64 and value:match("^[A-Za-z][A-Za-z0-9_.%-]*$") then
    return value
  end
end

local terminal_events = {
  ["response.completed"] = true, ["response.incomplete"] = true,
  ["response.failed"] = true, error = true,
}
local counter_details = { cached_tokens = true, cache_write_tokens = true }
local terminal_fields = {
  type = true, code = true, error = { code = true, usage = true }, usage = true,
  response = {
    status = true, error = { code = true },
    usage = {
      input_tokens = true, output_tokens = true, total_tokens = true,
      input_tokens_details = counter_details, prompt_tokens_details = counter_details,
    },
  },
}
local escapes = { ['"'] = '"', ['\\'] = '\\', ['/'] = '/', b = '\b', f = '\f',
                  n = '\n', r = '\r', t = '\t' }

-- Read only the selected JSON fields. Never retain output text or coerced counters.
local function project_json(text)
  local position = 1
  local function skip_space()
    local _, last = text:find("^[ \t\r\n]*", position)
    position = last + 1
  end
  local function quoted(keep)
    local start = position + 1
    position = start
    local from = start
    local parts = keep and {} or nil
    while true do
      local at = text:find('[%z\1-\31"\\]', position)
      if not at then error("Incomplete JSON string") end
      local byte = text:sub(at, at)
      position = at + 1
      if at - start > 384 then parts = nil end
      if parts then parts[#parts + 1] = text:sub(from, at - 1) end
      if byte == '"' then
        if parts then return table.concat(parts) end
        return
      end
      if byte ~= "\\" then error("Invalid JSON string") end
      local escaped = text:sub(position, position)
      if escaped == "u" then
        if not text:find("^%x%x%x%x", position + 1) then error("Invalid JSON escape") end
        if parts then
          local code = tonumber(text:sub(position + 1, position + 4), 16)
          parts[#parts + 1] = code < 128 and string.char(code) or "?"
        end
        position = position + 5
      elseif escapes[escaped] then
        if parts then parts[#parts + 1] = escapes[escaped] end
        position = position + 1
      else
        error("Invalid JSON escape")
      end
      from = position
    end
  end
  local function value(fields, depth)
    if depth > 64 then error("JSON nesting limit") end
    skip_space()
    local first = text:sub(position, position)
    if first == '"' then
      local string_value = quoted(fields == true)
      if fields == true then return string_value or false end
      return
    end
    if first == "{" or first == "[" then
      local selected = type(fields) == "table" and first == "{" and fields or nil
      local result, seen = {}, {}
      local last = first == "{" and "}" or "]"
      position = position + 1
      skip_space()
      if text:sub(position, position) ~= last then
        while true do
          local key
          if first == "{" then
            if text:sub(position, position) ~= '"' then error("Expected JSON key") end
            key = quoted(selected ~= nil)
            skip_space()
            if text:sub(position, position) ~= ":" then error("Expected JSON colon") end
            position = position + 1
          end
          local field = selected and selected[key]
          if field and seen[key] then error("Duplicate terminal JSON field") end
          local item = value(field, depth + 1)
          if field then
            seen[key] = true
            result[key] = item
          end
          skip_space()
          local delimiter = text:sub(position, position)
          if delimiter == last then break end
          if delimiter ~= "," then error("Expected JSON delimiter") end
          position = position + 1
          skip_space()
        end
      end
      position = position + 1
      if selected then return result end
      if fields == true then return false end
      return
    end
    for _, literal in ipairs({"null", "false", "true"}) do
      if text:find("^" .. literal, position) then
        position = position + #literal
        if fields == true and literal ~= "null" then return false end
        return
      end
    end
    local start = position
    if first == "-" then position = position + 1 end
    local digit = text:sub(position, position)
    local _, last = text:find("^[1-9]%d*", position)
    if digit == "0" then last = position end
    if not last then error("Invalid JSON number") end
    position = last + 1
    local _, fraction = text:find("^%.%d+", position)
    if fraction then position = fraction + 1 end
    local _, exponent = text:find("^[Ee][+-]?%d+", position)
    if exponent then position = exponent + 1 end
    if fields == true then
      if fraction or exponent or first == "-" or last - start > 15 then return false end
      local number = tonumber(text:sub(start, last))
      if number and number <= 9007199254740991 then return number end
      return false
    end
  end
  local result = value(terminal_fields, 0)
  skip_space()
  if position ~= #text + 1 then error("Unexpected JSON tail") end
  return result
end

function responses_terminal_reader()
  local line, data = {}, {}
  local length, size = 0, 0
  local limit = 10485760
  local event, previous_cr, oversized, pending_error
  return function(bytes)
    local notice
    local offset = 1
    while offset <= #bytes do
      local newline = bytes:find("[\r\n]", offset)
      local stop = newline or (#bytes + 1)
      if stop > offset then
        length = length + stop - offset
        if length <= limit then line[#line + 1] = bytes:sub(offset, stop - 1) end
      end
      if not newline then
        previous_cr = false
        break
      end
      local cr = bytes:byte(newline) == 13
      if not (previous_cr and not cr and stop == offset and length == 0) then
        if length == 0 then
          if not oversized and #data > 0 and (not event or event == "message" or terminal_events[event]) then
            local ok, frame = pcall(project_json, table.concat(data, "\n"))
            if ok and frame and terminal_events[frame.type] then
              local response = frame.response or {}
              local err = frame.error or {}
              local code = safe_code(err.code) or safe_code(frame.code)
              local conflict = (frame.code ~= nil and frame.code ~= code)
                  or (err.code ~= nil and err.code ~= code) or frame.usage ~= nil or err.usage ~= nil
              if event and event ~= "message" and event ~= frame.type then
                if pending_error then return pending_error end
              elseif pending_error then
                if frame.type ~= "response.failed" or response.status ~= "failed"
                    or (response.error or {}).code ~= pending_error.code
                    or conflict or (code and code ~= pending_error.code) then
                  return pending_error
                end
                return frame
              elseif frame.type == "error" then
                -- Publish the error now, but allow a matching final failure to supply usage.
                if not code or frame.response or conflict then return frame end
                pending_error = {type = "error", code = code}
                notice = pending_error
              elseif type(response.status) == "string"
                  and frame.type == "response." .. response.status then
                return frame
              end
            end
          end
          data, size, event, oversized = {}, 0, nil, false
        elseif length > limit then
          oversized = true
        elseif not oversized then
          local text = table.concat(line)
          local field, content = text:match("^([^:]*): ?(.*)$")
          if field == "event" then event = content
          elseif field == "data" or text == "data" then
            content = content or ""
            size = size + #content + 1
            if size > limit then oversized = true
            else data[#data + 1] = content end
          end
        end
        line, length = {}, 0
      end
      previous_cr, offset = cr, newline + 1
    end
    return notice, true
  end
end

local function capture_responses_terminal(handle)
  local read_frame = responses_terminal_reader()
  for chunk in handle:bodyChunks() do
    local frame, more = read_frame(chunk:getBytes(0, chunk:length()))
    if frame then
      local metadata = handle:streamInfo():dynamicMetadata()
      local response = frame.response or {}
      local usage = response.usage or {}
      local detail = usage.input_tokens_details or usage.prompt_tokens_details or {}
      local counters = { input = usage.input_tokens, output = usage.output_tokens,
                         total = usage.total_tokens, cache_read = detail.cached_tokens,
                         cache_write = detail.cache_write_tokens }
      for key, value in pairs(counters) do
        metadata:set("turnstile.responses", key, type(value) == "number" and value or "invalid")
      end
      if frame.type ~= "error" or response.status == "failed" then
        metadata:set("turnstile.responses", "status", response.status)
      end
      metadata:set("turnstile.responses", "error",
        safe_code((response.error or {}).code) or safe_code((frame.error or {}).code) or "-")
      metadata:set("turnstile.responses", "root_code", safe_code(frame.code) or "-")
      metadata:set("turnstile.responses", "event", frame.type)
      if not more then return end
    end
  end
end

function envoy_on_response(handle)
  local metadata = handle:streamInfo():dynamicMetadata():get("turnstile.request") or {}
  local headers = handle:headers()
  local content_type = string.lower(headers:get("content-type") or "")
  local media_type = string.match(content_type, "^%s*([^;%s]+)")
  local encoding = string.lower(headers:get("content-encoding") or "identity")
  if media_type ~= "text/event-stream" or headers:get(":status") ~= "200" or encoding ~= "identity" then
    return
  end
  if metadata.api_format == "openai_responses" then
    capture_responses_terminal(handle)
    return
  end
  if metadata.api_format ~= "anthropic_messages" then
    return
  end
  for _, name in ipairs({"content-length", "etag", "content-md5", "digest", "content-digest"}) do
    headers:remove(name)
  end
  local transform = heartbeat_transformer()
  for chunk in handle:bodyChunks() do
    local bytes = chunk:getBytes(0, chunk:length())
    local converted = transform(bytes)
    if converted ~= bytes then
      chunk:setBytes(converted)
    end
  end
end
