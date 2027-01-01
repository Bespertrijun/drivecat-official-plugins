/**
 * MCP 桥接插件管理页。
 *
 * 管理接口（DriveCat 登录，SDK 自动带令牌）：
 *   GET    /admin/state          状态 + 密钥列表 + 事件开关 + 工具目录
 *   POST   /admin/keys           新建密钥（返回一次性明文 secret）
 *   PUT    /admin/keys/{id}      改名 / 权限 / 事件 / 启停
 *   DELETE /admin/keys/{id}      删除
 *   PUT    /admin/settings       事件开关
 *   GET    /admin/events         最近事件
 *   GET    /admin/audit          最近调用
 */
;(function () {
  'use strict'

  var TIER_INFO = {
    read: { label: '只读查询', desc: '网盘状态、列目录、搜索、日志、任务、规则、事件' },
    organize: { label: '整理文件', desc: '建目录、批量改名、批量移动（先预览再执行）' },
    control: { label: '任务控制', desc: '触发同步、发起转存、重试 / 取消任务、启停监控规则、定时任务' },
    delete: { label: '删除文件', desc: '高风险：删除网盘文件，每次都要二次确认' },
    plugin_read: { label: '查看插件', desc: '已安装的插件、接口清单、插件上报的事件，以及读取其他插件的数据（GET 接口）' },
    plugin_control: { label: '控制插件', desc: '高风险：直接调用其他插件的写接口、启用 / 停用插件，没有二次确认' },
  }
  var TIER_ORDER = ['read', 'organize', 'control', 'delete', 'plugin_read', 'plugin_control']
  // 高风险权限：打开时确认一次
  var TIER_CONFIRM = {
    delete: '开启「删除文件」后，持有这把密钥的 Agent 可以发起删除（每次仍需二次确认）。确定开启？',
    plugin_control: '开启「控制插件」后，持有这把密钥的 Agent 可以直接调用其他插件的写接口（修改设置、触发任务、删除数据）' +
      '和启用 / 停用插件，操作立即执行，没有二次确认；Agent 处在不询问权限的模式时，没人看着也会执行。确定开启？',
  }
  var TIER_GROUP_LABEL = {
    read: '只读', organize: '整理', control: '控制', delete: '删除',
    plugin_read: '查看插件', plugin_control: '控制插件', confirm: '确认',
  }

  var state = null
  var newSecret = ''
  var keyDrafts = {}

  function $(id) { return document.getElementById(id) }

  function el(tag, attrs, children) {
    var node = document.createElement(tag)
    attrs = attrs || {}
    for (var k in attrs) {
      if (!Object.prototype.hasOwnProperty.call(attrs, k)) continue
      var v = attrs[k]
      if (v === null || v === undefined || v === false) continue
      if (k === 'text') node.textContent = v
      else if (k === 'className') node.className = v
      else if (k.slice(0, 2) === 'on') node.addEventListener(k.slice(2), v)
      else if (v === true) node.setAttribute(k, '')
      else node.setAttribute(k, v)
    }
    ;(children || []).forEach(function (c) {
      if (c === null || c === undefined) return
      node.appendChild(typeof c === 'string' ? document.createTextNode(c) : c)
    })
    return node
  }

  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild) }

  function fmtTime(iso) {
    if (!iso) return '从未'
    var d = new Date(iso)
    if (isNaN(d.getTime())) return String(iso)
    return d.toLocaleString()
  }

  function resize() { try { DriveCat.resize(2400) } catch (e) {} }

  function request(method, path, body) {
    return DriveCat.fetch(path, {
      method: method,
      headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
    }).then(function (r) {
      return r.json().catch(function () { return {} }).then(function (data) {
        if (!r.ok) {
          var msg = (data && (data.detail || (data.error && data.error.message))) || ('请求失败（' + r.status + '）')
          throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg))
        }
        return data
      })
    })
  }

  // ── 连接地址与示例 ──

  function baseUrl() { return window.location.origin + (state ? state.bridge_path : '') }

  function renderUrls() {
    $('mcp-url').value = baseUrl() + '/mcp'
    $('base-url').value = baseUrl()
    renderExamples()
  }

  function renderExamples() {
    var secret = newSecret || '<你的密钥>'
    var mcp = baseUrl() + '/mcp'
    $('ex-paseo').textContent = 'DriveCat 地址：' + window.location.origin + '\n访问密钥：' + secret
    $('ex-claude').textContent =
      'claude mcp add --transport http drivecat \\\n  ' + mcp + ' \\\n  --header "Authorization: Bearer ' + secret + '"'
    $('ex-json').textContent = JSON.stringify({
      mcpServers: { drivecat: { type: 'http', url: mcp, headers: { Authorization: 'Bearer ' + secret } } },
    }, null, 2)
    $('ex-curl').textContent =
      'curl -H "Authorization: Bearer ' + secret + '" \\\n  ' + baseUrl() + '/ping'
  }

  // ── 警告 ──

  function renderWarnings() {
    var box = $('warnings')
    clear(box)
    var msgs = []
    if (state.public_error) msgs.push(state.public_error)
    if (state.events_error) msgs.push('事件：' + state.events_error)
    if (state.missing_capabilities && state.missing_capabilities.length) {
      msgs.push('当前 DriveCat 缺少以下能力，相关工具已隐藏，请升级 DriveCat：' + state.missing_capabilities.join('、'))
    }
    msgs.forEach(function (m) { box.appendChild(el('div', { className: 'banner', text: m })) })
  }

  // ── 密钥 ──

  function tierToggle(name, checked, onChange) {
    var info = TIER_INFO[name]
    var input = el('input', { type: 'checkbox', 'data-tier': name })
    input.checked = !!checked
    input.addEventListener('change', function () { onChange(name, input.checked, input) })
    return el('label', { className: 'switch-label' + (TIER_CONFIRM[name] ? ' danger' : ''), title: info.desc },
      [input, el('span', { text: info.label })])
  }

  // 「控制插件」离不开「查看插件」：开前者时一起打开后者，关后者时一起关掉前者
  function linkedTiers(name, value) {
    var tiers = {}
    tiers[name] = value
    if (name === 'plugin_control' && value) tiers.plugin_read = true
    if (name === 'plugin_read' && !value) tiers.plugin_control = false
    return tiers
  }

  function cloneTiers(tiers) {
    var copy = {}
    TIER_ORDER.forEach(function (t) { copy[t] = !!(tiers && tiers[t]) })
    return copy
  }

  function findKey(id) {
    if (!state || !state.keys) return null
    for (var i = 0; i < state.keys.length; i++) {
      if (state.keys[i].id === id) return state.keys[i]
    }
    return null
  }

  function buildKeyPatch(saved, draft) {
    if (!saved || !draft) return null
    var tiers = {}
    var hasTier = false
    TIER_ORDER.forEach(function (t) {
      var next = !!draft.tiers[t]
      var prev = !!(saved.tiers && saved.tiers[t])
      if (next !== prev) {
        tiers[t] = next
        hasTier = true
      }
    })
    if (tiers.plugin_control === true) tiers.plugin_read = true
    if (tiers.plugin_read === false) tiers.plugin_control = false
    var patch = {}
    if (hasTier) patch.tiers = tiers
    if (!!draft.events !== !!saved.events) patch.events = !!draft.events
    return (hasTier || patch.events !== undefined) ? patch : null
  }

  function draftDiffers(key, draft) {
    return !!buildKeyPatch(key, draft)
  }

  function getDraft(key) {
    if (keyDrafts[key.id]) return keyDrafts[key.id]
    return { tiers: cloneTiers(key.tiers), events: !!key.events }
  }

  function ensureDraft(key) {
    if (!keyDrafts[key.id]) {
      keyDrafts[key.id] = { tiers: cloneTiers(key.tiers), events: !!key.events }
    }
    return keyDrafts[key.id]
  }

  function pruneDrafts() {
    Object.keys(keyDrafts).forEach(function (id) {
      var key = findKey(id)
      if (!key || !draftDiffers(key, keyDrafts[id])) delete keyDrafts[id]
    })
  }

  function updateKeyEnabled(key, enabled) {
    request('PUT', '/admin/keys/' + encodeURIComponent(key.id), { enabled: enabled }).then(function (res) {
      state.keys = state.keys.map(function (k) { return k.id === res.key.id ? res.key : k })
      DriveCat.toast((res.key.enabled ? '已启用' : '已停用') + '「' + res.key.name + '」', 'success')
      renderKeys()
      var btn = $('key-list').querySelector('.key-item[data-key-id="' + res.key.id + '"] button[data-action="toggle"]')
      if (btn) btn.focus({ preventScroll: true })
    }).catch(function (err) {
      DriveCat.toast(err.message, 'error')
    })
  }

  function renderKeys() {
    var list = $('key-list')
    clear(list)
    pruneDrafts()
    if (!state.keys.length) {
      list.appendChild(el('p', { className: 'empty', text: '还没有密钥。在下面新建一把，给 Agent 使用。' }))
      resize()
      return
    }
    state.keys.forEach(function (key) {
      var current = getDraft(key)
      var dirty = !!keyDrafts[key.id] && draftDiffers(key, keyDrafts[key.id])
      var tierInputs = {}

      var dirtyBadge = el('span', { className: 'badge warn', text: '未保存', hidden: !dirty })
      var dirtyHint = el('span', { className: 'key-dirty-hint', text: dirty ? '权限已修改，点击保存后生效' : '' })
      var resetBtn = el('button', {
        className: 'btn btn-secondary btn-small', type: 'button', text: '还原',
        hidden: !dirty, 'data-action': 'reset',
      })
      var saveBtn = el('button', {
        className: 'btn btn-small ' + (dirty ? 'btn-primary' : 'btn-secondary'), type: 'button', text: '保存',
        disabled: !dirty, 'data-action': 'save',
      })

      var item = null
      function syncItem() {
        var saved = findKey(key.id) || key
        var d = keyDrafts[key.id]
        var isDirty = !!d && draftDiffers(saved, d)
        if (!isDirty) delete keyDrafts[key.id]
        if (item) item.classList.toggle('dirty', isDirty)
        dirtyBadge.hidden = !isDirty
        dirtyHint.textContent = isDirty ? '权限已修改，点击保存后生效' : ''
        resetBtn.hidden = !isDirty
        saveBtn.disabled = !isDirty
        saveBtn.className = 'btn btn-small ' + (isDirty ? 'btn-primary' : 'btn-secondary')
      }

      var toggles = TIER_ORDER.map(function (t) {
        var label = tierToggle(t, current.tiers[t], function (name, value) {
          var saved = findKey(key.id) || key
          var d = ensureDraft(saved)
          var linked = linkedTiers(name, value)
          Object.keys(linked).forEach(function (k) {
            d.tiers[k] = linked[k]
            if (tierInputs[k]) tierInputs[k].checked = linked[k]
          })
          syncItem()
        })
        tierInputs[t] = label.querySelector('input')
        return label
      })

      var ev = el('input', { type: 'checkbox', 'data-field': 'events' })
      ev.checked = !!current.events
      ev.addEventListener('change', function () {
        var saved = findKey(key.id) || key
        ensureDraft(saved).events = ev.checked
        syncItem()
      })
      toggles.push(el('label', { className: 'switch-label' }, [ev, el('span', { text: '事件流' })]))

      resetBtn.addEventListener('click', function () {
        var saved = findKey(key.id) || key
        delete keyDrafts[key.id]
        TIER_ORDER.forEach(function (t) { if (tierInputs[t]) tierInputs[t].checked = !!(saved.tiers && saved.tiers[t]) })
        ev.checked = !!saved.events
        syncItem()
      })

      saveBtn.addEventListener('click', function () {
        var saved = findKey(key.id) || key
        var d = keyDrafts[key.id]
        var patch = buildKeyPatch(saved, d)
        if (!patch) return
        var risky = ['delete', 'plugin_control']
        for (var i = 0; i < risky.length; i++) {
          var t = risky[i]
          if (patch.tiers && patch.tiers[t] === true && !(saved.tiers && saved.tiers[t]) && !window.confirm(TIER_CONFIRM[t])) return
        }
        saveBtn.disabled = true
        resetBtn.disabled = true
        saveBtn.textContent = '保存中…'
        TIER_ORDER.forEach(function (t) { if (tierInputs[t]) tierInputs[t].disabled = true })
        ev.disabled = true
        request('PUT', '/admin/keys/' + encodeURIComponent(saved.id), patch).then(function (res) {
          state.keys = state.keys.map(function (k) { return k.id === res.key.id ? res.key : k })
          delete keyDrafts[res.key.id]
          DriveCat.toast('已保存「' + res.key.name + '」', 'success')
          renderKeys()
        }).catch(function (err) {
          saveBtn.textContent = '保存'
          resetBtn.disabled = false
          TIER_ORDER.forEach(function (t) { if (tierInputs[t]) tierInputs[t].disabled = false })
          ev.disabled = false
          syncItem()
          DriveCat.toast(err.message, 'error')
        })
      })

      var toggleBtn = el('button', {
        className: 'btn btn-secondary btn-small', type: 'button', text: key.enabled ? '停用' : '启用',
        'data-action': 'toggle',
        onclick: function () { updateKeyEnabled(findKey(key.id) || key, !(findKey(key.id) || key).enabled) },
      })
      var delBtn = el('button', {
        className: 'btn btn-danger btn-small', type: 'button', text: '删除',
        'data-action': 'delete',
        onclick: function () {
          var saved = findKey(key.id) || key
          if (!window.confirm('删除密钥「' + saved.name + '」？使用它的 Agent 将立即无法访问。')) return
          request('DELETE', '/admin/keys/' + encodeURIComponent(saved.id)).then(function () {
            delete keyDrafts[saved.id]
            state.keys = state.keys.filter(function (k) { return k.id !== saved.id })
            renderKeys()
          }).catch(function (err) { DriveCat.toast(err.message, 'error') })
        },
      })

      item = el('div', {
        className: 'key-item' + (key.enabled ? '' : ' disabled') + (dirty ? ' dirty' : ''),
        'data-key-id': key.id,
      }, [
        el('div', { className: 'key-top' }, [
          el('div', { className: 'key-info' }, [
            el('span', { className: 'key-name', text: key.name }),
            key.enabled ? null : el('span', { className: 'badge', text: '已停用' }),
            dirtyBadge,
            el('div', { className: 'key-meta', text: key.prefix + '…　创建于 ' + fmtTime(key.created_at) + '　最近使用 ' + fmtTime(key.last_used_at) }),
          ]),
          el('div', { className: 'key-actions' }, [toggleBtn, delBtn]),
        ]),
        el('div', { className: 'key-toggles' }, toggles),
        el('div', { className: 'key-foot' }, [
          dirtyHint,
          el('div', { className: 'key-foot-actions' }, [resetBtn, saveBtn]),
        ]),
      ])
      list.appendChild(item)
    })
    resize()
  }

  function renderNewKeyTiers() {
    var box = $('new-key-tiers')
    Array.prototype.slice.call(box.querySelectorAll('.tier-line')).forEach(function (n) { box.removeChild(n) })
    function onChange(name, value, input) {
      if (name === 'plugin_control' && value && !window.confirm(TIER_CONFIRM[name])) {
        input.checked = false
        return
      }
      var tiers = linkedTiers(name, value)
      Object.keys(tiers).forEach(function (t) { box.querySelector('input[data-tier=' + t + ']').checked = tiers[t] })
    }
    TIER_ORDER.forEach(function (t) {
      var label = tierToggle(t, t === 'read', onChange)
      box.appendChild(el('div', { className: 'tier-line' }, [label, el('div', { className: 'tier-desc', text: TIER_INFO[t].desc })]))
    })
  }

  function createKey(e) {
    e.preventDefault()
    var tiers = {}
    Array.prototype.slice.call($('new-key-tiers').querySelectorAll('input[data-tier]')).forEach(function (input) {
      tiers[input.getAttribute('data-tier')] = input.checked
    })
    if (!TIER_ORDER.some(function (t) { return tiers[t] })) {
      DriveCat.toast('至少勾选一项权限', 'warning')
      return
    }
    if (tiers.delete && !window.confirm('这把密钥将能发起删除网盘文件（每次仍需二次确认）。确定？')) return
    var btn = $('btn-create-key')
    btn.disabled = true
    request('POST', '/admin/keys', {
      name: $('new-key-name').value.trim(), tiers: tiers, events: $('new-key-events').checked,
    }).then(function (res) {
      state.keys.push(res.key)
      newSecret = res.secret
      $('secret-value').value = res.secret
      $('secret-box').hidden = false
      $('new-key-name').value = ''
      renderNewKeyTiers()
      renderKeys()
      renderExamples()
      resize()
    }).catch(function (err) {
      DriveCat.toast(err.message, 'error')
    }).then(function () { btn.disabled = false })
  }

  // ── 事件开关 ──

  function renderEventToggles() {
    var box = $('event-toggles')
    clear(box)
    var current = (state.settings && state.settings.events) || {}
    var subscribed = state.subscribed || []
    state.event_options.forEach(function (opt) {
      var input = el('input', { type: 'checkbox', 'data-event': opt.name })
      var unsupported = opt.supported === false
      input.checked = !!current[opt.name]
      input.disabled = !state.events_available || unsupported
      var active = subscribed.indexOf(opt.name) >= 0
      box.appendChild(el('label', { className: 'switch-label' }, [
        input,
        el('span', null, [el('code', { text: opt.name }), '　' + opt.label]),
        active ? el('span', { className: 'badge wake', text: '记录中' }) : null,
        unsupported ? el('span', { className: 'badge', text: '当前 DriveCat 不支持' }) : null,
      ]))
    })
    $('btn-save-events').disabled = !state.events_available
  }

  function saveEvents() {
    var events = {}
    Array.prototype.slice.call($('event-toggles').querySelectorAll('input[data-event]')).forEach(function (input) {
      events[input.getAttribute('data-event')] = input.checked
    })
    var status = $('event-status')
    status.className = 'status'
    status.textContent = '保存中…'
    request('PUT', '/admin/settings', { events: events }).then(function (res) {
      state = res
      renderKeys()  // 密钥也是最新的：别的页面可能刚删过
      renderEventToggles()
      if (res.problems && res.problems.length) {
        status.className = 'status error'
        status.textContent = '部分事件订阅失败：' + res.problems.join('；')
      } else {
        status.className = 'status success'
        status.textContent = '已保存'
      }
    }).catch(function (err) {
      status.className = 'status error'
      status.textContent = err.message
    })
  }

  // ── 最近事件 / 调用记录 ──

  function loadEvents() {
    var box = $('recent-events')
    request('GET', '/admin/events?limit=50').then(function (res) {
      clear(box)
      if (!res.events.length) {
        box.appendChild(el('p', { className: 'empty', text: state && state.events_available ? '暂无事件' : '事件功能不可用' }))
      }
      res.events.forEach(function (ev) {
        box.appendChild(el('div', { className: 'log-row' }, [
          el('div', { className: 'log-head' }, [
            el('span', { text: '#' + ev.id }),
            el('span', { text: fmtTime(ev.ts) }),
            el('code', { text: ev.name + (ev.kind && ev.kind !== ev.name ? '/' + ev.kind : '') }),
            ev.wake ? el('span', { className: 'badge wake', text: '唤醒' }) : null,
            ev.ai_related ? el('span', { className: 'badge ai', text: 'AI 发起', title: ev.ai_note || '' }) : null,
          ]),
          el('div', { className: 'log-body', text: ev.summary }),
        ]))
      })
      resize()
    }).catch(function (err) {
      clear(box)
      box.appendChild(el('p', { className: 'empty', text: err.message }))
    })
  }

  function loadAudit() {
    var box = $('audit-list')
    request('GET', '/admin/audit?limit=300').then(function (res) {
      clear(box)
      if (!res.entries.length) box.appendChild(el('p', { className: 'empty', text: '暂无调用' }))
      res.entries.forEach(function (a) {
        var result = a.note === 'needs_confirmation' ? el('span', { className: 'badge wake', text: '待确认' })
          : a.ok ? el('span', { className: 'badge ai', text: '成功' }) : el('span', { className: 'badge err', text: '失败' })
        box.appendChild(el('div', { className: 'log-row' }, [
          el('div', { className: 'log-head' }, [
            el('span', { text: fmtTime(a.ts) }),
            el('span', { text: a.key_name + '（' + a.key_prefix + '…）' }),
            el('code', { text: a.tool }),
            result,
            a.note && a.note !== 'needs_confirmation' ? el('span', { text: a.note }) : null,
            el('span', { text: a.ms + ' ms' }),
          ]),
          el('div', { className: 'log-body' }, [
            el('span', { className: 'log-args', text: a.args }),
            a.error ? el('div', { text: a.error }) : null,
          ]),
        ]))
      })
      resize()
    }).catch(function (err) {
      clear(box)
      box.appendChild(el('p', { className: 'empty', text: err.message }))
    })
  }

  // ── 工具目录 ──

  function renderTools() {
    var box = $('tool-list')
    clear(box)
    var groups = {}
    state.tools.forEach(function (t) { (groups[t.tier] = groups[t.tier] || []).push(t) })
    TIER_ORDER.concat(['confirm']).forEach(function (tier) {
      if (!groups[tier]) return
      box.appendChild(el('div', { className: 'tool-group' }, [
        el('h3', { text: TIER_GROUP_LABEL[tier] + (tier === 'confirm' ? '（有整理 / 控制 / 删除任一权限即可）' : '') }),
      ].concat(groups[tier].map(function (t) {
        return el('div', { className: 'tool-row' + (t.supported ? '' : ' unsupported'), title: t.description }, [
          el('code', { text: t.name }), '　' + t.title,
          t.destructive ? el('span', { className: 'badge danger', text: tier === 'confirm' ? '需人工批准' : '高风险，立即执行' }) : null,
          t.supported ? null : el('span', { className: 'badge', text: '当前 DriveCat 不支持' }),
        ])
      }))))
    })
  }

  // ── 初始化 ──

  function render() {
    renderWarnings()
    renderUrls()
    renderKeys()
    renderEventToggles()
    renderTools()
    resize()
  }

  function load() {
    return request('GET', '/admin/state').then(function (res) {
      state = res
      render()
      loadEvents()
      loadAudit()
    }).catch(function (err) {
      $('key-list').textContent = '加载失败：' + err.message
      resize()
    })
  }

  function bind() {
    Array.prototype.slice.call(document.querySelectorAll('[data-copy]')).forEach(function (btn) {
      btn.addEventListener('click', function () {
        var input = $(btn.getAttribute('data-copy'))
        var text = input.value
        var done = function () { DriveCat.toast('已复制', 'success') }
        if (navigator.clipboard && window.isSecureContext) {
          navigator.clipboard.writeText(text).then(done, function () { input.select(); document.execCommand('copy'); done() })
        } else {
          input.select()
          document.execCommand('copy')
          done()
        }
      })
    })
    $('new-key-form').addEventListener('submit', createKey)
    $('btn-hide-secret').addEventListener('click', function () {
      newSecret = ''
      $('secret-value').value = ''
      $('secret-box').hidden = true
      renderExamples()
      resize()
    })
    $('btn-save-events').addEventListener('click', saveEvents)
    $('btn-refresh-events').addEventListener('click', loadEvents)
    $('btn-refresh-audit').addEventListener('click', loadAudit)
  }

  bind()
  renderNewKeyTiers()
  DriveCat.onInit(function () { load() })
})()
