/**
 * 115 秒传插件主页：我的分享 / 接收秒传 / 群组 / 旧分享码 / 设置。
 */
;(function () {
  'use strict'

  var $ = RU.$
  var esc = RU.esc
  var started = false
  var tasks = null
  var exportPicker = null
  var defaultDirPicker = null
  var shareTimer = null
  var currentSettings = {}
  var driveNames = {}
  var pendingDefaultDir = { drive_id: 0, parent_id: '0', label: '' }

  var STATE = {
    active: ['分享中', 'ok'], paused: ['已暂停', 'warn'], expired: ['已失效', 'err'],
  }

  // ── Tabs ──

  function showTab(name) {
    RU.$all('.tab').forEach(function (t) { t.classList.toggle('active', t.getAttribute('data-tab') === name) })
    RU.$all('.panel').forEach(function (p) { p.classList.toggle('active', p.id === 'panel-' + name) })
    if (name === 'codes' && !exportPicker) exportPicker = RU.DirPicker($('#codes-export-picker'), { files: true })
    if (name === 'settings') loadSettings()
    if (name === 'shares') loadShares()
    if (name === 'groups' && window.RUGroups) RUGroups.show()
  }

  $('#tabs').addEventListener('click', function (e) {
    var tab = e.target.getAttribute && e.target.getAttribute('data-tab')
    if (tab) showTab(tab)
  })

  // ── 我的分享 ──

  function shareHtml(s) {
    var st = STATE[s.state] || [s.state, '']
    var online = s.state === 'active'
      ? (s.online ? '<span class="badge ok">在线应答中</span>' : '<span class="badge warn">未连上 Relay</span>')
      : ''
    var quota = s.max_challenges ? s.used_challenges + ' / ' + s.max_challenges : s.used_challenges + '（不限）'
    var shareText = s.link + (s.password ? '\n提取码：' + s.password : '')
    return '<div class="card" data-share="' + esc(s.share_id) + '">' +
      '<div class="card-head"><span class="card-title">' + esc(s.title || s.share_id) + '</span>' +
      '<span class="badge ' + esc(st[1]) + '">' + esc(st[0]) + '</span>' + online + '</div>' +
      '<div class="meta"><span>' + esc(s.file_count) + ' 个文件 · ' + esc(RU.fmtSize(s.total_size)) + '</span>' +
      '<span>创建于 ' + esc(RU.fmtTime(s.created_at)) + '</span><span>' + esc(RU.fmtExpire(s.expire_at)) + '</span>' +
      '<span>已应答校验 ' + esc(quota) + '</span>' + (s.password ? '<span>提取码：<b class="mono">' + esc(s.password) + '</b></span>' : '') +
      '<span>' + esc(s.drive_name || '') + '</span></div>' +
      '<div class="linkbox"><input type="text" readonly value="' + esc(s.link) + '">' +
      '<button class="btn small" data-copy="' + esc(shareText) + '">复制链接</button>' +
      '<button class="btn small" data-copy="' + esc(s.compact_code) + '">复制分享码</button></div>' +
      '<div class="row end">' +
      (s.state === 'active' ? '<button class="btn small" data-act="pause">暂停</button>' : '') +
      (s.state === 'paused' ? '<button class="btn small primary" data-act="resume">恢复</button>' : '') +
      '<button class="btn small danger" data-act="revoke">撤销</button></div></div>'
  }

  function loadShares() {
    clearTimeout(shareTimer)
    return Promise.all([RU.api('GET', '/shares'), RU.api('GET', '/status')])
      .then(function (res) {
        var shares = res[0].shares || []
        var status = res[1]
        $('#relay-missing').classList.toggle('hidden', !!status.relay_url)
        var conns = status.connections || []
        var statusEl = $('#relay-status')
        if (!status.active_shares) {
          RU.setMsg(statusEl, status.relay_url ? 'Relay：' + status.relay_url + '（没有活跃分享，未保持连接）' : '')
        } else if (conns.length && conns.every(function (c) { return c.connected })) {
          RU.setMsg(statusEl, '已连接 Relay，' + status.active_shares + ' 个分享在线应答', 'ok')
        } else {
          var err = conns.map(function (c) { return c.last_error }).filter(Boolean)[0]
          RU.setMsg(statusEl, '正在连接 Relay…' + (err ? '（' + err + '）' : ''), 'warn')
        }
        $('#share-list').innerHTML = shares.length
          ? shares.map(shareHtml).join('')
          : '<div class="empty-state">还没有分享。在文件浏览器里右键 115 文件或目录 →「创建 115 秒传分享」。</div>'
      })
      .catch(function (err) { RU.setMsg($('#relay-status'), err.message, 'err') })
      .then(function () { shareTimer = setTimeout(loadShares, 15000) })
  }

  $('#shares-refresh').addEventListener('click', loadShares)

  $('#share-list').addEventListener('click', function (e) {
    var copy = e.target.getAttribute && e.target.getAttribute('data-copy')
    if (copy != null) { RU.copyText(copy); return }
    var act = e.target.getAttribute && e.target.getAttribute('data-act')
    if (!act) return
    var id = e.target.closest('[data-share]').getAttribute('data-share')
    var btn = e.target
    if (act === 'revoke') {
      if (!window.confirm('撤销后链接立即失效，已经转存的人不受影响。确定撤销？')) return
      btn.disabled = true
      RU.api('DELETE', '/shares/' + id)
        .catch(function (err) {
          if (err.data && err.data.can_force && window.confirm(err.message + '\n\n仍然删除本地记录？')) {
            return RU.api('DELETE', '/shares/' + id + '?force=true')
          }
          throw err
        })
        .then(function () { DriveCat.toast('已撤销', 'success'); loadShares() })
        .catch(function (err) { DriveCat.toast(err.message, 'error'); btn.disabled = false })
      return
    }
    btn.disabled = true
    RU.api('POST', '/shares/' + id + '/' + act)
      .then(loadShares)
      .catch(function (err) { DriveCat.toast(err.message, 'error'); btn.disabled = false })
  })

  // ── 接收 / 旧分享码导入 ──

  function onTask() {
    if (tasks) tasks.refresh()
  }

  // ── 旧分享码导出 ──

  $('#codes-export-btn').addEventListener('click', function () {
    var msg = $('#codes-export-msg')
    if (!exportPicker) return
    var target = exportPicker.get()
    var items = exportPicker.picked()
    if (!target.drive_id) { RU.setMsg(msg, '请选择网盘', 'err'); return }
    if (!items.length) { RU.setMsg(msg, '请先勾选要导出的文件或目录', 'err'); return }
    RU.setMsg(msg, '正在读取目录…')
    RU.api('POST', '/codes/export', { drive_id: target.drive_id, parent_id: target.parent_id, items: items })
      .then(function (res) {
        $('#codes-export-result').classList.remove('hidden')
        $('#codes-export-text').value = res.text
        $('#codes-export-info').textContent = res.count + ' 条 · ' + RU.fmtSize(res.total_size) +
          (res.skipped.length ? ' · ' + res.skipped.length + ' 个没有 SHA1 已跳过' : '')
        RU.setMsg(msg, '')
      })
      .catch(function (err) { RU.setMsg(msg, err.message, 'err') })
  })
  $('#codes-export-copy').addEventListener('click', function () { RU.copyText($('#codes-export-text').value) })

  // ── 设置 ──

  var FIELDS = {
    relay_url: '#set-relay', provider_max_pending: '#set-pending', min_range_bytes: '#set-minrange',
    item_ranges_per_hour: '#set-ranges', receiver_concurrency: '#set-conc', receiver_interval_ms: '#set-interval',
    default_tab: '#set-default-tab',
  }

  function renderDefaultDirDisplay() {
    var el = $('#set-default-dir-display')
    if (!el) return
    if (pendingDefaultDir.drive_id > 0) {
      var dname = driveNames[pendingDefaultDir.drive_id] || ('网盘 #' + pendingDefaultDir.drive_id)
      el.value = dname + ' ' + (pendingDefaultDir.label || '/')
    } else {
      el.value = ''
    }
  }

  function applySettingsToForm(s) {
    currentSettings = s || {}
    Object.keys(FIELDS).forEach(function (k) {
      var el = $(FIELDS[k])
      if (currentSettings[k] !== undefined && el) {
        el.value = currentSettings[k]
        if (el._dcSelect) el._dcSelect.refresh()
      }
    })
    pendingDefaultDir = {
      drive_id: Number(currentSettings.default_receive_drive_id) || 0,
      parent_id: String(currentSettings.default_receive_parent_id || '0'),
      label: String(currentSettings.default_receive_target_label || ''),
    }
    renderDefaultDirDisplay()
    applyTokenState(currentSettings)
  }

  function applyTokenState(s) {
    $('#set-group-token').value = ''
    $('#set-group-token-clear').checked = false
    $('#set-group-token').placeholder = s.group_create_token_set ? '已设置（留空表示不修改）' : '未设置（选填）'
    $('#set-group-token-hint').textContent = s.group_create_token_set ? '本机已保存建群口令（不回显明文）。' : ''
  }

  function applyNotify(cfg) {
    var tg = (cfg && cfg.telegram) || {}
    var wh = (cfg && cfg.webhook) || {}
    $('#gn-tg-en').checked = !!tg.enabled
    $('#gn-tg-token').value = ''
    $('#gn-tg-token').placeholder = tg.token_set ? '已设置（留空表示不修改）' : '123456:ABC…'
    $('#gn-tg-chat').value = tg.chat_id || ''
    $('#gn-tg-api').value = tg.api_base || ''
    $('#gn-wh-en').checked = !!wh.enabled
    $('#gn-wh-url').value = wh.url || ''
  }

  function applyInbox(cfg) {
    var tg = (cfg && cfg.telegram) || {}
    var wh = (cfg && cfg.webhook) || {}
    $('#in-tg-en').checked = !!tg.enabled
    $('#in-tg-token').value = ''
    $('#in-tg-token').placeholder = tg.token_set ? '已设置（留空表示不修改）' : '123456:ABC…'
    $('#in-tg-api').value = tg.api_base || ''
    $('#in-tg-users').value = (tg.allowed_users || []).join(', ')
    $('#in-tg-reply').checked = tg.reply_result !== false
    var stEl = $('#in-tg-status')
    if (tg.alert) {
      RU.setMsg(stEl, '告警：' + tg.alert, 'err')
    } else if (tg.error) {
      RU.setMsg(stEl, '异常：' + tg.error, 'warn')
    } else if (tg.enabled && tg.running) {
      RU.setMsg(stEl, '运行中' + (tg.bot_username ? '（@' + tg.bot_username + '）' : ''), 'ok')
    } else if (tg.enabled) {
      RU.setMsg(stEl, '已启用，等待连接 Telegram…', 'warn')
    } else {
      RU.setMsg(stEl, '')
    }

    var unavail = $('#in-wh-unavail')
    if (wh.public_available === false && wh.public_error) {
      unavail.textContent = wh.public_error
      unavail.classList.remove('hidden')
    } else {
      unavail.classList.add('hidden')
    }
    $('#in-wh-en').checked = !!wh.enabled
    var ep = wh.endpoint_path || ''
    var origin = (location.origin && location.origin !== 'null') ? location.origin : ''
    $('#in-wh-endpoint').value = ep ? (origin + ep) : ''
    $('#in-wh-token-state').textContent = wh.token_set
      ? ('已生成密钥（前缀 ' + (wh.token_prefix || 'dcr_***') + '…）')
      : '尚未生成密钥'
    $('#in-wh-notify-tg').checked = !!wh.notify_telegram
    $('#in-wh-notify-url').value = wh.notify_url || ''
  }

  function loadSettings() {
    return Promise.all([
      RU.api('GET', '/drives').then(function (res) {
        driveNames = {}
        ;(res.drives || []).forEach(function (d) { driveNames[d.id] = d.name })
      }).catch(function () {}),
      RU.api('GET', '/settings').then(function (res) { applySettingsToForm(res.settings) }),
      RU.api('GET', '/group-notify').then(applyNotify).catch(function () {}),
      RU.api('GET', '/inbox').then(applyInbox).catch(function () {}),
    ]).then(renderDefaultDirDisplay).catch(function (err) { RU.setMsg($('#set-msg'), err.message, 'err') })
  }

  $('#set-default-dir-toggle').addEventListener('click', function () {
    var box = $('#set-default-dir-box')
    var open = box.classList.contains('hidden')
    box.classList.toggle('hidden', !open)
    if (open && !defaultDirPicker) {
      defaultDirPicker = RU.DirPicker($('#set-default-dir-picker'), pendingDefaultDir.drive_id ? { initial: pendingDefaultDir } : {})
    } else if (open && defaultDirPicker && pendingDefaultDir.drive_id) {
      defaultDirPicker.setTarget(pendingDefaultDir.drive_id, pendingDefaultDir.parent_id, pendingDefaultDir.label)
    }
  })

  $('#set-default-dir-apply').addEventListener('click', function () {
    if (!defaultDirPicker) return
    var picked = defaultDirPicker.get()
    if (!picked.drive_id) { RU.setMsg($('#set-msg'), '请先选择可用的 115 网盘', 'err'); return }
    pendingDefaultDir = { drive_id: picked.drive_id, parent_id: picked.parent_id, label: picked.label || '/' }
    renderDefaultDirDisplay()
    $('#set-default-dir-box').classList.add('hidden')
    RU.setMsg($('#set-msg'), '已选中默认目录，请点下方「保存设置」生效', 'warn')
  })

  $('#set-default-dir-clear').addEventListener('click', function () {
    pendingDefaultDir = { drive_id: 0, parent_id: '0', label: '' }
    renderDefaultDirDisplay()
    $('#set-default-dir-box').classList.add('hidden')
  })

  $('#set-save').addEventListener('click', function () {
    var body = {}
    Object.keys(FIELDS).forEach(function (k) {
      var v = $(FIELDS[k]).value
      body[k] = (k === 'relay_url' || k === 'default_tab') ? v.trim() : Number(v)
    })
    body.default_receive_drive_id = pendingDefaultDir.drive_id
    body.default_receive_parent_id = pendingDefaultDir.parent_id
    body.default_receive_target_label = pendingDefaultDir.label
    var tok = $('#set-group-token').value.trim()
    if (tok) body.group_create_token = tok
    if ($('#set-group-token-clear').checked) body.group_create_token_clear = true
    RU.api('PUT', '/settings', body)
      .then(function (res) {
        applySettingsToForm(res.settings)
        // P0-05：默认 Relay 变化时通知群组页清空建群口令并刷新表单记录的 Relay origin
        if (window.RUGroups && typeof RUGroups.relayChanged === 'function') RUGroups.relayChanged(res.settings.relay_url)
        RU.setMsg($('#set-msg'), '设置已保存', 'ok')
      })
      .catch(function (err) { RU.setMsg($('#set-msg'), err.message, 'err') })
  })

  $('#in-wh-copy-url').addEventListener('click', function () {
    var v = $('#in-wh-endpoint').value
    if (v) RU.copyText(v)
  })

  $('#in-wh-copy-token').addEventListener('click', function () {
    var v = $('#in-wh-new-token').value
    if (v) RU.copyText(v)
  })

  $('#in-wh-rotate').addEventListener('click', function () {
    if ($('#in-wh-token-state').textContent.indexOf('已生成') >= 0
      && !window.confirm('重置后旧密钥立即失效，外部调用方需要同步更换。确定生成新密钥？')) return
    RU.api('POST', '/inbox/webhook-token', {})
      .then(function (res) {
        $('#in-wh-new-token').value = res.token || ''
        $('#in-wh-new-token-box').classList.remove('hidden')
        if (res.config) applyInbox(res.config)
        RU.setMsg($('#in-msg'), '已生成新密钥，请立即复制保存（刷新页面后不再显示明文）', 'ok')
      })
      .catch(function (err) { RU.setMsg($('#in-msg'), err.message, 'err') })
  })

  $('#in-save').addEventListener('click', function () {
    var body = {
      telegram: {
        enabled: $('#in-tg-en').checked,
        token: $('#in-tg-token').value.trim(),
        api_base: $('#in-tg-api').value.trim(),
        allowed_users: $('#in-tg-users').value.trim(),
        reply_result: $('#in-tg-reply').checked,
      },
      webhook: {
        enabled: $('#in-wh-en').checked,
        notify_telegram: $('#in-wh-notify-tg').checked,
        notify_url: $('#in-wh-notify-url').value.trim(),
      },
    }
    RU.api('PUT', '/inbox', body)
      .then(function (res) {
        applyInbox(res)
        RU.setMsg($('#in-msg'), '个人外部接收设置已保存', 'ok')
      })
      .catch(function (err) { RU.setMsg($('#in-msg'), err.message, 'err') })
  })

  $('#in-test').addEventListener('click', function () {
    RU.setMsg($('#in-msg'), '正在发送测试…')
    RU.api('POST', '/inbox/test', {})
      .then(function (res) {
        RU.setMsg($('#in-msg'), '测试成功（' + ((res && res.channels) || []).join('、') + '）', 'ok')
      })
      .catch(function (err) { RU.setMsg($('#in-msg'), err.message, 'err') })
  })

  $('#gn-save').addEventListener('click', function () {
    var body = {
      telegram: {
        enabled: $('#gn-tg-en').checked,
        token: $('#gn-tg-token').value.trim(),
        chat_id: $('#gn-tg-chat').value.trim(),
        api_base: $('#gn-tg-api').value.trim(),
      },
      webhook: {
        enabled: $('#gn-wh-en').checked,
        url: $('#gn-wh-url').value.trim(),
      },
    }
    RU.api('PUT', '/group-notify', body)
      .then(function (res) { applyNotify(res); RU.setMsg($('#gn-msg'), '个人通知设置已保存', 'ok') })
      .catch(function (err) { RU.setMsg($('#gn-msg'), err.message, 'err') })
  })

  $('#gn-test').addEventListener('click', function () {
    RU.setMsg($('#gn-msg'), '正在发送测试通知…')
    RU.api('POST', '/group-notify/test', {})
      .then(function () { RU.setMsg($('#gn-msg'), '测试通知已发送', 'ok') })
      .catch(function (err) { RU.setMsg($('#gn-msg'), err.message, 'err') })
  })

  $('#set-test').addEventListener('click', function () {
    var url = $('#set-relay').value.trim()
    if (!url) { RU.setMsg($('#set-msg'), '请先填写 Relay 地址', 'err'); return }
    RU.setMsg($('#set-msg'), '正在连接…')
    // 测试未配置的内网 / 局域网 Relay：后端返回 400 + can_allow_private，需用户二次确认后带 allow_private 重试
    function canAllowPrivate(err) {
      var d = (err && err.data) || {}
      return err && err.status === 400 && (d.can_allow_private === true || !!(d.extra && d.extra.can_allow_private === true))
    }
    function test(allowPrivate) {
      var body = { relay_url: url }
      if (allowPrivate) body.allow_private = true
      return RU.api('POST', '/settings/test-relay', body)
    }
    test(false).catch(function (err) {
      if (!canAllowPrivate(err)) throw err
      var ok = window.confirm('这是一个局域网 / 内网地址的 Relay（' + url + '）。\n\n' +
        '只有在你确认它是自己或可信的人部署的时，才应允许连接：测试时插件会访问你本机所在网络里的这个地址。\n\n确定允许测试这个局域网地址？')
      if (!ok) { var e = new Error('已取消：未允许测试局域网地址'); e.cancelled = true; throw e }
      RU.setMsg($('#set-msg'), '正在连接局域网 Relay…')
      return test(true)
    }).then(function (res) {
      RU.setMsg($('#set-msg'), '连接成功：' + String((res && res.relay_url) || url), 'ok')
    }).catch(function (err) { RU.setMsg($('#set-msg'), err.message, err.cancelled ? 'warn' : 'err') })
  })

  // ── 初始化 ──

  DriveCat.onInit(function (ctx) {
    if (started) return
    started = true
    if (ctx && ctx.position === 'dashboard.widget') {
      document.body.classList.add('widget-mode')
      var full = $('#full-view')
      var wv = $('#widget-view')
      if (full) full.classList.add('hidden')
      if (wv) {
        wv.classList.remove('hidden')
        if (window.RUWidget) window.RUWidget.mount(wv)
      }
      return
    }
    if (window.DriveCatDropdown) DriveCatDropdown.enhance($('#set-default-tab'))
    function getDefaultTarget() {
      var did = Number(currentSettings.default_receive_drive_id) || 0
      if (!did) return null
      return {
        drive_id: did,
        parent_id: String(currentSettings.default_receive_parent_id || '0'),
        label: String(currentSettings.default_receive_target_label || ''),
      }
    }
    RU.ReceiveForm($('#receive-form'), { onTask: onTask, getDefaultTarget: getDefaultTarget })
    RU.ReceiveForm($('#codes-import'), {
      label: '粘贴分享码（每行一条）', rows: 6, placeholder: '115://名称|大小|SHA1[|preid]',
      getDefaultTarget: getDefaultTarget,
      onTask: function (task) { onTask(task); DriveCat.toast('已开始导入，可在「接收秒传」查看进度', 'success') },
    })
    tasks = RU.TaskList($('#task-list'))
    // 群组 Tab（ui/groups.js）：从群秒存建任务后刷新「接收秒传」的任务列表
    if (window.RUGroups) RUGroups.init($('#groups-root'), { onTask: onTask })
    RU.api('GET', '/settings')
      .then(function (res) {
        applySettingsToForm(res.settings)
        var tab = res.settings && res.settings.default_tab
        if (tab && tab !== 'shares' && $('#panel-' + tab)) {
          showTab(tab)
        } else {
          loadShares()
        }
      })
      .catch(function () { loadShares() })
  })
})()
