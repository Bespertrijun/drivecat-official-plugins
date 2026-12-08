/**
 * PrettyServer 媒体服务助手 — iframe UI (no build step).
 * API prefix: /api/plugins/{plugin_id}/pretty-server
 */
;(function () {
  'use strict'

  // ── API: own fetch so validation messages (detail) reach the user; token comes from host.init ──
  let token = ''
  window.addEventListener('message', function (e) {
    if (e.data && e.data.protocol === 'drivecat.plugin.v1' && e.data.type === 'host.init') {
      token = (e.data.payload && e.data.payload.token) || token
    }
  })

  async function api (method, path, body) {
    const ctx = DriveCat.getContext() || {}
    const response = await fetch(location.origin + '/api/plugins/' + (ctx.plugin_id || '') + '/pretty-server' + path, {
      method: method,
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    let data = null
    try { data = await response.json() } catch (_) { data = null }
    // The host's page token only works for this plugin and expires (30 minutes); it is not renewed while open.
    if (response.status === 401) throw new Error('登录已失效，请关闭后重新打开本插件页面')
    if (!response.ok) {
      const detail = data && typeof data.detail === 'string' ? data.detail : ''
      throw new Error(detail || '请求失败（HTTP ' + response.status + '）')
    }
    return data
  }

  // ── DOM helpers ──
  const $ = function (id) { return document.getElementById(id) }
  const PROPS = { value: 1, checked: 1, disabled: 1, hidden: 1, selected: 1, open: 1 }

  function h (tag, attrs) {
    const el = document.createElement(tag)
    attrs = attrs || {}
    Object.keys(attrs).forEach(function (key) {
      const value = attrs[key]
      if (value === undefined || value === null || value === false && !PROPS[key]) return
      if (key === 'class') el.className = value
      else if (key.slice(0, 2) === 'on') el.addEventListener(key.slice(2), value)
      else if (PROPS[key]) el[key] = value
      else el.setAttribute(key, value === true ? '' : value)
    })
    for (let i = 2; i < arguments.length; i++) append(el, arguments[i])
    return el
  }

  function append (el, child) {
    if (child === null || child === undefined || child === false) return
    if (Array.isArray(child)) { child.forEach(function (c) { append(el, c) }); return }
    el.appendChild(child instanceof Node ? child : document.createTextNode(String(child)))
  }

  function setStatus (el, text, kind) {
    el.textContent = text || ''
    el.className = 'status' + (kind ? ' ' + kind : '')
  }

  function resize () { if (window.DriveCat) DriveCat.resize() }

  // Times are shown in the DriveCat host timezone (the one cron runs in), not the browser's; an unknown zone
  // name falls back to the browser's.
  const WEEKDAYS = { Sun: '周日', Mon: '周一', Tue: '周二', Wed: '周三', Thu: '周四', Fri: '周五', Sat: '周六' }
  const clocks = {}
  function clock (date) {
    const zone = state.timezone || ''
    if (!clocks[zone]) {
      const options = { hourCycle: 'h23', month: 'numeric', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', weekday: 'short' }
      try {
        clocks[zone] = new Intl.DateTimeFormat('en-US', Object.assign({ timeZone: zone || undefined }, options))
      } catch (_) { clocks[zone] = new Intl.DateTimeFormat('en-US', options) }
    }
    const parts = {}
    clocks[zone].formatToParts(date).forEach(function (p) { parts[p.type] = p.value })
    return parts
  }

  function fmtTime (epoch) {
    if (!epoch) return '—'
    const c = clock(new Date(epoch * 1000))
    return c.month + '-' + c.day + ' ' + c.hour + ':' + c.minute
  }

  function fmtIso (iso) {
    const c = clock(new Date(iso))
    return c.month + '-' + c.day + ' ' + WEEKDAYS[c.weekday] + ' ' + c.hour + ':' + c.minute
  }

  function fmtClock (epoch) {
    const c = clock(new Date(epoch * 1000))
    return c.month + '-' + c.day + ' ' + c.hour + ':' + c.minute + ':' + c.second
  }

  function fmtDuration (ms) {
    if (ms === null || ms === undefined) return ''
    const s = Math.round(ms / 1000)
    if (s < 60) return s + ' 秒'
    if (s < 3600) return Math.floor(s / 60) + ' 分 ' + (s % 60) + ' 秒'
    return Math.floor(s / 3600) + ' 时 ' + Math.floor((s % 3600) / 60) + ' 分'
  }

  async function busy (button, task) {
    if (button) button.disabled = true
    try { return await task() } finally { if (button) button.disabled = false; resize() }
  }

  function toast (message, type) { if (window.DriveCat) DriveCat.toast(message, type || 'info') }

  const TYPE_LABELS = { plex: 'Plex', emby: 'Emby', jellyfin: 'Jellyfin' }
  const RUN_LABELS = {
    running: '运行中', success: '成功', warning: '完成（有需处理项）', partial: '部分失败', failed: '失败',
    cancelled: '已取消', interrupted: '已中断',
  }
  const RUN_KINDS = { success: 'ok', warning: 'warn', partial: 'warn', failed: 'err', running: 'run' }
  const TRIGGER_LABELS = { schedule: '定时', manual: '手动' }
  const TASK_HINTS = {
    roletask: '用 TMDB 把演员名改为简体中文。Emby 逐个处理演员，Plex 逐部处理影片的演员表。需要 TMDB API Key。',
    sorttask: '按拼音首字母设置排序。Emby / Jellyfin 会把拼音搜索词写入「原标题（OriginalTitle）」并覆盖原值；Emby 会锁定原标题和排序名。',
    scantask: '按各自的 Cron 定时刷新所选媒体库。',
    mergetask: '把 TMDB ID 相同的多个电影版本合并为一个条目（只处理电影，含混合库中的电影）。',
    titletask: '用 TMDB 的中文标题替换非中文标题；季标题只在 TMDB 有中文季名时修改。需要 TMDB API Key。',
  }
  const TITLE_SWITCHES = { movie_title: '电影标题', show_title: '剧集标题', season_title: '季标题' }

  const state = {
    servers: [],
    timezone: '',
    editing: null,
    libs: {},
    env: null,
    phrases: [],
    importPreview: null,
    taskLabels: {},
    taskSupport: {},
    drafts: {}, // server id -> { base: JSON of the saved tasks it was copied from, data: edited copy }
    openTasks: {}, // server id -> task panel expanded
    picker: {}, // server id -> { items, error } for the scan library picker
    forms: {}, // 'server' / 'sync' / 'rule' -> { key, el }: the open form, re-attached on re-render
    logs: { offset: 0, limit: 50, total: 0, seq: 0 },
    sync: { tasks: [], servers: [], editing: null, loaded: false },
    refresh: { rules: [], drives: [], servers: [], queue: { items: [], total: 0, inbox: 0 }, hooks: true, editing: null, loaded: false },
  }

  // ── re-render helpers ──
  // An open form is built once and re-attached on every re-render, so a background refresh never clears what
  // the user is typing.
  function heldForm (kind, key, build) {
    const held = state.forms[kind]
    if (held && held.key === key) return held.el
    state.forms[kind] = { key: key, el: build() }
    return state.forms[kind].el
  }

  // Re-render without losing the focused input and caret: re-attached nodes get focus back, rebuilt inputs are
  // found again by their data-focus key.
  function keepFocus (render) {
    const active = document.activeElement
    const key = active && active.dataset ? active.dataset.focus : ''
    let range = null
    try { if (active && typeof active.selectionStart === 'number') range = [active.selectionStart, active.selectionEnd] } catch (_) { range = null }
    render()
    let target = active && active !== document.body && active.isConnected ? active : null
    if (!target && key) target = document.querySelector('[data-focus="' + CSS.escape(key) + '"]')
    if (!target || target === document.activeElement) return
    target.focus()
    if (range) try { target.setSelectionRange(range[0], range[1]) } catch (_) { /* not a text input */ }
  }

  // Only the newest response of a kind of request is applied; an older one arriving late is dropped.
  function latest () {
    let seq = 0
    return async function (method, path, body) {
      const mine = ++seq
      const data = await api(method, path, body)
      return mine === seq ? data : null
    }
  }

  // Background refresh for a panel: every 3 s while something runs, every 30 s otherwise (a scheduled run can
  // start at any time), backing off on errors with one toast per failure streak. Hidden panels are skipped.
  function poller (panel, refresh, running) {
    const p = { timer: null, errors: 0 }
    p.schedule = function () {
      clearTimeout(p.timer)
      const delay = p.errors ? Math.min(60000, 3000 * Math.pow(2, p.errors)) : running() ? 3000 : 30000
      p.timer = setTimeout(p.tick, delay)
    }
    p.tick = async function () {
      if (!$(panel).hidden && !document.hidden) {
        try {
          await refresh()
          p.errors = 0
        } catch (e) {
          p.errors += 1
          if (p.errors === 1) toast('自动刷新失败：' + e.message, 'error')
        }
      }
      p.schedule()
    }
    return p
  }

  // Shape of a list without progress counters: when it changes the panel is re-rendered, otherwise only the
  // status lines are updated in place.
  function shape (items) {
    return JSON.stringify(items.map(function (item) { return Object.assign({}, item, { progress: null }) }))
  }

  // ── overview ──
  async function loadOverview () {
    const data = await api('GET', '/overview')
    state.timezone = data.timezone
    const box = $('overview')
    box.innerHTML = ''
    const chip = function (label, value) { return h('span', { class: 'chip' }, label, h('b', null, value)) }
    append(box, [
      chip('服务器', data.servers),
      chip('同步任务', data.sync_tasks),
      chip('实时刷新规则', data.refresh_rules),
      chip('启用的定时任务', data.enabled_jobs),
      chip('运行中', data.running.length),
      chip('时区', data.timezone),
    ])
    const warning = $('load-warning')
    warning.hidden = !data.warning
    warning.textContent = data.warning || ''
  }

  // ── tabs ──
  const loaders = {}
  function showTab (name) {
    document.querySelectorAll('.tab').forEach(function (tab) {
      const active = tab.dataset.tab === name
      tab.classList.toggle('active', active)
      tab.setAttribute('aria-selected', active ? 'true' : 'false')
    })
    document.querySelectorAll('.panel').forEach(function (panel) { panel.hidden = panel.id !== 'panel-' + name })
    if (loaders[name]) loaders[name]().catch(function (e) { toast(e.message, 'error') }).finally(resize)
    resize()
  }

  // ── servers ──
  const getServers = latest()

  function applyServers (data) {
    state.servers = data.servers
    state.timezone = data.timezone
    state.taskLabels = data.task_labels
    state.taskSupport = data.task_support
  }

  loaders.servers = async function () {
    const data = await getServers('GET', '/servers')
    if (!data) return
    applyServers(data)
    renderServers()
    serverPoll.schedule()
  }

  function healthBadge (server) {
    if (server.running && server.running.length) return h('span', { class: 'badge run' }, '运行中')
    const health = server.health
    if (!health) return h('span', { class: 'badge' }, '未测试')
    return h('span', { class: 'badge ' + (health.ok ? 'ok' : 'err'), title: health.message + ' · ' + fmtTime(health.checked_at) },
      health.ok ? '在线' : '异常')
  }

  function authLabel (server) {
    if (server.type !== 'plex' && server.username) return '账号 ' + server.username + (server.password_set ? '' : '（无密码）')
    return server.token_set ? 'API Key / Token' : '未设置凭据'
  }

  function renderServers () {
    if (state.editing && state.editing !== 'new' && !state.servers.some(function (s) { return s.id === state.editing })) {
      state.editing = null // deleted meanwhile
    }
    if (!state.editing) delete state.forms.server
    keepFocus(function () {
      const list = $('server-list')
      list.innerHTML = ''
      if (!state.servers.length && state.editing !== 'new') {
        append(list, h('div', { class: 'empty' }, '还没有服务器，点击「添加服务器」开始，或在「环境与迁移」导入原版配置。'))
      }
      state.servers.forEach(function (server) {
        append(list, state.editing === server.id
          ? heldForm('server', server.id, function () { return serverForm(server) })
          : serverCard(server))
      })
      const slot = $('server-form-slot')
      slot.innerHTML = ''
      if (state.editing === 'new') append(slot, heldForm('server', 'new', function () { return serverForm(null) }))
    })
    resize()
  }

  function serverCard (server) {
    const status = h('p', { class: 'status' })
    const card = h('section', { class: 'card' },
      h('div', { class: 'card-head' },
        h('div', null,
          h('div', { class: 'card-title' }, h('h2', null, server.name),
            h('span', { class: 'badge ' + server.type }, TYPE_LABELS[server.type]), healthBadge(server)),
          h('div', { class: 'card-meta' }, server.url + ' · ' + authLabel(server) +
            (server.health && !server.health.ok ? ' · ' + server.health.message : ''))),
        h('div', { class: 'server-actions' },
          h('button', { class: 'btn btn-secondary btn-small', type: 'button', onclick: function (e) { testSaved(server, e.target, status) } }, '测试'),
          h('button', { class: 'btn btn-secondary btn-small', type: 'button', onclick: function (e) { toggleLibraries(server, e.target) } },
            state.libs[server.id] ? '收起媒体库' : '媒体库'),
          h('button', { class: 'btn btn-secondary btn-small', type: 'button', onclick: function () { state.editing = server.id; renderServers() } }, '编辑'),
          h('button', { class: 'btn btn-danger btn-small', type: 'button', onclick: function (e) { removeServer(server, e.target) } }, '删除'))),
      h('div', { class: 'card-body' },
        status,
        librariesView(server),
        tasksView(server)))
    return card
  }

  // ── tasks ──
  // A draft remembers the saved settings it was copied from. An untouched draft follows the server when those
  // change elsewhere (type change, import); an edited one is kept and flagged as stale instead.
  function draftFor (server) {
    const saved = JSON.stringify(server.tasks)
    const draft = state.drafts[server.id]
    if (!draft || (draft.base !== saved && JSON.stringify(draft.data) === draft.base)) {
      state.drafts[server.id] = { base: saved, data: JSON.parse(saved) }
    }
    return state.drafts[server.id].data
  }

  function isDirty (server) {
    const draft = state.drafts[server.id]
    return !!draft && JSON.stringify(draft.data) !== draft.base
  }

  function isStale (server) {
    return isDirty(server) && state.drafts[server.id].base !== JSON.stringify(server.tasks)
  }

  function tasksHeading (server) {
    return '定时任务' + (isDirty(server) ? '（未保存）' : '')
  }

  function refreshDirty (server) {
    const el = document.querySelector('[data-dirty="' + CSS.escape(server.id) + '"]')
    if (el) el.textContent = tasksHeading(server)
  }

  function taskTypes (server) {
    return Object.keys(state.taskLabels).filter(function (t) { return (state.taskSupport[t] || []).indexOf(server.type) >= 0 })
  }

  function scanLabel (server, key) {
    const id = key.split(':')[3]
    const lib = id && server.tasks.scantask.libraries[id]
    return id ? '「' + (lib && lib.name ? lib.name : id) + '」' : ''
  }

  function statusText (server, key) {
    if (server.running.indexOf(key) >= 0) {
      const p = server.progress[key]
      return { text: '运行中' + (p && p.total ? ' ' + p.done + '/' + p.total : '…'), kind: 'run' }
    }
    const st = server.task_state[key]
    if (!st) return { text: '尚未运行', kind: '' }
    const parts = ['上次' + (TRIGGER_LABELS[st.trigger] || '') + '运行' + (RUN_LABELS[st.status] || st.status),
      fmtTime(st.finished_at || st.started_at)]
    if (st.duration_ms !== null && st.duration_ms !== undefined) parts.push('耗时 ' + fmtDuration(st.duration_ms))
    if (st.summary) parts.push(st.summary)
    if (st.error) parts.push(st.error)
    return { text: parts.join(' · '), kind: RUN_KINDS[st.status] || '' }
  }

  function statusLine (server, key) {
    const s = statusText(server, key)
    return h('p', { class: 'task-status ' + s.kind, 'data-status-key': key }, s.text)
  }

  function nextText (server, key, enabled) {
    if (!enabled) return '未启用'
    const next = server.next_runs[key]
    return next ? '下次 ' + fmtTime(next) : '保存后生效'
  }

  function cronField (server, key, holder, enabled, saved) {
    const hint = h('span', { class: 'muted' }, nextText(server, key, enabled))
    const preview = latest()
    let timer = null
    const check = async function () {
      try {
        const r = await preview('POST', '/cron/preview', { crontab: holder.crontab })
        if (!r) return
        hint.className = r.ok ? 'muted' : 'lvl-ERROR'
        hint.textContent = r.ok ? '保存后下次 ' + fmtIso(r.next[0]) : r.message
      } catch (err) { hint.textContent = err.message }
      resize()
    }
    const input = h('input', {
      type: 'text', value: holder.crontab, spellcheck: 'false', 'aria-label': 'Cron', placeholder: '0 6 * * *',
      'data-focus': 'cron:' + key,
      oninput: function (e) {
        holder.crontab = e.target.value
        refreshDirty(server)
        clearTimeout(timer)
        timer = setTimeout(check, 400)
      },
    })
    if (holder.crontab !== saved) check() // re-rendered while edited: show the edited cron's preview again
    return [input, hint]
  }

  function runButton (server, type, key, libraryId) {
    const running = server.running.indexOf(key) >= 0
    return h('button', {
      class: 'btn btn-small ' + (running ? 'btn-danger' : 'btn-secondary'), type: 'button', 'data-run-key': key,
      onclick: function (e) { running ? cancelTask(server, type, libraryId, e.target) : runTask(server, type, libraryId, e.target) },
    }, running ? '取消' : (libraryId ? '立即扫描' : '立即运行'))
  }

  async function runTask (server, type, libraryId, button) {
    if (isDirty(server)) { toast('有未保存的任务设置，请先保存', 'warning'); return }
    await busy(button, async function () {
      try {
        await api('POST', '/servers/' + server.id + '/tasks/' + type + '/run', libraryId ? { library_id: libraryId } : {})
        toast('已开始运行', 'success')
        await loaders.servers()
        await loadOverview() // after the list: a run that already ended must not stay counted
      } catch (e) { toast(e.message, 'error') }
    })
  }

  async function cancelTask (server, type, libraryId, button) {
    const what = libraryId ? scanLabel(server, 'server:' + server.id + ':scantask:' + libraryId) + '的扫描' : '「' + state.taskLabels[type] + '」'
    if (!confirm('取消正在运行的' + what + '？已经完成的修改不会回滚。')) return
    await busy(button, async function () {
      try {
        const r = await api('POST', '/servers/' + server.id + '/tasks/' + type + '/cancel', libraryId ? { library_id: libraryId } : {})
        toast(r.cancelled ? '已取消' : '任务已经结束，无需取消', r.cancelled ? 'success' : 'info')
        await loaders.servers()
        await loadOverview()
      } catch (e) { toast(e.message, 'error') }
    })
  }

  function tasksView (server) {
    const types = taskTypes(server)
    const draft = draftFor(server)
    const open = !!state.openTasks[server.id]
    const enabled = types.filter(function (t) { return draft[t].enabled }).map(function (t) { return state.taskLabels[t] })
    const head = h('div', { class: 'subsection-head' },
      h('h3', { 'data-dirty': server.id }, tasksHeading(server)),
      h('button', {
        class: 'btn btn-secondary btn-small', type: 'button', 'aria-expanded': open ? 'true' : 'false',
        onclick: function () { state.openTasks[server.id] = !open; renderServers() },
      }, open ? '收起' : '展开设置'))
    const summary = h('p', { class: 'muted' }, (enabled.length ? '已启用：' + enabled.join('、') : '未启用任何任务') +
      (server.running.length ? ' · 运行中 ' + server.running.length + ' 个' : ''))
    if (!open) return h('div', { class: 'subsection' }, head, summary)
    const status = h('p', { class: 'status', role: 'status' })
    const save = h('button', { class: 'btn btn-primary btn-small', type: 'button', onclick: function (e) { saveTasks(server, e.target, status) } }, '保存任务设置')
    const reset = h('button', { class: 'btn btn-secondary btn-small', type: 'button', onclick: function () { delete state.drafts[server.id]; renderServers() } }, '放弃修改')
    return h('div', { class: 'subsection' }, head,
      h('p', { class: 'field-hint' }, '时间按 DriveCat 主机时区（' + state.timezone + '）。Cron 为 5 段：分 时 日 月 星期，星期 0 = 周一、6 = 周日。'),
      isStale(server) ? h('p', { class: 'status warn' }, '这台服务器的任务设置已在别处更新（例如导入或更换类型）。保存会用本页的修改覆盖；点「放弃修改」可查看最新设置。') : null,
      types.map(function (type) { return taskRow(server, type, draft) }),
      h('div', { class: 'row-actions' }, save, reset, status))
  }

  function taskRow (server, type, draft) {
    const cfg = draft[type]
    const key = 'server:' + server.id + ':' + type
    const toggle = h('input', { type: 'checkbox', checked: cfg.enabled, onchange: function (e) { cfg.enabled = e.target.checked; renderServers() } })
    const row = [h('div', { class: 'task-head' }, h('label', { class: 'check' }, toggle, state.taskLabels[type]),
      type === 'scantask' ? null : runButton(server, type, key)),
    h('p', { class: 'field-hint' }, TASK_HINTS[type])]
    if (type === 'scantask') {
      row.push(scanView(server, cfg))
    } else {
      row.push(h('div', { class: 'task-controls' }, cronField(server, key, cfg, cfg.enabled, server.tasks[type].crontab)))
      if (type === 'titletask') {
        row.push(h('div', { class: 'switches' }, Object.keys(TITLE_SWITCHES).map(function (k) {
          return h('label', { class: 'check' }, h('input', { type: 'checkbox', checked: cfg[k], onchange: function (e) { cfg[k] = e.target.checked; refreshDirty(server) } }), TITLE_SWITCHES[k])
        })))
      }
      row.push(statusLine(server, key))
    }
    return h('div', { class: 'task-row' }, row)
  }

  function scanView (server, cfg) {
    const ids = Object.keys(cfg.libraries)
    const items = ids.map(function (id) {
      const lib = cfg.libraries[id]
      const key = 'server:' + server.id + ':scantask:' + id
      const saved = server.tasks.scantask.libraries[id]
      return h('div', { class: 'scan-lib' },
        h('span', { class: 'name' }, lib.name || id),
        cronField(server, key, lib, cfg.enabled, saved ? saved.crontab : undefined),
        h('span', { class: 'scan-actions' },
          server.tasks.scantask.libraries[id] ? runButton(server, 'scantask', key, id) : h('span', { class: 'muted' }, '保存后可扫描'),
          h('button', { class: 'btn-link', type: 'button', onclick: function () { delete cfg.libraries[id]; renderServers() } }, '移除')),
        statusLine(server, key))
    })
    return h('div', null,
      items.length ? items : h('p', { class: 'muted' }, '还没有选择媒体库'),
      libraryPicker(server, cfg))
  }

  function libraryPicker (server, cfg) {
    const picker = state.picker[server.id]
    if (!picker) {
      return h('div', { class: 'row-actions' }, h('button', {
        class: 'btn btn-secondary btn-small', type: 'button',
        onclick: async function (e) {
          await busy(e.target, async function () {
            try {
              const data = await api('GET', '/servers/' + server.id + '/libraries')
              state.picker[server.id] = { items: data.libraries }
            } catch (err) { state.picker[server.id] = { items: [], error: err.message } }
          })
          renderServers()
        },
      }, '添加媒体库'))
    }
    if (picker.error) return h('p', { class: 'status err' }, picker.error)
    const free = picker.items.filter(function (lib) { return !cfg.libraries[lib.id] })
    if (!free.length) return h('p', { class: 'muted' }, '所有媒体库都已添加')
    const select = h('select', { 'aria-label': '媒体库' }, free.map(function (lib) { return h('option', { value: lib.id }, lib.name + '（' + lib.type + '）') }))
    return h('div', { class: 'lib-picker' }, select,
      h('button', {
        class: 'btn btn-secondary btn-small', type: 'button',
        onclick: function () {
          const lib = free.find(function (l) { return l.id === select.value })
          cfg.libraries[lib.id] = { name: lib.name, crontab: '0 6 * * *' }
          renderServers()
        },
      }, '添加'),
      h('button', { class: 'btn-link', type: 'button', onclick: function () { delete state.picker[server.id]; renderServers() } }, '完成'))
  }

  async function saveTasks (server, button, status) {
    if (isStale(server) && !confirm('这台服务器的任务设置已在别处更新，保存会用本页的修改覆盖。继续？')) return
    setStatus(status, '保存中…')
    await busy(button, async function () {
      try {
        const draft = state.drafts[server.id]
        await api('PUT', '/servers/' + server.id + '/tasks', { tasks: draft ? draft.data : server.tasks })
        delete state.drafts[server.id]
        toast('任务设置已保存', 'success')
        await Promise.all([loaders.servers(), loadOverview()])
      } catch (e) {
        setStatus(status, e.message, 'err')
        toast('保存失败：' + e.message, 'error') // the status line may have been re-rendered away
      }
    })
  }

  const serverPoll = poller('panel-servers', async function () {
    const data = await getServers('GET', '/servers')
    if (!data) return
    const before = shape(state.servers)
    applyServers(data)
    if (shape(state.servers) !== before) {
      renderServers()
      loadOverview().catch(function () {})
    } else {
      updateStatuses()
    }
  }, function () { return state.servers.some(function (s) { return s.running.length }) })

  function updateStatuses () {
    document.querySelectorAll('[data-status-key]').forEach(function (el) {
      const key = el.dataset.statusKey
      const server = state.servers.find(function (s) { return key.indexOf('server:' + s.id + ':') === 0 })
      if (!server) return
      const s = statusText(server, key)
      el.textContent = s.text
      el.className = 'task-status ' + s.kind
    })
  }

  function librariesView (server) {
    const libs = state.libs[server.id]
    if (!libs) return null
    if (libs.error) return h('p', { class: 'status err' }, libs.error)
    if (!libs.items.length) return h('p', { class: 'muted' }, '没有媒体库')
    return h('ul', { class: 'lib-list' }, libs.items.map(function (lib) {
      return h('li', null, h('span', null, lib.name), h('span', { class: 'muted' }, lib.type + ' · ID ' + lib.id))
    }))
  }

  async function fetchLibraries (server) {
    try {
      const data = await api('GET', '/servers/' + server.id + '/libraries')
      state.libs[server.id] = { items: data.libraries }
    } catch (e) {
      state.libs[server.id] = { items: [], error: e.message }
    }
    return state.libs[server.id]
  }

  async function toggleLibraries (server, button) {
    if (state.libs[server.id]) {
      delete state.libs[server.id]
      renderServers()
      return
    }
    await busy(button, function () { return fetchLibraries(server) })
    await loaders.servers()
  }

  async function testSaved (server, button, status) {
    setStatus(status, '测试中…')
    await busy(button, async function () {
      try {
        const result = await api('POST', '/servers/test', { server_id: server.id })
        if (result.ok) setStatus(status, '连接正常：' + result.name + ' ' + result.version + '，' + result.libraries + ' 个媒体库', 'ok')
        else setStatus(status, result.message, 'err')
        const data = await getServers('GET', '/servers')
        if (!data) return
        applyServers(data)
        const keep = status.textContent
        const kind = status.className
        renderServers()
        // keep the message visible after re-render
        const card = Array.from(document.querySelectorAll('#server-list .card')).find(function (c) { return c.querySelector('h2') && c.querySelector('h2').textContent === server.name })
        if (card) { const s = card.querySelector('.status'); s.textContent = keep; s.className = kind }
      } catch (e) { setStatus(status, e.message, 'err') }
    })
  }

  async function removeServer (server, button) {
    if (!confirm('删除服务器「' + server.name + '」？它的任务配置和状态也会一起删除。')) return
    await busy(button, async function () {
      try {
        await api('DELETE', '/servers/' + server.id)
        toast('已删除', 'success')
        ;[state.libs, state.drafts, state.openTasks, state.picker].forEach(function (map) { delete map[server.id] })
        await Promise.all([loaders.servers(), loadOverview()])
      } catch (e) { toast(e.message, 'error') }
    })
  }

  function serverForm (server) {
    const editing = !!server
    const f = {}
    const status = h('p', { class: 'status', role: 'status' })
    f.name = h('input', { type: 'text', value: editing ? server.name : '', maxlength: 50, placeholder: '如 家里的 Emby' })
    f.type = h('select', null,
      ['emby', 'jellyfin', 'plex'].map(function (t) { return h('option', { value: t, selected: editing ? server.type === t : t === 'emby' }, TYPE_LABELS[t]) }))
    f.url = h('input', { type: 'url', value: editing ? server.url : '', placeholder: 'http://192.168.1.10:8096', spellcheck: 'false' })
    f.token = h('input', { type: 'password', autocomplete: 'off', placeholder: editing && server.token_set ? '已保存，留空保持不变' : '' })
    f.clearToken = h('input', { type: 'checkbox' })
    f.username = h('input', { type: 'text', value: editing ? server.username : '', autocomplete: 'off', spellcheck: 'false' })
    f.password = h('input', { type: 'password', autocomplete: 'new-password', placeholder: editing && server.password_set ? '已保存，留空保持不变' : '' })
    f.clearPassword = h('input', { type: 'checkbox' })
    f.timeout = h('input', { type: 'number', min: 1, max: 60, value: editing ? server.timeout_seconds : 10 })
    const tokenLabel = h('label', null, 'API Key')
    const tokenHint = h('p', { class: 'field-hint' })
    const loginGroup = h('div', { class: 'form-grid' },
      h('div', { class: 'control-group' }, h('label', null, '用户名'), f.username,
        h('p', { class: 'field-hint' }, '填写用户名即使用账号登录（观看同步必须）；没有密码的用户可留空密码。')),
      h('div', { class: 'control-group' }, h('label', null, '密码'), f.password,
        editing && server.password_set ? h('label', { class: 'check' }, f.clearPassword, '清除已保存的密码') : null))

    function syncType () {
      const plex = f.type.value === 'plex'
      loginGroup.hidden = plex
      tokenLabel.textContent = plex ? 'Plex Token' : 'API Key'
      tokenHint.textContent = plex ? 'Plex 只支持 Token。' : '管理员 API Key。填写了用户名时以账号登录为准。'
      f.url.placeholder = plex ? 'http://192.168.1.10:32400' : 'http://192.168.1.10:8096'
      resize()
    }
    f.type.addEventListener('change', syncType)

    function body () {
      const data = {
        name: f.name.value.trim(), type: f.type.value, url: f.url.value.trim(),
        token: f.token.value.trim() || null, clear_token: f.clearToken.checked,
        timeout_seconds: Number(f.timeout.value) || 10,
      }
      if (f.type.value !== 'plex') {
        data.username = f.username.value.trim()
        data.password = f.password.value || null
        data.clear_password = f.clearPassword.checked
      }
      if (editing) data.server_id = server.id
      return data
    }

    const form = h('form', { class: 'card', novalidate: true },
      h('div', { class: 'card-head' }, h('h2', null, editing ? '编辑服务器：' + server.name : '添加服务器')),
      h('div', { class: 'card-body' },
        h('div', { class: 'form-grid' },
          h('div', { class: 'control-group' }, h('label', null, '名称'), f.name),
          h('div', { class: 'control-group' }, h('label', null, '类型'), f.type,
            editing ? h('p', { class: 'field-hint' }, '更改类型会重置该服务器的任务配置，并需要重新填写凭据。') : null)),
        h('div', { class: 'control-group' }, h('label', null, '地址'), f.url,
          h('p', { class: 'field-hint' }, '填写 DriveCat 能访问到的地址。Emby 会自动补 /emby。修改地址后需重新填写 Token / 密码。')),
        h('div', { class: 'form-grid' },
          h('div', { class: 'control-group' }, tokenLabel, f.token, tokenHint,
            editing && server.token_set ? h('label', { class: 'check' }, f.clearToken, '清除已保存的 Token') : null),
          h('div', { class: 'control-group' }, h('label', null, '请求超时（秒）'), f.timeout)),
        loginGroup),
      h('div', { class: 'card-foot' },
        status,
        h('button', { class: 'btn btn-secondary', type: 'button', onclick: function () { state.editing = null; renderServers() } }, '取消'),
        h('button', {
          class: 'btn btn-secondary', type: 'button',
          onclick: function (e) {
            setStatus(status, '测试中…')
            busy(e.target, async function () {
              try {
                const r = await api('POST', '/servers/test', body())
                if (r.ok) setStatus(status, '连接正常：' + r.name + ' ' + r.version + '，' + r.libraries + ' 个媒体库' + (r.login ? '（账号登录）' : ''), 'ok')
                else setStatus(status, r.message, 'err')
              } catch (err) { setStatus(status, err.message, 'err') }
            })
          },
        }, '测试连接'),
        h('button', { class: 'btn btn-primary', type: 'submit' }, '保存')))
    form.addEventListener('submit', function (e) {
      e.preventDefault()
      const button = form.querySelector('button[type=submit]')
      setStatus(status, '保存中…')
      busy(button, async function () {
        const data = body()
        delete data.server_id
        try {
          if (editing) await api('PUT', '/servers/' + server.id, data)
          else await api('POST', '/servers', data)
        } catch (err) { setStatus(status, err.message, 'err'); return }
        if (editing && data.type !== server.type) delete state.drafts[server.id] // its task settings were reset
        state.editing = null
        renderServers() // close the form now: a background poll may supersede the reload below
        toast('已保存', 'success')
        await Promise.all([loaders.servers(), loadOverview()]).catch(function (err) { toast(err.message, 'error') })
      })
    })
    syncType()
    return form
  }

  // ── watch sync ──
  const getSync = latest()

  function applySync (data) {
    state.sync.tasks = data.tasks
    state.sync.servers = data.servers
    state.sync.loaded = true
  }

  loaders.sync = async function () {
    const data = await getSync('GET', '/sync-tasks')
    if (!data) return
    applySync(data)
    renderSync()
    syncPoll.schedule()
  }

  function renderSync () {
    if (state.sync.editing && state.sync.editing !== 'new' && !state.sync.tasks.some(function (t) { return t.id === state.sync.editing })) {
      state.sync.editing = null // deleted meanwhile
    }
    if (!state.sync.editing) delete state.forms.sync
    keepFocus(function () {
      const list = $('sync-list')
      list.innerHTML = ''
      const editing = state.sync.editing
      if (!state.sync.tasks.length && editing !== 'new') {
        append(list, h('div', { class: 'empty' }, state.sync.servers.length < 2
          ? '观看同步需要至少两台 Plex / Emby 服务器，请先在「服务器与任务」中添加。'
          : '还没有同步任务，点击「新建同步任务」开始。'))
      }
      state.sync.tasks.forEach(function (task) {
        append(list, editing === task.id ? heldForm('sync', task.id, function () { return syncForm(task) }) : syncCard(task))
      })
      const slot = $('sync-form-slot')
      slot.innerHTML = ''
      if (editing === 'new') append(slot, heldForm('sync', 'new', function () { return syncForm(null) }))
    })
    resize()
  }

  // The editor starts from fresh data, so e.g. a full sync that finished meanwhile is not re-armed.
  async function editSync (task, button) {
    await busy(button, async function () {
      try { await loaders.sync() } catch (e) { toast(e.message, 'error'); return }
      if (!state.sync.tasks.some(function (t) { return t.id === task.id })) return
      state.sync.editing = task.id
      renderSync()
    })
  }

  function syncStatus (task) {
    if (task.running) {
      const p = task.progress
      return { text: '同步中' + (p && p.total ? ' ' + p.done + '/' + p.total : '…'), kind: 'run' }
    }
    const st = task.state
    if (!st) return { text: '尚未运行', kind: '' }
    const parts = ['上次' + (TRIGGER_LABELS[st.trigger] || '') + '同步' + (RUN_LABELS[st.status] || st.status),
      fmtTime(st.finished_at || st.started_at)]
    if (st.duration_ms !== null && st.duration_ms !== undefined) parts.push('耗时 ' + fmtDuration(st.duration_ms))
    if (st.summary) parts.push(st.summary)
    if (st.error) parts.push(st.error)
    return { text: parts.join(' · '), kind: RUN_KINDS[st.status] || '' }
  }

  function syncCard (task) {
    const status = syncStatus(task)
    const servers = task.servers.map(function (s) {
      return h('span', { class: 'sync-server' }, h('span', { class: 'badge ' + s.type }, TYPE_LABELS[s.type] || '?'), ' ', s.name)
    })
    const facts = [task.enabled ? '每 ' + task.interval_minutes + ' 分钟增量同步' : '未启用定时同步']
    if (task.enabled && task.next_run && !task.running) facts.push('下次 ' + fmtTime(task.next_run))
    facts.push(task.watermark_at ? '同步起点更新于 ' + fmtTime(task.watermark_at) : '尚未记录同步起点')
    const button = function (label, cls, handler) {
      return h('button', { class: 'btn btn-small ' + cls, type: 'button', onclick: function (e) { handler(task, e.target) } }, label)
    }
    return h('section', { class: 'card' },
      h('div', { class: 'card-head' },
        h('div', null,
          h('div', { class: 'card-title' }, h('h2', null, task.name),
            h('span', { class: 'badge ' + (task.enabled ? 'ok' : '') }, task.enabled ? '已启用' : '未启用'),
            task.is_first ? h('span', { class: 'badge warn', title: '下次运行先做一次全量同步' }, '待全量') : null,
            task.running ? h('span', { class: 'badge run' }, '同步中') : null),
          h('div', { class: 'card-meta sync-pair' }, servers[0], h('span', { 'aria-hidden': 'true' }, ' ⇄ '), servers[1])),
        h('div', { class: 'server-actions' },
          task.running
            ? button('取消', 'btn-danger', cancelSync)
            : [button('立即同步', 'btn-secondary', function (t, b) { runSync(t, b, false) }),
                button('全量同步', 'btn-secondary', function (t, b) { runSync(t, b, true) })],
          button('编辑', 'btn-secondary', editSync),
          button('删除', 'btn-danger', removeSync))),
      h('div', { class: 'card-body' },
        task.problems.map(function (p) { return h('p', { class: 'status err' }, p) }),
        h('p', { class: 'muted' }, facts.join(' · ')),
        h('p', { class: 'task-status ' + status.kind, 'data-sync-status': task.id }, status.text)))
  }

  async function runSync (task, button, full) {
    if (full && !confirm('全量同步会逐一比对两台服务器上的全部电影和剧集，片库较大时需要较长时间。继续？')) return
    await busy(button, async function () {
      try {
        await api('POST', '/sync-tasks/' + task.id + '/run', { full: full })
        toast(full ? '已开始全量同步' : '已开始同步', 'success')
        await loaders.sync()
        await loadOverview()
      } catch (e) { toast(e.message, 'error') }
    })
  }

  async function cancelSync (task, button) {
    if (!confirm('取消同步「' + task.name + '」？已经写入的改动不会回滚，同步起点不前移。')) return
    await busy(button, async function () {
      try {
        const r = await api('POST', '/sync-tasks/' + task.id + '/cancel')
        toast(r.cancelled ? '已取消' : '同步已经结束，无需取消', r.cancelled ? 'success' : 'info')
        await loaders.sync()
        await loadOverview()
      } catch (e) { toast(e.message, 'error') }
    })
  }

  async function removeSync (task, button) {
    if (!confirm('删除同步任务「' + task.name + '」？它的同步起点记录也会一起删除。')) return
    await busy(button, async function () {
      try {
        await api('DELETE', '/sync-tasks/' + task.id)
        toast('已删除', 'success')
        await Promise.all([loaders.sync(), loadOverview()])
      } catch (e) { toast(e.message, 'error') }
    })
  }

  function serverOption (server, selected) {
    let note = ''
    if (server.type === 'jellyfin') note = '（Jellyfin 暂不支持观看同步）'
    else if (!server.sync_ok) note = '（需填写用户名，以账号登录）'
    return h('option', { value: server.id, selected: selected, disabled: !server.sync_ok && !selected }, server.name + ' · ' + TYPE_LABELS[server.type] + note)
  }

  function syncForm (task) {
    const editing = !!task
    const status = h('p', { class: 'status', role: 'status' })
    const servers = state.sync.servers
    const usable = servers.filter(function (s) { return s.sync_ok })
    const pick = function (index) {
      if (editing) return task.server_ids[index]
      return usable[index] ? usable[index].id : ''
    }
    const f = {
      name: h('input', { type: 'text', value: editing ? task.name : '', maxlength: 50, placeholder: '如 Plex 与 Emby' }),
      a: h('select', { 'aria-label': '服务器 1' }, servers.map(function (s) { return serverOption(s, s.id === pick(0)) })),
      b: h('select', { 'aria-label': '服务器 2' }, servers.map(function (s) { return serverOption(s, s.id === pick(1)) })),
      interval: h('input', { type: 'number', min: 1, max: 60, step: 1, value: editing ? task.interval_minutes : 1, inputmode: 'numeric' }),
      enabled: h('input', { type: 'checkbox', checked: editing ? task.enabled : true }),
      first: h('input', { type: 'checkbox', checked: editing ? task.is_first : true }),
    }
    const form = h('form', { class: 'card', novalidate: true },
      h('div', { class: 'card-head' }, h('h2', null, editing ? '编辑同步任务：' + task.name : '新建同步任务')),
      h('div', { class: 'card-body' },
        h('div', { class: 'form-grid' },
          h('div', { class: 'control-group' }, h('label', null, '名称'), f.name),
          h('div', { class: 'control-group' }, h('label', null, '同步间隔（分钟）'), f.interval,
            h('p', { class: 'field-hint' }, '1–60 分钟。每次只处理两边新增的观看记录。'))),
        h('div', { class: 'form-grid' },
          h('div', { class: 'control-group' }, h('label', null, '服务器 1'), f.a),
          h('div', { class: 'control-group' }, h('label', null, '服务器 2'), f.b)),
        h('p', { class: 'field-hint' }, '支持 Plex ↔ Emby、Emby ↔ Emby、Plex ↔ Plex。Emby 需以账号登录（观看记录按用户保存）；Plex 同步 Token 所属账号。' +
          (editing ? '更换服务器后同步起点会重新记录。' : '')),
        h('label', { class: 'check' }, f.enabled, '启用定时同步'),
        h('label', { class: 'check' }, f.first, '下次运行先做一次全量同步（已看优先、进度长者优先，不会取消已看）')),
      h('div', { class: 'card-foot' },
        status,
        h('button', { class: 'btn btn-secondary', type: 'button', onclick: function () { state.sync.editing = null; renderSync() } }, '取消'),
        h('button', { class: 'btn btn-primary', type: 'submit' }, '保存')))
    form.addEventListener('submit', function (e) {
      e.preventDefault()
      setStatus(status, '保存中…')
      busy(form.querySelector('button[type=submit]'), async function () {
        const body = {
          name: f.name.value.trim(), server_ids: [f.a.value, f.b.value],
          interval_minutes: Number(f.interval.value) || 1, enabled: f.enabled.checked,
        }
        // only when toggled: a full sync that ran while the form was open must not be re-armed
        if (!editing || f.first.checked !== task.is_first) body.is_first = f.first.checked
        try {
          if (editing) await api('PUT', '/sync-tasks/' + task.id, body)
          else await api('POST', '/sync-tasks', body)
        } catch (err) { setStatus(status, err.message, 'err'); return }
        state.sync.editing = null
        renderSync() // close the form now: a background poll may supersede the reload below
        toast('已保存', 'success')
        await Promise.all([loaders.sync(), loadOverview()]).catch(function (err) { toast(err.message, 'error') })
      })
    })
    return form
  }

  const syncPoll = poller('panel-sync', async function () {
    const data = await getSync('GET', '/sync-tasks')
    if (!data) return
    const before = shape(state.sync.tasks) + JSON.stringify(state.sync.servers)
    applySync(data)
    if (shape(state.sync.tasks) + JSON.stringify(state.sync.servers) !== before) {
      renderSync()
      loadOverview().catch(function () {})
      return
    }
    document.querySelectorAll('[data-sync-status]').forEach(function (el) {
      const task = state.sync.tasks.find(function (t) { return t.id === el.dataset.syncStatus })
      if (!task) return
      const s = syncStatus(task)
      el.textContent = s.text
      el.className = 'task-status ' + s.kind
    })
  }, function () { return state.sync.tasks.some(function (t) { return t.running }) })

  // ── 实时刷新 ──
  const getRefresh = latest()
  const PHASE_LABELS = { first: '刷新', second: '补刷' }

  function applyRefresh (data) {
    const r = state.refresh
    r.rules = data.rules
    r.drives = data.drives
    r.servers = data.servers
    r.queue = data.queue
    r.hooks = data.hooks
    r.loaded = true
  }

  loaders.refresh = async function () {
    const data = await getRefresh('GET', '/refresh')
    if (!data) return
    applyRefresh(data)
    renderRefresh()
    refreshPoll.schedule()
  }

  function renderRefresh () {
    const r = state.refresh
    if (r.editing && r.editing !== 'new' && !r.rules.some(function (x) { return x.id === r.editing })) r.editing = null
    if (!r.editing) delete state.forms.rule
    const warnings = $('refresh-warnings')
    warnings.innerHTML = ''
    if (!r.hooks) append(warnings, h('p', { class: 'banner err' }, '宿主没有提供上传 / 转存事件，实时刷新不会触发。'))
    if (r.drives === null) append(warnings, h('p', { class: 'banner err' }, '无法读取网盘列表（插件需要「读取网盘列表」权限），请更新或重新安装插件。'))
    keepFocus(function () {
      const list = $('rule-list')
      list.innerHTML = ''
      if (!r.rules.length && r.editing !== 'new') {
        append(list, h('div', { class: 'empty' }, r.servers.length
          ? '还没有规则。添加规则，把网盘目录对应到媒体服务器上看到的路径。'
          : '请先在「服务器与任务」中添加媒体服务器。'))
      }
      r.rules.forEach(function (rule) {
        append(list, r.editing === rule.id ? heldForm('rule', rule.id, function () { return ruleForm(rule) }) : ruleCard(rule))
      })
      const slot = $('rule-form-slot')
      slot.innerHTML = ''
      if (r.editing === 'new') append(slot, heldForm('rule', 'new', function () { return ruleForm(null) }))
    })
    renderQueue()
  }

  function ruleCard (rule) {
    const button = function (label, cls, handler) {
      return h('button', { class: 'btn btn-small ' + cls, type: 'button', onclick: function (e) { handler(rule, e.target) } }, label)
    }
    return h('section', { class: 'card' },
      h('div', { class: 'card-head' },
        h('div', null,
          h('div', { class: 'card-title' },
            h('h2', null, rule.drive_name, ' → ', rule.server_name),
            h('span', { class: 'badge ' + (rule.enabled ? 'ok' : '') }, rule.enabled ? '已启用' : '未启用'),
            rule.drive_missing ? h('span', { class: 'badge err' }, '网盘不存在') : null),
          h('div', { class: 'card-meta' },
            h('span', { class: 'rule-path' }, rule.drive_path), h('span', { class: 'rule-arrow', 'aria-hidden': 'true' }, '→'),
            h('span', { class: 'rule-path' }, rule.server_path))),
        h('div', { class: 'server-actions' },
          button('测试刷新', 'btn-secondary', testRule),
          button('编辑', 'btn-secondary', function (x) { state.refresh.editing = x.id; renderRefresh() }),
          button('删除', 'btn-danger', removeRule))),
      h('div', { class: 'card-body' },
        h('p', { class: 'muted' }, '文件到达后等待 ' + rule.delay_minutes + ' 分钟刷新，再过 ' + rule.delay_minutes + ' 分钟补刷一次。')))
  }

  async function testRule (rule, button) {
    const path = prompt('让「' + rule.server_name + '」扫描哪个文件夹？可以填规则的服务器路径或其中的子文件夹。\n整个文件夹都会被扫描，文件夹很大时服务器需要一些时间。', rule.server_path)
    if (path === null || !path.trim()) return
    await busy(button, async function () {
      try {
        const r = await api('POST', '/refresh/test', { server_id: rule.server_id, path: path.trim() })
        toast(r.message, r.ok ? 'success' : 'error')
      } catch (e) { toast(e.message, 'error') }
    })
  }

  async function removeRule (rule, button) {
    if (!confirm('删除规则「' + rule.drive_path + ' → ' + rule.server_path + '」？队列中等待的刷新也会一起取消。')) return
    await busy(button, async function () {
      try {
        await api('DELETE', '/refresh/rules/' + rule.id)
        toast('已删除', 'success')
        await Promise.all([loaders.refresh(), loadOverview()])
      } catch (e) { toast(e.message, 'error') }
    })
  }

  function driveOption (drive, selected) {
    return h('option', { value: String(drive.id), selected: selected },
      drive.name + (drive.drive_type ? ' · ' + drive.drive_type : '') + (drive.is_active ? '' : '（已停用）'))
  }

  function ruleForm (rule) {
    const r = state.refresh
    const editing = !!rule
    const status = h('p', { class: 'status', role: 'status' })
    const drives = r.drives || []
    const driveOptions = drives.map(function (d) { return driveOption(d, editing && d.id === rule.drive_id) })
    if (editing && !drives.some(function (d) { return d.id === rule.drive_id })) {
      driveOptions.unshift(h('option', { value: String(rule.drive_id), selected: true }, rule.drive_name + '（不存在）'))
    }
    const f = {
      drive: h('select', { 'aria-label': '网盘', 'data-focus': 'rule-drive', disabled: !driveOptions.length }, driveOptions),
      drivePath: h('input', { type: 'text', value: editing ? rule.drive_path : '', placeholder: '/影视/剧集', spellcheck: 'false', 'data-focus': 'rule-drive-path' }),
      server: h('select', { 'aria-label': '媒体服务器', 'data-focus': 'rule-server' }, r.servers.map(function (s) {
        return h('option', { value: s.id, selected: editing && s.id === rule.server_id }, s.name + ' · ' + TYPE_LABELS[s.type])
      })),
      serverPath: h('input', { type: 'text', value: editing ? rule.server_path : '', placeholder: '/mnt/115/影视/剧集', spellcheck: 'false', 'data-focus': 'rule-server-path' }),
      delay: h('input', { type: 'number', min: 1, max: 60, step: 1, value: editing ? rule.delay_minutes : 5, inputmode: 'numeric', 'data-focus': 'rule-delay' }),
      enabled: h('input', { type: 'checkbox', checked: editing ? rule.enabled : true }),
    }
    const locations = h('div', { class: 'locations' })
    const showLocations = async function () {
      const serverId = f.server.value
      locations.innerHTML = ''
      if (!serverId) return
      append(locations, h('p', { class: 'muted' }, '正在读取媒体库文件夹…'))
      let data
      try { data = await api('GET', '/refresh/locations?server_id=' + encodeURIComponent(serverId)) } catch (e) {
        if (f.server.value !== serverId) return
        locations.innerHTML = ''
        append(locations, h('p', { class: 'status err' }, '读取媒体库文件夹失败：' + e.message))
        resize()
        return
      }
      if (f.server.value !== serverId) return // switched meanwhile
      locations.innerHTML = ''
      if (!data.readable) {
        append(locations, h('p', { class: 'status warn' }, '无法读取媒体库文件夹（需要管理员账号或 API Key）。请手动填写服务器路径，保存时不做校验。'))
      } else if (!data.libraries.length) {
        append(locations, h('p', { class: 'status warn' }, '该服务器没有媒体库。'))
      } else {
        append(locations, [h('p', { class: 'field-hint' }, '媒体库文件夹（点击填入服务器路径，可再补充子目录）：'),
          h('div', { class: 'location-list' }, data.libraries.map(function (lib) {
            return lib.paths.map(function (path) {
              return h('button', { class: 'btn btn-secondary btn-small', type: 'button', title: lib.name,
                onclick: function () { f.serverPath.value = path; f.serverPath.focus() } }, lib.name + '：' + path)
            })
          }))])
      }
      resize()
    }
    f.server.addEventListener('change', showLocations)
    const form = h('form', { class: 'card', novalidate: true },
      h('div', { class: 'card-head' }, h('h2', null, editing ? '编辑实时刷新规则' : '添加实时刷新规则')),
      h('div', { class: 'card-body' },
        h('div', { class: 'form-grid' },
          h('div', { class: 'control-group' }, h('label', null, '网盘'), f.drive),
          h('div', { class: 'control-group' }, h('label', null, '网盘目录'), f.drivePath,
            h('p', { class: 'field-hint' }, '这个目录及其子目录里上传 / 转存完成的文件会触发刷新。'))),
        h('div', { class: 'form-grid' },
          h('div', { class: 'control-group' }, h('label', null, '媒体服务器'), f.server),
          h('div', { class: 'control-group' }, h('label', null, '服务器路径'), f.serverPath,
            h('p', { class: 'field-hint' }, '媒体服务器看到的、与网盘目录对应的路径（挂载路径）。'))),
        locations,
        h('p', { class: 'field-hint' }, '例如网盘目录 /影视/剧集、服务器路径 /mnt/115/影视/剧集：网盘 /影视/剧集/某剧/S01 里有新文件时，刷新服务器上的 /mnt/115/影视/剧集/某剧/S01。同一网盘目录可以对应多台服务器，各加一条规则。'),
        h('div', { class: 'form-grid' },
          h('div', { class: 'control-group' }, h('label', null, '延迟（分钟）'), f.delay,
            h('p', { class: 'field-hint' }, '1–60。第一个文件到达后等这么久再刷新，期间到达的文件一起刷新；之后再等同样时间补刷一次。请大于挂载工具发现新文件所需的时间（如 rclone 的 --dir-cache-time）。'))),
        h('label', { class: 'check' }, f.enabled, '启用')),
      h('div', { class: 'card-foot' },
        status,
        h('button', { class: 'btn btn-secondary', type: 'button', onclick: function () { state.refresh.editing = null; renderRefresh() } }, '取消'),
        h('button', { class: 'btn btn-primary', type: 'submit' }, '保存')))
    form.addEventListener('submit', function (e) {
      e.preventDefault()
      setStatus(status, '保存中…（会连接服务器校验路径）')
      busy(form.querySelector('button[type=submit]'), async function () {
        const body = {
          drive_id: Number(f.drive.value) || null, drive_path: f.drivePath.value.trim(),
          server_id: f.server.value, server_path: f.serverPath.value.trim(),
          delay_minutes: Number(f.delay.value) || 5, enabled: f.enabled.checked,
        }
        let r
        try {
          r = editing ? await api('PUT', '/refresh/rules/' + rule.id, body) : await api('POST', '/refresh/rules', body)
        } catch (err) { setStatus(status, err.message, 'err'); return }
        state.refresh.editing = null
        renderRefresh() // close the form now: a background poll may supersede the reload below
        toast(r.warning ? '已保存。' + r.warning : '已保存', r.warning ? 'warning' : 'success')
        await Promise.all([loaders.refresh(), loadOverview()]).catch(function (err) { toast(err.message, 'error') })
      })
    })
    showLocations()
    return form
  }

  function windowStatus (w) {
    if (w.status === 'failed') return { text: '失败：' + w.error, kind: 'err' }
    if (w.status === 'retry' && !w.attempts) return { text: '已安排重试', kind: '' }
    if (w.status === 'retry') return { text: '第 ' + w.attempts + ' 次失败，' + fmtClock(w.due) + ' 重试：' + w.error, kind: 'warn' }
    return { text: fmtClock(w.due) + (w.phase === 'second' ? ' 补刷' : ' 刷新'), kind: '' }
  }

  function renderQueue () {
    const q = state.refresh.queue
    const box = $('refresh-queue')
    box.innerHTML = ''
    $('queue-count').textContent = q.total ? '共 ' + q.total + ' 项' + (q.total > q.items.length ? '，显示前 ' + q.items.length + ' 项' : '') : ''
    if (!q.items.length) {
      append(box, h('p', { class: 'muted' }, q.inbox ? '有 ' + q.inbox + ' 个新文件待处理（30 秒内）。' : '没有等待中的刷新。'))
      resize()
      return
    }
    append(box, h('table', { class: 'table' },
      h('thead', null, h('tr', null, ['服务器', '文件夹', '文件', '阶段', '状态', ''].map(function (t, i) { return h('th', { class: i === 2 || i === 3 ? 'nowrap' : null }, t) }))),
      h('tbody', null, q.items.map(function (w) {
        const s = windowStatus(w)
        return h('tr', null,
          h('td', null, w.server_name),
          h('td', { class: 'rule-path' }, w.path),
          h('td', { class: 'nowrap', title: w.last_name ? '最近：' + w.last_name : null }, w.files),
          h('td', { class: 'nowrap' }, PHASE_LABELS[w.phase] || w.phase),
          h('td', null, h('span', { class: 'status ' + s.kind }, s.text)),
          h('td', null, h('div', { class: 'row-actions' },
            w.status === 'failed' ? h('button', { class: 'btn btn-secondary btn-small', type: 'button', onclick: function (e) { windowAction(w, 'retry', e.target) } }, '重试') : null,
            h('button', { class: 'btn btn-danger btn-small', type: 'button', onclick: function (e) { windowAction(w, 'cancel', e.target) } }, '取消'))))
      }))))
    resize()
  }

  async function windowAction (w, action, button) {
    if (action === 'cancel' && !confirm('取消刷新 ' + w.path + '？')) return
    await busy(button, async function () {
      try {
        if (action === 'retry') await api('POST', '/refresh/windows/' + w.id + '/retry')
        else await api('DELETE', '/refresh/windows/' + w.id)
        toast(action === 'retry' ? '已安排重试' : '已取消', 'success')
        await loaders.refresh()
      } catch (e) { toast(e.message, 'error'); loaders.refresh().catch(function () {}) }
    })
  }

  // The queue changes with the 30-second host tick; rules only change here or through an import.
  const refreshPoll = poller('panel-refresh', async function () {
    const data = await getRefresh('GET', '/refresh')
    if (!data) return
    const before = JSON.stringify([state.refresh.rules, state.refresh.drives, state.refresh.servers, state.refresh.hooks])
    applyRefresh(data)
    if (JSON.stringify([state.refresh.rules, state.refresh.drives, state.refresh.servers, state.refresh.hooks]) !== before) renderRefresh()
    else renderQueue()
  }, function () { return false })

  // ── env ──
  loaders.env = async function () {
    const data = await api('GET', '/env')
    state.env = data.env
    state.phrases = Object.keys(data.env.custom_phrases).map(function (k) { return [k, data.env.custom_phrases[k]] })
    $('env-tmdb-api').value = ''
    $('env-tmdb-api').placeholder = data.env.tmdb_api_set ? '已保存，留空保持不变' : '未设置'
    $('env-clear-tmdb').checked = false
    $('env-clear-tmdb').parentElement.hidden = !data.env.tmdb_api_set
    $('env-tmdb-base').value = data.env.tmdb_api_base
    $('env-concurrent').value = data.env.concurrent_num
    $('env-log-level').value = data.env.log_level
    $('env-proxy-enabled').checked = data.env.proxy.enabled
    $('env-proxy-http').value = data.env.proxy.http
    renderPhrases()
  }

  function renderPhrases () {
    const list = $('phrase-list')
    list.innerHTML = ''
    if (!state.phrases.length) append(list, h('p', { class: 'muted' }, '没有自定义词条'))
    state.phrases.forEach(function (pair, index) {
      append(list, h('div', { class: 'phrase-row' },
        h('input', { type: 'text', value: pair[0], placeholder: '词，如 九重天', 'aria-label': '词', oninput: function (e) { pair[0] = e.target.value } }),
        h('input', { type: 'text', value: pair[1], placeholder: '首字母，如 jct', 'aria-label': '首字母', oninput: function (e) { pair[1] = e.target.value } }),
        h('button', { class: 'btn-link', type: 'button', onclick: function () { state.phrases.splice(index, 1); renderPhrases() } }, '删除')))
    })
    resize()
  }

  function draftPhrases () {
    const result = {}
    state.phrases.forEach(function (pair) {
      if (pair[0].trim() || pair[1].trim()) result[pair[0].trim()] = pair[1].trim()
    })
    return result
  }

  async function previewPinyin () {
    const out = $('preview-result')
    out.hidden = false
    try {
      const r = await api('POST', '/env/pinyin-preview', {
        title: $('preview-title').value, tmdbid: $('preview-tmdbid').value, custom_phrases: draftPhrases(),
      })
      out.textContent = r.ok
        ? 'Plex 排序（titleSort）：' + r.initials + '\nEmby/Jellyfin 排序名：' + r.sort_name + '\nEmby/Jellyfin OriginalTitle（拼音搜索）：' + r.search_title
        : r.message
    } catch (e) { out.textContent = e.message }
    resize()
  }

  async function saveEnv (event) {
    event.preventDefault()
    const status = $('env-status')
    setStatus(status, '保存中…')
    await busy($('btn-env-save'), async function () {
      try {
        await api('PUT', '/env', {
          tmdb_api: $('env-tmdb-api').value.trim() || null,
          clear_tmdb_api: $('env-clear-tmdb').checked,
          tmdb_api_base: $('env-tmdb-base').value.trim(),
          concurrent_num: Number($('env-concurrent').value),
          log_level: $('env-log-level').value,
          proxy: { enabled: $('env-proxy-enabled').checked, http: $('env-proxy-http').value.trim() },
          custom_phrases: draftPhrases(),
        })
        setStatus(status, '已保存', 'ok')
        await loaders.env()
      } catch (e) { setStatus(status, e.message, 'err') }
    })
  }

  // ── import ──
  async function importPreview () {
    const status = $('import-status')
    setStatus(status, '解析中…（会尝试连接旧格式中的服务器以匹配媒体库）')
    $('import-preview').innerHTML = ''
    await busy($('btn-import-preview'), async function () {
      try {
        state.importPreview = await api('POST', '/import/preview', { yaml: $('import-yaml').value })
        setStatus(status, '')
        renderImport()
      } catch (e) { setStatus(status, e.message, 'err') }
    })
  }

  function notesList (notes, errors) {
    const items = []
    ;(errors || []).forEach(function (n) { items.push(h('li', { class: 'lvl-ERROR' }, n)) })
    ;(notes || []).forEach(function (n) { items.push(h('li', null, n)) })
    return items.length ? h('ul', { class: 'notes' }, items) : null
  }

  function conflictSelect (key) {
    return h('select', { 'data-conflict': key, 'aria-label': '重名处理' },
      h('option', { value: 'skip' }, '跳过（保留现有）'), h('option', { value: 'overwrite' }, '覆盖现有'))
  }

  function renderImport () {
    const p = state.importPreview
    const box = $('import-preview')
    box.innerHTML = ''
    const pwLabels = { none: '无', plain: '明文', encrypted: '已加密，需重填' }
    const libStatus = { ok: '已匹配', unmatched: '未匹配', invalid: '无效', pending: '待匹配' }
    append(box, h('div', { class: 'preview-section' }, h('h3', null, '服务器（' + p.servers.length + '）'),
      p.servers.length ? h('table', { class: 'table' },
        h('thead', null, h('tr', null, ['名称', '类型 / 地址', '鉴权', '任务与扫库', '处理'].map(function (t) { return h('th', null, t) }))),
        h('tbody', null, p.servers.map(function (s) {
          return h('tr', null,
            h('td', null, s.name),
            h('td', null, TYPE_LABELS[s.type] || s.type, h('div', { class: 'muted' }, s.url)),
            h('td', null, s.auth === 'login' ? '账号' : s.auth === 'token' ? 'Token' : '无', h('div', { class: 'muted' }, '密码：' + pwLabels[s.password_state])),
            h('td', null, s.tasks.length ? s.tasks.join('、') : h('span', { class: 'muted' }, '无启用任务'),
              s.libraries.length ? h('ul', { class: 'notes' }, s.libraries.map(function (l) {
                return h('li', { class: l.status === 'ok' ? '' : 'lvl-WARNING' }, '扫库 ' + l.name + '：' + (libStatus[l.status] || l.status) + (l.reason ? '（' + l.reason + '）' : ''))
              })) : null,
              notesList(s.notes, s.errors)),
            h('td', null, s.errors.length ? h('span', { class: 'badge err' }, '不导入') : s.conflict ? conflictSelect('server:' + s.name) : h('span', { class: 'badge ok' }, '新增')))
        }))) : h('p', { class: 'muted' }, '无')))
    append(box, h('div', { class: 'preview-section' }, h('h3', null, '同步任务（' + p.sync_tasks.length + '）'),
      p.sync_tasks.length ? h('table', { class: 'table' },
        h('thead', null, h('tr', null, ['名称', '服务器', '状态', '处理'].map(function (t) { return h('th', null, t) }))),
        h('tbody', null, p.sync_tasks.map(function (s) {
          return h('tr', null, h('td', null, s.name), h('td', null, s.servers.join(' ↔ ')),
            h('td', null, s.status === 'ok' ? (s.enabled ? '启用' : '停用') + (s.is_first ? '，首次全量' : '') : h('span', { class: 'lvl-WARNING' }, '跳过：' + s.reason)),
            h('td', null, s.status !== 'ok' ? '—' : s.conflict ? conflictSelect('sync:' + s.name) : h('span', { class: 'badge ok' }, '新增')))
        }))) : h('p', { class: 'muted' }, '无')))
    const importEnv = h('input', { type: 'checkbox', id: 'import-env', checked: true })
    append(box, h('div', { class: 'preview-section' }, h('h3', null, '环境设置'),
      h('label', { class: 'check' }, importEnv, '导入环境设置（TMDB API Key：' + (p.env.tmdb_api_set ? '覆盖' : '保持现有') + '，并发数 ' + p.env.concurrent_num + '，代理：' +
        ({ keep: '保持现有', enable: '覆盖为启用', disable: '覆盖为不启用' }[p.env.proxy] || p.env.proxy) + '）'),
      notesList(p.env.notes),
      p.ignored.length ? h('p', { class: 'muted' }, '不导入的字段：' + p.ignored.join('、')) : null))
    const apply = h('button', { class: 'btn btn-primary', type: 'button', onclick: importApply }, '确认导入')
    append(box, h('div', { class: 'row-actions' }, apply))
    resize()
  }

  async function importApply (event) {
    const status = $('import-status')
    const conflicts = {}
    document.querySelectorAll('[data-conflict]').forEach(function (select) { conflicts[select.dataset.conflict] = select.value })
    await busy(event.target, async function () {
      try {
        const r = await api('POST', '/import/apply', {
          preview_id: state.importPreview.preview_id, conflicts: conflicts, import_env: $('import-env').checked,
        })
        $('import-preview').innerHTML = ''
        state.importPreview = null
        setStatus(status, '导入完成：服务器 ' + (r.servers.join('、') || '无') + '；同步任务 ' + (r.sync_tasks.join('、') || '无') +
          (r.skipped.length ? '；跳过 ' + r.skipped.join('、') : '') + (r.notes && r.notes.length ? '；' + r.notes.join('；') : ''), 'ok')
        toast('导入完成', 'success')
        await loadOverview()
      } catch (e) { setStatus(status, e.message, 'err') }
    })
  }

  // ── logs ──
  loaders.logs = async function () {
    if (!Object.keys(state.taskLabels).length) await loaders.servers()
    if (!state.sync.loaded) await loaders.sync()
    fillLogFilters()
    await loadLogs()
  }

  function fillSelect (select, first, options) {
    const current = select.value
    select.innerHTML = ''
    append(select, h('option', { value: '' }, first))
    options.forEach(function (o) { append(select, h('option', { value: o[0] }, o[1])) })
    select.value = options.some(function (o) { return o[0] === current }) ? current : ''
  }

  function fillLogFilters () {
    fillSelect($('log-owner'), '全部来源', state.servers.map(function (s) { return [s.id, s.name] })
      .concat(state.sync.tasks.map(function (t) { return [t.id, '同步：' + t.name] })))
    fillSelect($('log-type'), '全部任务', Object.keys(state.taskLabels).map(function (t) { return [t, state.taskLabels[t]] }))
  }

  function taskName (row) {
    const server = state.servers.find(function (s) { return s.id === row.owner_id })
    return (state.taskLabels[row.task_type] || row.task_type) + (server ? scanLabel(server, row.task_key) : '')
  }

  async function loadLogs () {
    const view = $('log-view').value
    const params = new URLSearchParams({ limit: state.logs.limit, offset: state.logs.offset })
    if ($('log-owner').value) params.set('owner_id', $('log-owner').value)
    if ($('log-type').value) params.set('task_type', $('log-type').value)
    $('log-level').disabled = view !== 'logs'
    if (view === 'logs' && $('log-level').value) params.set('level', $('log-level').value)
    const seq = ++state.logs.seq
    const data = await api('GET', '/' + view + '?' + params.toString())
    if (seq !== state.logs.seq) return // a newer filter / page was requested meanwhile
    state.logs.total = data.total
    if (state.logs.offset > 0 && state.logs.offset >= data.total) { // past the end (e.g. after cleanup): last page
      state.logs.offset = data.total ? Math.floor((data.total - 1) / state.logs.limit) * state.logs.limit : 0
      return loadLogs()
    }
    const list = $('log-list')
    list.innerHTML = ''
    if (!data.items.length) {
      append(list, h('div', { class: 'empty' }, view === 'runs' ? '还没有运行记录' : '没有日志。默认只记录 WARNING 及以上，可在「环境与迁移」调整日志级别。'))
    } else if (view === 'runs') {
      append(list, h('table', { class: 'table' },
        h('thead', null, h('tr', null, ['开始', '来源', '任务', '方式', '结果', '耗时', '摘要'].map(function (t) { return h('th', null, t) }))),
        h('tbody', null, data.items.map(function (r) {
          const kind = RUN_KINDS[r.status]
          return h('tr', null,
            h('td', null, fmtTime(r.started_at)), h('td', null, r.owner_name), h('td', null, taskName(r)),
            h('td', null, TRIGGER_LABELS[r.trigger] || r.trigger),
            h('td', null, h('span', { class: 'badge' + (kind ? ' ' + kind : '') }, RUN_LABELS[r.status] || r.status)),
            h('td', null, r.finished_at ? fmtDuration((r.finished_at - r.started_at) * 1000) : '—'),
            h('td', null, r.summary, r.error ? h('div', { class: 'lvl-ERROR' }, r.error) : null))
        }))))
    } else {
      append(list, data.items.map(function (r) {
        return h('div', { class: 'log-item' },
          h('span', { class: 'muted' }, fmtClock(r.created_at)),
          h('span', { class: 'badge lvl-' + r.level }, r.level), ' ',
          h('span', { class: 'muted' }, r.owner_name + ' · ' + taskName(r)),
          h('div', { class: 'lvl-' + r.level }, r.message))
      }))
    }
    const pages = Math.max(1, Math.ceil(data.total / state.logs.limit))
    const page = Math.floor(state.logs.offset / state.logs.limit) + 1
    $('log-page').textContent = '第 ' + page + ' / ' + pages + ' 页 · 共 ' + data.total + ' 条'
    $('btn-log-prev').disabled = page <= 1
    $('btn-log-next').disabled = page >= pages
    resize()
  }

  function reloadLogs (resetPage) {
    if (resetPage) state.logs.offset = 0
    loadLogs().catch(function (e) { toast(e.message, 'error') })
  }

  async function clearLogs (event) {
    if (!confirm('清空全部运行记录和逐条日志？正在运行的任务不受影响。')) return
    await busy(event.target, async function () {
      try {
        await api('POST', '/logs/clear')
        toast('已清空', 'success')
        state.logs.offset = 0
        await loadLogs()
      } catch (e) { toast(e.message, 'error') }
    })
  }

  // ── wiring ──
  function bind () {
    document.querySelectorAll('.tab').forEach(function (tab) { tab.addEventListener('click', function () { showTab(tab.dataset.tab) }) })
    $('btn-refresh').addEventListener('click', function () {
      const active = document.querySelector('.tab.active').dataset.tab
      loadOverview().catch(function (e) { toast(e.message, 'error') })
      if (loaders[active]) loaders[active]().catch(function (e) { toast(e.message, 'error') }).finally(resize)
    })
    $('btn-add-server').addEventListener('click', function () { state.editing = 'new'; renderServers() })
    $('btn-add-sync').addEventListener('click', function () { state.sync.editing = 'new'; renderSync() })
    $('btn-add-rule').addEventListener('click', function () {
      if (!state.refresh.servers.length) { toast('请先添加媒体服务器', 'error'); return }
      state.refresh.editing = 'new'
      renderRefresh()
    })
    ;['log-owner', 'log-type', 'log-level', 'log-view'].forEach(function (id) { $(id).addEventListener('change', function () { reloadLogs(true) }) })
    $('btn-log-prev').addEventListener('click', function () { state.logs.offset = Math.max(0, state.logs.offset - state.logs.limit); reloadLogs() })
    $('btn-log-next').addEventListener('click', function () { state.logs.offset += state.logs.limit; reloadLogs() })
    $('btn-log-clear').addEventListener('click', clearLogs)
    $('env-form').addEventListener('submit', saveEnv)
    $('btn-add-phrase').addEventListener('click', function () { state.phrases.push(['', '']); renderPhrases() })
    $('btn-preview').addEventListener('click', previewPinyin)
    $('preview-title').addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); previewPinyin() } })
    $('btn-import-preview').addEventListener('click', importPreview)
    $('import-file').addEventListener('change', function (e) {
      const file = e.target.files && e.target.files[0]
      if (!file) return
      if (file.size > 1024 * 1024) { setStatus($('import-status'), '文件超过 1MB', 'err'); return }
      file.text().then(function (text) { $('import-yaml').value = text; e.target.value = '' })
    })
  }

  let started = false
  DriveCat.onInit(function () {
    if (started) return
    started = true
    bind()
    Promise.all([loadOverview(), loaders.servers()]).catch(function (e) { toast('加载失败：' + e.message, 'error') }).finally(resize)
  })
})()
