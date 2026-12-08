/**
 * 115 秒传插件主页：我的分享 / 接收秒传 / 旧分享码 / 设置。
 */
;(function () {
  'use strict'

  var $ = RU.$
  var esc = RU.esc
  var started = false
  var tasks = null
  var exportPicker = null
  var shareTimer = null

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
      '<span class="badge ' + st[1] + '">' + st[0] + '</span>' + online + '</div>' +
      '<div class="meta"><span>' + s.file_count + ' 个文件 · ' + RU.fmtSize(s.total_size) + '</span>' +
      '<span>创建于 ' + RU.fmtTime(s.created_at) + '</span><span>' + RU.fmtExpire(s.expire_at) + '</span>' +
      '<span>已应答校验 ' + quota + '</span>' + (s.password ? '<span>提取码：<b class="mono">' + esc(s.password) + '</b></span>' : '') +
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
  }

  function loadSettings() {
    return RU.api('GET', '/settings').then(function (res) {
      Object.keys(FIELDS).forEach(function (k) { $(FIELDS[k]).value = res.settings[k] })
    }).catch(function (err) { RU.setMsg($('#set-msg'), err.message, 'err') })
  }

  $('#set-save').addEventListener('click', function () {
    var body = {}
    Object.keys(FIELDS).forEach(function (k) {
      var v = $(FIELDS[k]).value
      body[k] = k === 'relay_url' ? v.trim() : Number(v)
    })
    RU.api('PUT', '/settings', body)
      .then(function (res) {
        $('#set-relay').value = res.settings.relay_url
        RU.setMsg($('#set-msg'), '设置已保存', 'ok')
      })
      .catch(function (err) { RU.setMsg($('#set-msg'), err.message, 'err') })
  })

  $('#set-test').addEventListener('click', function () {
    var url = $('#set-relay').value.trim()
    if (!url) { RU.setMsg($('#set-msg'), '请先填写 Relay 地址', 'err'); return }
    RU.setMsg($('#set-msg'), '正在连接…')
    RU.api('POST', '/settings/test-relay', { relay_url: url })
      .then(function (res) { RU.setMsg($('#set-msg'), '连接成功：' + res.relay_url, 'ok') })
      .catch(function (err) { RU.setMsg($('#set-msg'), err.message, 'err') })
  })

  // ── 初始化 ──

  DriveCat.onInit(function () {
    if (started) return
    started = true
    RU.ReceiveForm($('#receive-form'), { onTask: onTask })
    RU.ReceiveForm($('#codes-import'), {
      label: '粘贴分享码（每行一条）', rows: 6, placeholder: '115://名称|大小|SHA1[|preid]',
      onTask: function (task) { onTask(task); DriveCat.toast('已开始导入，可在「接收秒传」查看进度', 'success') },
    })
    tasks = RU.TaskList($('#task-list'))
    loadShares()
  })
})()
