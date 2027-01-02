local M = {}

local TERMINAL = "com.superlogical.terminal"
local SHELL_FLAVOR = "com.superlogical.terminal.shell"

local EXCEPT_SUBCOMMANDS = {
  "acp", "run", "ps", "brief", "output", "search", "wait", "send",
  "interrupt", "unpause", "respond", "dismiss", "stop", "tasks",
  "login", "logout", "config", "upgrade", "update", "doctor",
  "models", "cost", "web", "help", "version", "__worker",
}

local function trim(s)
  if type(s) ~= "string" then return "" end
  return (s:gsub("^%s+", ""):gsub("%s+$", ""))
end

local function single_line(s, limit)
  if type(s) ~= "string" then return "" end
  local out = trim(s:gsub("[%c]+", " "):gsub("%s+", " "))
  if limit and #out > limit then
    out = out:sub(1, limit) .. "..."
  end
  return out
end

local function url_decode(s)
  return (s:gsub("%%(%x%x)", function(hex)
    return string.char(tonumber(hex, 16))
  end))
end

local function decode_pwd(raw)
  if type(raw) ~= "string" or raw == "" then return nil end
  local path = raw:match("^file://[^/]*(/.*)$")
  if path then return url_decode(path) end
  if raw:sub(1, 1) == "/" then return raw end
  return nil
end

local function abbrev_home(path, home)
  if type(path) ~= "string" or path == "" then return "-" end
  if home and home ~= "" then
    if path == home then return "~" end
    if path:sub(1, #home + 1) == home .. "/" then
      return "~" .. path:sub(#home + 1)
    end
  end
  return path
end

local function resolve_klaude(opts)
  if opts and type(opts.klaude) == "string" and opts.klaude ~= "" then
    return opts.klaude
  end
  local home = os.getenv("HOME") or ""
  if home ~= "" then
    local candidate = home .. "/.local/bin/klaude"
    local f = io.open(candidate, "r")
    if f then
      f:close()
      return candidate
    end
  end
  return "klaude"
end

local function exec_klaude(klaude_bin, argv, opts)
  local full = { klaude_bin }
  for _, arg in ipairs(argv) do
    table.insert(full, tostring(arg))
  end
  local exec_opts = { timeout = (opts and opts.timeout) or 15 }
  if opts and opts.cwd then exec_opts.cwd = opts.cwd end
  local r, err = rex.exec(full, exec_opts)
  if r == nil then return nil, err end
  if not r.ok then
    local msg = trim(r.stderr ~= "" and r.stderr or r.stdout)
    if msg == "" then msg = "klaude exited with code " .. tostring(r.code) end
    return nil, msg
  end
  return r.stdout, nil
end

local function exec_klaude_json(klaude_bin, argv, opts)
  local out, err = exec_klaude(klaude_bin, argv, opts)
  if out == nil then return nil, err end
  local data, derr = rex.json.decode(out)
  if data == nil then return nil, derr end
  return data, nil
end

local function collect_blocks(node, out)
  if type(node) ~= "table" then return end
  if node.block_id then
    table.insert(out, node)
  end
  if node.block then collect_blocks(node.block, out) end
  if node.split then
    collect_blocks(node.split.before, out)
    collect_blocks(node.split.after, out)
  end
  if node.before then collect_blocks(node.before, out) end
  if node.after then collect_blocks(node.after, out) end
end

local function extract_resume_sid(cmd)
  if type(cmd) ~= "table" then return nil end
  for i = 1, #cmd - 1 do
    if cmd[i] == "-r" or cmd[i] == "--resume" then
      return cmd[i + 1]
    end
  end
  return nil
end

local function scan_rex_klaude_panes()
  local by_sid = {}
  local panes = {}
  local listed = rex.call("session.list")
  if type(listed) ~= "table" or type(listed.sessions) ~= "table" then
    return by_sid, panes
  end
  for _, sess in ipairs(listed.sessions) do
    local view = rex.call("session.view", { session_id = sess.session_id })
    if type(view) == "table" and type(view.windows) == "table" then
      for _, win in ipairs(view.windows) do
        local blocks = {}
        collect_blocks(win.layout, blocks)
        if type(win.layers) == "table" then
          for _, layer in ipairs(win.layers) do
            if type(layer.blocks) == "table" then
              for _, blk in ipairs(layer.blocks) do
                table.insert(blocks, blk)
              end
            end
            collect_blocks(layer.layout, blocks)
          end
        end
        for _, blk in ipairs(blocks) do
          if blk.block_id and blk.creator_name == TERMINAL then
            local st = rex.call("block.method", {
              session_id = sess.session_id,
              block_id = blk.block_id,
              method = "program_status",
            })
            local root_status = nil
            local child_count = 0
            local is_klaude = false
            if type(st) == "table" and type(st.records) == "table" then
              for _, rec in ipairs(st.records) do
                if rec.effective_app == "klaude" or rec.app == "klaude" then
                  is_klaude = true
                  if rec.id == nil or rec.id == "" then
                    root_status = rec
                  else
                    child_count = child_count + 1
                  end
                end
              end
            end
            local sid = nil
            local rr = rex.call("block.method", {
              session_id = sess.session_id,
              block_id = blk.block_id,
              method = "program_resume_records",
            })
            if type(rr) == "table" and type(rr.records) == "table" then
              for _, rec in ipairs(rr.records) do
                if rec.program == "klaude" or (type(rec.command) == "table" and type(rec.command[1]) == "string" and rec.command[1]:match("klaude$")) then
                  is_klaude = true
                  sid = extract_resume_sid(rec.command)
                  if sid then break end
                end
              end
            end
            if is_klaude then
              local info = {
                rex_session_id = sess.session_id,
                rex_session_label = sess.label or "",
                window_id = win.window_id,
                window_label = win.label or "",
                block_id = blk.block_id,
                klaude_session_id = sid,
                status = root_status,
                child_count = child_count,
              }
              table.insert(panes, info)
              if sid then by_sid[sid] = info end
            end
          end
        end
      end
    end
  end
  return by_sid, panes
end

local function is_session_online(row)
  if type(row) ~= "table" then return false end
  if row.online == true then return true end
  local st = row.state
  if st == "working" then return true end
  if type(row.status) == "table" then
    local exec = row.status.execution
    if exec and exec ~= "" and exec ~= "none" then return true end
    local owned = row.status.owned
    if type(owned) == "table" and ((owned.active_agents or 0) > 0 or (owned.active_shells or 0) > 0) then
      return true
    end
  end
  return false
end

local function session_rank(row, online, pane)
  local st = row.state or ""
  if online and st == "needs_you" then return 1 end
  if online and st == "working" then return 2 end
  if pane ~= nil then return 3 end
  if online then return 4 end
  if st == "needs_you" then return 5 end
  return 6
end

local function session_title(row)
  local t = single_line(row.title, 72)
  if t ~= "" then return t end
  local n = single_line(row.name, 72)
  if n ~= "" then return n end
  if type(row.user_messages) == "table" and #row.user_messages > 0 then
    local m = single_line(row.user_messages[1], 72)
    if m ~= "" then return m end
  end
  return (row.id or ""):sub(1, 8)
end

local function session_detail(row, online, pane)
  local parts = {}
  local st = row.state or "idle"
  if pane and pane.status and pane.status.state then
    local ps = pane.status.state
    if pane.status.progress then
      table.insert(parts, ps .. " " .. tostring(pane.status.progress) .. "%")
    else
      table.insert(parts, ps)
    end
  elseif st == "needs_you" then
    table.insert(parts, online and "needs you" or "error")
  elseif st == "working" then
    table.insert(parts, "working")
  elseif online then
    table.insert(parts, "online")
  else
    table.insert(parts, "history")
  end
  if pane then
    table.insert(parts, "rex")
  end
  return table.concat(parts, " · ")
end

local function focus_rex_pane(ctx, pane)
  rex.call("session.focus_block", {
    session_id = pane.rex_session_id,
    block_id = pane.block_id,
  })
  if ctx and ctx.client_id and ctx.session_id ~= pane.rex_session_id then
    pcall(rex.client.queue, "session.select", { session_id = pane.rex_session_id })
  end
end

local function open_terminal_layer(argv, cwd, label, focus)
  local options = {
    command = argv,
    exit = { on_completion = false },
  }
  if cwd and cwd ~= "" then options.cwd = cwd end
  local res, err = rex.session.new_layer{
    bounds = { 0.12, 0.12, 0.76, 0.76 },
    focus = focus == true,
    layout = rex.layout.block{
      flavor = SHELL_FLAVOR,
      label = label,
      options = options,
    },
  }
  if err ~= nil then error(err, 0) end
  return res
end

local function open_terminal_split(ctx, argv, cwd, label, focus)
  local options = {
    command = argv,
    exit = { on_completion = false },
  }
  if cwd and cwd ~= "" then options.cwd = cwd end
  local req = {
    direction = "horizontal",
    side = "after",
    ratio = 0.55,
    focus = focus == true,
    layout = rex.layout.block{
      flavor = SHELL_FLAVOR,
      label = label,
      options = options,
    },
  }
  if ctx and ctx.block_id then req.anchor_id = ctx.block_id end
  local res, err = rex.session.new_split(req)
  if err ~= nil then error(err, 0) end
  return res
end

local function read_pane_tail(session_id, block_id, max_lines)
  local res, err = rex.call("block.method", {
    session_id = session_id,
    block_id = block_id,
    method = "format",
    args = {
      format = "text",
      trim = true,
      unwrap = true,
      max_bytes = 65536,
    },
  })
  if type(res) ~= "table" then return nil, err end
  local text = res.content or ""
  if res.id and res.total and res.total > 49152 then
    local offset = math.max(0, res.total - 32768)
    local chunk = rex.call("block.method", {
      session_id = session_id,
      block_id = block_id,
      method = "blob_read",
      args = {
        id = res.id,
        offset = offset,
        max_bytes = 49152,
      },
    })
    if type(chunk) == "table" and type(chunk.data) == "string" and chunk.data ~= "" then
      text = chunk.data
    elseif type(chunk) == "table" and type(chunk.content) == "string" and chunk.content ~= "" then
      text = chunk.content
    end
  end
  local lines = {}
  for line in (text .. "\n"):gmatch("(.-)\n") do
    table.insert(lines, line)
  end
  while #lines > 0 and trim(lines[#lines]) == "" do
    table.remove(lines)
  end
  local limit = max_lines or 80
  if #lines > limit then
    local tail = {}
    for i = #lines - limit + 1, #lines do
      table.insert(tail, lines[i])
    end
    lines = tail
  end
  return table.concat(lines, "\n"), nil
end

local function load_sessions(klaude_bin)
  local online_map = {}
  local online_data = exec_klaude_json(klaude_bin, { "ps", "--json" })
  if type(online_data) == "table" and type(online_data.sessions) == "table" then
    for _, s in ipairs(online_data.sessions) do
      if s.id then online_map[s.id] = true end
    end
  end
  local hist_data, err = exec_klaude_json(klaude_bin, { "ps", "--history", "--limit", "50", "--json" })
  if hist_data == nil then return nil, online_map, err end
  return hist_data.sessions or {}, online_map, nil
end

local function handle_respond(klaude_bin, sid)
  local brief, err = exec_klaude_json(klaude_bin, { "brief", sid, "--json" })
  if brief == nil then error(err, 0) end
  local pending = brief.pending_request
  if type(pending) ~= "table" then
    error("No pending question for session " .. sid:sub(1, 8), 0)
  end
  local prompt_text = single_line(pending.prompt, 80)
  if prompt_text == "" then prompt_text = "Respond to Klaude" end
  local options = pending.options
  if type(options) == "table" and #options > 0 then
    local items = {}
    for _, opt in ipairs(options) do
      table.insert(items, {
        id = "opt:" .. tostring(opt.index),
        title = tostring(opt.index) .. ". " .. single_line(opt.label, 64),
        subtitle = single_line(opt.description, 80),
      })
    end
    table.insert(items, { id = "__custom__", title = "Type custom answer…", icon = "code" })
    table.insert(items, { id = "__deny__", title = "Decline / Cancel", icon = "tag" })
    local chosen = rex.ui.pick{ title = prompt_text, items = items }
    if chosen == nil then return end
    if chosen == "__deny__" then
      local _, rerr = exec_klaude(klaude_bin, { "respond", sid, "--deny" })
      if rerr then error(rerr, 0) end
      return
    end
    if chosen == "__custom__" then
      local answer = rex.ui.input{ title = prompt_text, confirm = "Send answer" }
      if answer == nil or trim(answer) == "" then return end
      local _, rerr = exec_klaude(klaude_bin, { "respond", sid, "--text", answer })
      if rerr then error(rerr, 0) end
      return
    end
    local idx = chosen:match("^opt:(%d+)$")
    if idx then
      local _, rerr = exec_klaude(klaude_bin, { "respond", sid, "--option", idx })
      if rerr then error(rerr, 0) end
    end
    return
  end
  local answer = rex.ui.input{ title = prompt_text, confirm = "Send answer" }
  if answer == nil or trim(answer) == "" then return end
  local _, rerr = exec_klaude(klaude_bin, { "respond", sid, "--text", answer })
  if rerr then error(rerr, 0) end
end

local function register_resume_rule(opts, klaude_bin)
  local home = os.getenv("HOME") or ""
  local programs = { "klaude", "klaude-code" }
  local seen = { ["klaude"] = true, ["klaude-code"] = true }
  local function add_program(p)
    if type(p) == "string" and p ~= "" and not seen[p] then
      seen[p] = true
      table.insert(programs, p)
    end
  end
  if home ~= "" then add_program(home .. "/.local/bin/klaude") end
  if klaude_bin:sub(1, 1) == "/" then add_program(klaude_bin) end
  if opts and type(opts.resume_programs) == "table" then
    for _, p in ipairs(opts.resume_programs) do add_program(p) end
  end
  local rule = {
    command = { programs, { "-r", "--resume" }, rex.match.id },
    flags = {
      ["--alt-screen"] = "keep",
      ["--no-alt-screen"] = "keep",
      ["-d"] = "keep",
      ["--debug"] = "keep",
      ["-m"] = { "keep", values = "optional" },
      ["--model"] = { "keep", values = "optional" },
      ["-c"] = "drop",
      ["--continue"] = "drop",
      ["-r"] = { "drop", values = "optional" },
      ["--resume"] = { "drop", values = "optional" },
    },
    except = EXCEPT_SUBCOMMANDS,
  }
  if opts and opts.resume_dir ~= nil then
    rule.dir = opts.resume_dir
  end
  rex.set("resume.trust.klaude", rule)
end

function M.setup(opts)
  opts = opts or {}
  local klaude_bin = resolve_klaude(opts)
  local home = os.getenv("HOME") or ""

  if opts.resume ~= false then
    register_resume_rule(opts, klaude_bin)
  end

  rex.action{
    name = "klaude_sessions",
    title = "Klaude: Sessions & Control",
    description = "Browse live and saved Klaude sessions, focus panes, respond, send, or resume",
    category = "Klaude",
    keywords = "klaude agent session resume respond focus",
    run = function(ctx, args)
      local rows, online_map, err = load_sessions(klaude_bin)
      if rows == nil then error(err, 0) end
      local panes_by_sid = scan_rex_klaude_panes()
      local entries = {}
      for _, row in ipairs(rows) do
        local sid = row.id or ""
        local online = online_map[sid] == true or is_session_online(row)
        local pane = panes_by_sid[sid]
        table.insert(entries, {
          row = row,
          sid = sid,
          online = online,
          pane = pane,
          rank = session_rank(row, online, pane),
          updated = tonumber(row.updated_at) or 0,
        })
      end
      table.sort(entries, function(a, b)
        if a.rank ~= b.rank then return a.rank < b.rank end
        return a.updated > b.updated
      end)
      if #entries == 0 then
        error("No Klaude sessions found", 0)
      end
      local by_id = {}
      local items = {}
      for _, e in ipairs(entries) do
        by_id[e.sid] = e
        local sub_parts = { e.sid:sub(1, 8), abbrev_home(e.row.work_dir, home) }
        if e.pane and e.pane.status and type(e.pane.status.msg) == "string" and e.pane.status.msg ~= "" then
          table.insert(sub_parts, single_line(e.pane.status.msg, 48))
        end
        table.insert(items, {
          id = e.sid,
          title = session_title(e.row),
          subtitle = table.concat(sub_parts, " · "),
          detail = session_detail(e.row, e.online, e.pane),
          icon = e.pane and "terminal" or (e.online and "code" or "clock"),
        })
      end
      local chosen_id = rex.ui.pick{
        title = "Klaude Sessions",
        placeholder = "Filter sessions by title, id, or directory",
        items = items,
      }
      if chosen_id == nil then return end
      local entry = by_id[chosen_id]
      if entry == nil then return end

      local actions = {}
      if entry.pane then
        table.insert(actions, { id = "focus", title = "Focus Rex pane", subtitle = entry.pane.rex_session_label, icon = "terminal" })
      end
      local has_input = false
      local has_paused = false
      local has_error = false
      if type(entry.row.status) == "table" and type(entry.row.status.attention) == "table" then
        for _, att in ipairs(entry.row.status.attention) do
          if att.kind == "needs_input" then has_input = true end
          if att.kind == "paused" then has_paused = true end
          if att.kind == "error" then has_error = true end
        end
      end
      if entry.online then
        if has_input then
          table.insert(actions, { id = "respond", title = "Respond to pending question…", icon = "person" })
        end
        table.insert(actions, { id = "send", title = "Send message…", icon = "code" })
        table.insert(actions, { id = "watch", title = "Watch live output (floating layer)", icon = "terminal" })
        if has_paused then
          table.insert(actions, { id = "unpause", title = "Unpause session", icon = "plus" })
        end
        if has_error then
          table.insert(actions, { id = "dismiss", title = "Dismiss error", icon = "tag" })
        end
        table.insert(actions, { id = "interrupt", title = "Interrupt current turn", icon = "clock" })
        table.insert(actions, { id = "stop", title = "Stop child agents", icon = "server" })
      else
        table.insert(actions, { id = "resume_split", title = "Resume in new split", icon = "terminal" })
        table.insert(actions, { id = "resume_window", title = "Resume in new tab", icon = "plus" })
      end
      table.insert(actions, { id = "brief", title = "View brief (floating layer)", icon = "document" })
      table.insert(actions, { id = "web", title = "Open Web Viewer", icon = "globe" })

      local op = rex.ui.pick{
        title = session_title(entry.row),
        placeholder = "Choose action",
        items = actions,
      }
      if op == nil then return end

      local sid = entry.sid
      local cwd = entry.row.work_dir
      if op == "focus" then
        focus_rex_pane(ctx, entry.pane)
      elseif op == "respond" then
        handle_respond(klaude_bin, sid)
      elseif op == "send" then
        local text = rex.ui.input{ title = "Send to " .. sid:sub(1, 8), placeholder = "Message for Klaude", confirm = "Send" }
        if text == nil or trim(text) == "" then return end
        local _, serr = exec_klaude(klaude_bin, { "send", sid, "--", text })
        if serr then error(serr, 0) end
      elseif op == "watch" then
        open_terminal_layer({ klaude_bin, "output", "--follow", sid }, cwd, "klaude " .. sid:sub(1, 8), false)
      elseif op == "unpause" then
        local _, uerr = exec_klaude(klaude_bin, { "unpause", sid })
        if uerr then error(uerr, 0) end
      elseif op == "dismiss" then
        local _, derr = exec_klaude(klaude_bin, { "dismiss", sid })
        if derr then error(derr, 0) end
      elseif op == "interrupt" then
        local _, ierr = exec_klaude(klaude_bin, { "interrupt", sid })
        if ierr then error(ierr, 0) end
      elseif op == "stop" then
        local _, sterr = exec_klaude(klaude_bin, { "stop", sid })
        if sterr then error(sterr, 0) end
      elseif op == "resume_split" then
        open_terminal_split(ctx, { klaude_bin, "-r", sid }, cwd, "klaude " .. sid:sub(1, 8), true)
      elseif op == "resume_window" then
        local options = { command = { klaude_bin, "-r", sid } }
        if cwd and cwd ~= "" then options.cwd = cwd end
        local _, werr = rex.session.new_window{
          label = "klaude",
          layout = rex.layout.block{ flavor = SHELL_FLAVOR, options = options },
        }
        if werr then error(werr, 0) end
      elseif op == "brief" then
        open_terminal_layer({ klaude_bin, "brief", sid }, cwd, "brief " .. sid:sub(1, 8), true)
      elseif op == "web" then
        local _, werr = rex.session.new_window{
          label = "klaude-web",
          layout = rex.layout.block{
            flavor = SHELL_FLAVOR,
            options = { command = { klaude_bin, "web" } },
          },
        }
        if werr then error(werr, 0) end
      end
      return { session_id = sid, action = op }
    end,
  }

  rex.action{
    name = "klaude_send_pane",
    title = "Klaude: Send Current Pane Context",
    description = "Capture the focused terminal pane output and pwd, then send it to a Klaude session",
    category = "Klaude",
    keywords = "klaude send pane context terminal capture",
    args = { lines = "integer?", prompt = "string?", target = "string?" },
    run = function(ctx, args)
      if not ctx.session_id or not ctx.block_id then error("No focused terminal block", 0) end
      local tail, terr = read_pane_tail(ctx.session_id, ctx.block_id, args.lines or 80)
      if tail == nil then error(terr or "Could not capture pane output", 0) end
      local pwd_res = rex.call("block.method", {
        session_id = ctx.session_id,
        block_id = ctx.block_id,
        method = "pwd",
      })
      local cwd = decode_pwd(type(pwd_res) == "table" and pwd_res.pwd or nil)

      local prompt = args.prompt
      if prompt == nil then
        local typed, why = rex.ui.input{
          title = "Send pane output to Klaude",
          placeholder = "Optional instruction (leave empty to send terminal output only)",
          confirm = "Choose target",
        }
        if typed == nil then return end
        prompt = typed
      end

      local target = args.target
      if target == nil or target == "" then
        local online_data = exec_klaude_json(klaude_bin, { "ps", "--json" })
        local items = {
          {
            id = "__new__",
            title = "Start new Klaude task in this directory",
            subtitle = abbrev_home(cwd, home),
            icon = "plus",
          },
        }
        if type(online_data) == "table" and type(online_data.sessions) == "table" then
          for _, row in ipairs(online_data.sessions) do
            table.insert(items, {
              id = row.id,
              title = session_title(row),
              subtitle = (row.id or ""):sub(1, 8) .. " · " .. abbrev_home(row.work_dir, home),
              detail = row.state or "online",
              icon = "terminal",
            })
          end
        end
        target = rex.ui.pick{
          title = "Target Klaude session",
          placeholder = "Choose an online session or start a new one",
          items = items,
        }
        if target == nil then return end
      end

      local header = cwd and ("Terminal pane context (cwd: " .. cwd .. "):\n") or "Terminal pane context:\n"
      local body = header .. "```\n" .. tail .. "\n```"
      if trim(prompt) ~= "" then
        body = trim(prompt) .. "\n\n" .. body
      end

      if target == "__new__" then
        local argv = { "run", "--json" }
        if cwd and cwd ~= "" then
          table.insert(argv, "--dir")
          table.insert(argv, cwd)
        end
        table.insert(argv, "--")
        table.insert(argv, body)
        local created, cerr = exec_klaude_json(klaude_bin, argv)
        if created == nil then error(cerr, 0) end
        local sid = created.session_id or created.id
        if sid and sid ~= "" then
          open_terminal_layer({ klaude_bin, "output", "--follow", sid }, cwd, "klaude " .. sid:sub(1, 8), false)
        end
        return { session_id = sid, mode = "new" }
      end

      local _, serr = exec_klaude(klaude_bin, { "send", target, "--", body })
      if serr then error(serr, 0) end
      return { session_id = target, mode = "send" }
    end,
  }

  rex.action{
    name = "klaude_watch_task",
    title = "Klaude: Watch Live Output",
    description = "Open a floating layer or split streaming live output from a Klaude session",
    category = "Klaude",
    keywords = "klaude watch output task stream monitor",
    args = { target = "string?", placement = "string?" },
    run = function(ctx, args)
      local target = args.target
      local cwd = nil
      local online = true
      if target == nil or target == "" then
        local rows, online_map, err = load_sessions(klaude_bin)
        if rows == nil then error(err, 0) end
        local panes_by_sid = scan_rex_klaude_panes()
        local entries = {}
        for _, row in ipairs(rows) do
          local sid = row.id or ""
          local is_on = online_map[sid] == true or is_session_online(row)
          local pane = panes_by_sid[sid]
          table.insert(entries, {
            row = row,
            sid = sid,
            online = is_on,
            pane = pane,
            rank = session_rank(row, is_on, pane),
            updated = tonumber(row.updated_at) or 0,
          })
        end
        table.sort(entries, function(a, b)
          if a.rank ~= b.rank then return a.rank < b.rank end
          return a.updated > b.updated
        end)
        if #entries == 0 then error("No Klaude sessions found", 0) end
        local by_id = {}
        local items = {}
        for _, e in ipairs(entries) do
          by_id[e.sid] = e
          table.insert(items, {
            id = e.sid,
            title = session_title(e.row),
            subtitle = e.sid:sub(1, 8) .. " · " .. abbrev_home(e.row.work_dir, home),
            detail = session_detail(e.row, e.online, e.pane),
            icon = e.online and "terminal" or "clock",
          })
        end
        target = rex.ui.pick{
          title = "Watch Klaude session",
          placeholder = "Pick a session to stream",
          items = items,
        }
        if target == nil then return end
        local entry = by_id[target]
        if entry then
          cwd = entry.row.work_dir
          online = entry.online
        end
      end

      local argv = online and { klaude_bin, "output", "--follow", target } or { klaude_bin, "brief", target }
      local label = "klaude " .. target:sub(1, 8)
      if args.placement == "split" then
        open_terminal_split(ctx, argv, cwd, label, false)
      else
        open_terminal_layer(argv, cwd, label, false)
      end
      return { session_id = target, placement = args.placement or "layer" }
    end,
  }

  if type(opts.keybinds) == "table" then
    if type(opts.keybinds.sessions) == "string" then
      rex.bind(opts.keybinds.sessions, "klaude_sessions")
    end
    if type(opts.keybinds.send_pane) == "string" then
      rex.bind(opts.keybinds.send_pane, "klaude_send_pane")
    end
    if type(opts.keybinds.watch_task) == "string" then
      rex.bind(opts.keybinds.watch_task, "klaude_watch_task")
    end
  end
end

return M
