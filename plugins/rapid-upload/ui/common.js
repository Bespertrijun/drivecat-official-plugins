/**
 * 115 秒传插件 — 共享前端组件（主页 / 右键分享 / 右键导入共用）。
 *
 * 所有来自分享清单的文字（标题、路径）都来自不可信的分享方，一律转义后再插入 DOM。
 */
;(function () {
  'use strict'

  // ── 基础工具 ──

  // 走 SDK 的 DriveCat.fetch：带插件令牌，令牌过期（401）时自动向宿主换新令牌重试一次
  function api(method, path, body) {
    return DriveCat.fetch('/rapid' + path, {
      method: method,
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    }).then(function (r) {
      return r.text().then(function (text) {
        var data = null
        try { data = text ? JSON.parse(text) : null } catch (_) { data = null }
        if (!r.ok) {
          var msg
          if (data && typeof data.detail === 'string') msg = data.detail
          else if (r.status === 422) msg = '请求参数不对'
          else if (r.status === 401) msg = '登录已过期，请刷新页面'
          else msg = '请求失败（HTTP ' + r.status + '）'
          var err = new Error(msg)
          err.status = r.status
          err.data = data || {}
          throw err
        }
        return data
      })
    })
  }

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    })
  }

  function fmtSize(n) {
    n = Number(n) || 0
    var units = ['B', 'KB', 'MB', 'GB', 'TB']
    var i = 0
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++ }
    return (i === 0 ? n : n.toFixed(n >= 100 ? 0 : n >= 10 ? 1 : 2)) + ' ' + units[i]
  }

  function fmtTime(ts) {
    if (!ts) return '—'
    var d = new Date(ts * 1000)
    function p(x) { return x < 10 ? '0' + x : '' + x }
    return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes())
  }

  function fmtExpire(ts) {
    if (ts == null) return '长期有效'
    var left = ts - Date.now() / 1000
    if (left <= 0) return '已过期'
    if (left < 3600) return Math.ceil(left / 60) + ' 分钟后过期'
    if (left < 86400) return Math.ceil(left / 3600) + ' 小时后过期'
    return Math.ceil(left / 86400) + ' 天后过期'
  }

  /**
   * 以不可信字符串（清单路径段、文件 / 任务 ID）为键的映射一律用无原型对象：
   * 普通 {} 上 "__proto__"、"constructor"、"toString" 等键会命中 Object.prototype，
   * 导致目录树渲染崩溃或勾选状态错乱。
   */
  function dict() { return Object.create(null) }
  function own(map, key) { return Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined }

  function $(sel, root) { return (root || document).querySelector(sel) }
  function $all(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)) }

  function setMsg(node, text, kind) {
    if (!node) return
    node.textContent = text || ''
    node.classList.add('msg')
    node.classList.remove('err', 'ok', 'warn')
    if (kind) node.classList.add(kind)
  }

  function copyText(text) {
    function fallback() {
      var ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      var ok = false
      try { ok = document.execCommand('copy') } catch (_) { ok = false }
      document.body.removeChild(ta)
      return ok
    }
    var done = function (ok) { DriveCat.toast(ok ? '已复制' : '复制失败，请手动复制', ok ? 'success' : 'warning') }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { done(true) }, function () { done(fallback()) })
    } else {
      done(fallback())
    }
  }

  function randomPassword() {
    var chars = 'abcdefghjkmnpqrstuvwxyz23456789'
    var buf = new Uint32Array(6)
    crypto.getRandomValues(buf)
    var out = ''
    for (var i = 0; i < buf.length; i++) out += chars[buf[i] % chars.length]
    return out
  }

  // ── 预览目录树（带勾选） ──

  function buildTree(items, emptyDirs) {
    var root = { name: '', path: '', dirs: dict(), order: [], files: [], ids: [], empties: [], size: 0, empty: false }
    function dirNode(parts) {
      var node = root
      var path = ''
      parts.forEach(function (seg) {
        path = path ? path + '/' + seg : seg
        if (!node.dirs[seg]) {
          node.dirs[seg] = { name: seg, path: path, dirs: dict(), order: [], files: [], ids: [], empties: [], size: 0, empty: false }
          node.order.push(seg)
        }
        node = node.dirs[seg]
      })
      return node
    }
    items.forEach(function (it) {
      var parts = it.path.split('/')
      var name = parts.pop()
      dirNode(parts).files.push({ id: it.id, name: name, size: it.size, path: it.path })
    })
    ;(emptyDirs || []).forEach(function (p) { dirNode(p.split('/')).empty = true })
    var index = dict()
    ;(function fill(node) {
      node.order.sort()
      node.files.sort(function (a, b) { return a.name < b.name ? -1 : a.name > b.name ? 1 : 0 })
      node.order.forEach(function (k) {
        var child = node.dirs[k]
        fill(child)
        node.ids = node.ids.concat(child.ids)
        node.empties = node.empties.concat(child.empties)
        node.size += child.size
      })
      node.files.forEach(function (f) { node.ids.push(f.id); node.size += f.size })
      if (node.empty) node.empties.push(node.path)
      if (node.path) index[node.path] = node
    })(root)
    return { root: root, index: index }
  }

  function treeHtml(node, depth) {
    var html = ''
    node.order.forEach(function (k) {
      var d = node.dirs[k]
      var info = d.ids.length ? d.ids.length + ' 个文件 · ' + fmtSize(d.size) : '空目录'
      html += '<details' + (depth < 1 ? ' open' : '') + '><summary class="node">' +
        '<span class="caret">▶</span><input type="checkbox" data-dir="' + esc(d.path) + '">' +
        '<span>📁</span><span class="name" title="' + esc(d.path) + '">' + esc(d.name) + '</span>' +
        '<span class="size">' + info + '</span></summary>' +
        '<div class="children">' + treeHtml(d, depth + 1) + '</div></details>'
    })
    node.files.forEach(function (f) {
      html += '<label class="node"><span class="caret"></span><input type="checkbox" data-id="' + esc(f.id) + '">' +
        '<span>📄</span><span class="name" title="' + esc(f.path) + '">' + esc(f.name) + '</span>' +
        '<span class="size">' + fmtSize(f.size) + '</span></label>'
    })
    return html
  }

  function TreeSelect(container, items, emptyDirs, onChange) {
    var tree = buildTree(items, emptyDirs)
    var sel = dict()
    var selDirs = dict()
    tree.root.ids.forEach(function (id) { sel[id] = true })
    tree.root.empties.forEach(function (p) { selDirs[p] = true })
    container.classList.add('tree')
    container.innerHTML = treeHtml(tree.root, 0) || '<div class="empty-state">没有文件</div>'

    function sync() {
      $all('input[data-id]', container).forEach(function (cb) { cb.checked = !!sel[cb.getAttribute('data-id')] })
      $all('input[data-dir]', container).forEach(function (cb) {
        var node = tree.index[cb.getAttribute('data-dir')]
        var total = node.ids.length + node.empties.length
        var on = node.ids.filter(function (id) { return sel[id] }).length +
          node.empties.filter(function (p) { return selDirs[p] }).length
        cb.checked = total > 0 && on === total
        cb.indeterminate = on > 0 && on < total
      })
      if (onChange) onChange(api_)
    }

    container.addEventListener('change', function (e) {
      var cb = e.target
      if (!cb || cb.type !== 'checkbox') return
      if (cb.hasAttribute('data-id')) {
        sel[cb.getAttribute('data-id')] = cb.checked
      } else if (cb.hasAttribute('data-dir')) {
        var node = tree.index[cb.getAttribute('data-dir')]
        node.ids.forEach(function (id) { sel[id] = cb.checked })
        node.empties.forEach(function (p) { selDirs[p] = cb.checked })
      }
      sync()
    })

    var sizes = dict()
    items.forEach(function (it) { sizes[it.id] = it.size })
    var api_ = {
      setAll: function (on) {
        tree.root.ids.forEach(function (id) { sel[id] = on })
        tree.root.empties.forEach(function (p) { selDirs[p] = on })
        sync()
      },
      selectedIds: function () { return tree.root.ids.filter(function (id) { return sel[id] }) },
      selectedEmptyDirs: function () { return tree.root.empties.filter(function (p) { return selDirs[p] }) },
      selectedSize: function () {
        return this.selectedIds().reduce(function (s, id) { return s + (sizes[id] || 0) }, 0)
      },
      allSelected: function () {
        return this.selectedIds().length === tree.root.ids.length &&
          this.selectedEmptyDirs().length === tree.root.empties.length
      },
    }
    sync()
    return api_
  }

  // ── 目录选择器（115 网盘） ──

  function DirPicker(container, opts) {
    opts = opts || {}
    var dirLabel = opts.label || (opts.files ? '选择要导出的文件或目录' : '保存到目录（点击进入子目录，当前所在目录即为目标）')
    var currentPrefix = opts.currentPrefix || '将保存到：'
    var token = (Number(container.__dpGen) || 0) + 1
    container.__dpGen = token
    var alive = true
    var disabled = false
    function active() { return alive && container.__dpGen === token }

    container.innerHTML =
      '<label class="field">目标网盘</label><select class="dp-drive"></select>' +
      '<label class="field">' + esc(dirLabel) + '</label>' +
      '<div class="picker"><div class="crumbs dp-crumbs"></div><div class="dirlist dp-list"></div></div>' +
      (opts.files ? '' : '<div class="hint dp-current" style="margin-top:6px"></div>') +
      '<div class="msg dp-msg"></div>'
    var driveSel = $('.dp-drive', container)
    var crumbs = $('.dp-crumbs', container)
    var list = $('.dp-list', container)
    var currentEl = $('.dp-current', container)
    var msg = $('.dp-msg', container)
    var stack = [{ id: '0', name: '根目录' }]
    var entries = []
    var checked = dict()
    var loadSeq = 0
    var state = 'loading' // loading | ready | error | need_drive

    function displayPath() {
      return '/' + stack.slice(1).map(function (c) { return c.name }).join('/')
    }

    function pathLabel() {
      if (stack.length === 2 && stack[1].synthetic) return ''
      var segs = stack.slice(1).filter(function (c) { return !c.synthetic }).map(function (c) { return c.name })
      return segs.length ? '/' + segs.join('/') : '/'
    }

    function render(emptyText) {
      if (!active()) return
      var driveId = Number(driveSel.value) || 0
      if (currentEl) {
        currentEl.textContent = driveId && driveSel.selectedOptions[0]
          ? currentPrefix + driveSel.selectedOptions[0].textContent + ' ' + displayPath()
          : ''
      }
      crumbs.innerHTML = stack.map(function (c, i) {
        return (i ? '<span class="crumb-sep">/</span>' : '') + '<span class="crumb" data-i="' + i + '">' + esc(c.name) + '</span>'
      }).join('')
      if (!entries.length) {
        list.innerHTML = '<div class="empty">' + esc(emptyText || (opts.files ? '空目录' : '没有子目录')) + '</div>'
      } else {
        list.innerHTML = entries.map(function (e, i) {
          var box = opts.files ? '<input type="checkbox" data-pick="' + i + '"' + (checked[e.id] ? ' checked' : '') + (disabled ? ' disabled' : '') + '>' : ''
          return '<div class="entry" data-i="' + i + '">' + box + '<span>' + (e.is_dir ? '📁' : '📄') + '</span>' +
            '<span class="name">' + esc(e.name) + '</span>' +
            (e.is_dir ? '' : '<span class="hint">' + fmtSize(e.size) + '</span>') + '</div>'
        }).join('')
      }
      if (window.DriveCat && typeof DriveCat.resize === 'function') DriveCat.resize()
    }

    function load() {
      if (!active()) return Promise.resolve()
      var seq = ++loadSeq
      var driveId = Number(driveSel.value)
      checked = dict()
      if (!driveId) {
        state = 'need_drive'
        entries = []
        render(opts.requireExplicitDrive ? '请先选择目标网盘' : '')
        return Promise.resolve()
      }
      state = 'loading'
      if (currentEl) currentEl.textContent = ''
      list.innerHTML = '<div class="empty">加载中…</div>'
      setMsg(msg, '')
      var cur = stack[stack.length - 1]
      return api('GET', '/drives/' + driveId + '/browse?parent_id=' + encodeURIComponent(cur.id) + (opts.files ? '&files=true' : ''))
        .then(function (res) { if (!active() || seq !== loadSeq) return; state = 'ready'; entries = res.items || []; render() })
        .catch(function (err) { if (!active() || seq !== loadSeq) return; state = 'error'; entries = []; render('目录加载失败'); setMsg(msg, err.message, 'err') })
    }

    crumbs.addEventListener('click', function (e) {
      if (!active() || disabled) return
      var i = e.target.getAttribute && e.target.getAttribute('data-i')
      if (i == null) return
      stack = stack.slice(0, Number(i) + 1)
      load()
    })
    list.addEventListener('click', function (e) {
      if (!active() || disabled) return
      if (e.target.hasAttribute && e.target.hasAttribute('data-pick')) {
        var item = entries[Number(e.target.getAttribute('data-pick'))]
        checked[item.id] = e.target.checked
        return
      }
      var row = e.target.closest && e.target.closest('.entry')
      if (!row) return
      var entry = entries[Number(row.getAttribute('data-i'))]
      if (entry && entry.is_dir) { stack.push({ id: entry.id, name: entry.name }); load() }
    })
    driveSel.addEventListener('change', function () {
      if (!active() || disabled) return
      stack = [{ id: '0', name: '根目录' }]
      load()
    })

    var ready = api('GET', '/drives').then(function (res) {
      if (!active()) return
      var drives = (res.drives || []).filter(function (d) { return d.is_active })
      driveSel.innerHTML = drives.length
        ? drives.map(function (d) { return '<option value="' + d.id + '">' + esc(d.name) + '</option>' }).join('')
        : '<option value="">没有可用的 115 网盘</option>'
      var initDrive = Number(opts.initialDriveId) || 0
      if (initDrive > 0) {
        if (drives.some(function (d) { return Number(d.id) === initDrive })) {
          driveSel.value = String(initDrive)
          var initPid = opts.initialParentId != null ? String(opts.initialParentId) : '0'
          var initLbl = String(opts.initialLabel || '').trim().replace(/^\/+/, '').replace(/\/+$/, '')
          if (initPid && initPid !== '0') {
            stack = [{ id: '0', name: '根目录' }, { id: initPid, name: initLbl || ('目录 #' + initPid), synthetic: !initLbl }]
          }
        } else if (opts.requireExplicitDrive) {
          state = 'need_drive'
          if (drives.length) driveSel.insertAdjacentHTML('afterbegin', '<option value="" selected disabled>请选择网盘</option>')
          entries = []
          render(drives.length ? '请先选择目标网盘' : '没有可用的 115 网盘')
          setMsg(msg, '原网盘不可用，请重新选择目标网盘', 'warn')
          return
        }
      }
      return load()
    }).catch(function (err) { if (active()) { state = 'error'; setMsg(msg, err.message, 'err') } })

    return {
      ready: ready,
      destroy: function () {
        alive = false
        loadSeq++
        if (container.__dpGen === token) container.__dpGen = token + 1
      },
      setDisabled: function (flag) {
        disabled = !!flag
        driveSel.disabled = disabled
        $all('input[data-pick]', list).forEach(function (cb) { cb.disabled = disabled })
      },
      get: function () {
        var cur = stack[stack.length - 1]
        var driveId = Number(driveSel.value) || 0
        return {
          drive_id: driveId,
          drive_name: driveId && driveSel.selectedOptions[0] ? driveSel.selectedOptions[0].textContent : '',
          parent_id: cur.id,
          label: pathLabel(),
          state: state,
          ready: state === 'ready' && driveId > 0,
        }
      },
      picked: function () {
        return entries.filter(function (e) { return checked[e.id] })
          .map(function (e) { return { id: e.id, name: e.name, is_dir: e.is_dir } })
      },
    }
  }

  // ── 接收任务卡片 ──

  var ITEM_TEXT = {
    pending: '待处理', success: '成功', skipped: '已存在·跳过', unavailable: '115 无此文件',
    share_offline: '分享方离线', failed: '失败', auth_expired: '登录失效',
  }
  var ITEM_CLASS = { success: 'ok', skipped: 'ok', unavailable: 'warn', share_offline: 'warn', failed: 'err', auth_expired: 'err', pending: '' }
  var TASK_TEXT = {
    queued: ['排队中', 'info'], running: ['进行中', 'info'], done: ['已完成', 'ok'], cancelled: ['已取消', ''],
    interrupted: ['已中断', 'warn'], auth_expired: ['登录失效·已暂停', 'err'], failed: ['失败', 'err'],
  }

  function isActive(task) { return task.status === 'queued' || task.status === 'running' }

  function taskHtml(task, detail, compact) {
    var c = task.counts || {}
    var total = task.total || 0
    var done = total - (c.pending || 0)
    var pct = total ? Math.round(done * 100 / total) : 100
    var st = own(TASK_TEXT, task.status) || [esc(task.status), '']
    var retryable = (c.failed || 0) + (c.share_offline || 0) + (c.auth_expired || 0) + (c.pending || 0)
    var counts = ['success', 'skipped', 'unavailable', 'share_offline', 'failed', 'auth_expired', 'pending']
      .filter(function (k) { return c[k] })
      .map(function (k) { return '<span class="badge ' + (ITEM_CLASS[k] || '') + '">' + ITEM_TEXT[k] + ' ' + c[k] + '</span>' })
      .join('')
    var target = (task.target && (task.target.label || '')) || ''
    var html = '<div class="card task" data-task="' + esc(task.id) + '">' +
      '<div class="card-head"><span class="card-title">' + esc(task.title || '秒传任务') + '</span>' +
      '<span class="badge ' + st[1] + '">' + st[0] + '</span></div>' +
      '<div class="meta"><span>' + (task.kind === 'legacy' ? '旧分享码' : 'Relay：' + esc(task.relay_host || '')) + '</span>' +
      '<span>保存到：' + esc((task.target && task.target.drive_name) || '') + ' ' + esc(target) + '</span>' +
      '<span>' + total + ' 个文件 · ' + fmtSize(task.total_size) + '</span><span>' + fmtTime(task.created_at) + '</span></div>' +
      '<div class="bar"><div style="width:' + pct + '%"></div></div>' +
      '<div class="counts">' + counts + '</div>' +
      (task.message ? '<div class="msg ' + (task.status === 'done' ? '' : 'warn') + '">' + esc(task.message) + '</div>' : '') +
      ((task.warnings || []).length ? '<div class="msg warn">' + esc(task.warnings.slice(0, 3).join('；')) + '</div>' : '') +
      (task.status === 'running' && (task.current || []).length ? '<div class="hint">正在处理：' + esc(task.current.join('、')) + '</div>' : '') +
      '<div class="row">' +
      (isActive(task) ? '<button class="btn small danger" data-act="cancel">取消</button>' : '') +
      (!isActive(task) && retryable ? '<button class="btn small primary" data-act="retry">' + (c.pending ? '继续' : '重试失败项') + '</button>' : '') +
      '<button class="btn small" data-act="detail">' + (detail ? '收起明细' : '查看明细') + '</button>' +
      (!isActive(task) && !compact ? '<button class="btn small danger" data-act="delete">删除记录</button>' : '') +
      '</div>'
    if (detail && detail.items) {
      var shown = detail.items.filter(function (i) { return i.status !== 'success' }).slice(0, 300)
      html += '<div class="itemlist">' + (shown.length ? shown.map(function (i) {
        return '<div class="it"><span class="badge ' + (own(ITEM_CLASS, i.status) || '') + '">' + (own(ITEM_TEXT, i.status) || esc(i.status)) + '</span>' +
          '<span class="p">' + esc(i.path) + '</span><span class="m">' + esc(i.message || '') + '</span></div>'
      }).join('') : '<div class="hint">全部成功</div>') + '</div>'
    }
    return html + '</div>'
  }

  /** 任务列表：有进行中的任务时 1.5 秒刷新一次。opts.only = 只显示该任务。 */
  function TaskList(container, opts) {
    opts = opts || {}
    var expanded = dict()
    var details = dict()
    var timer = null
    var stopped = false

    function render(tasks) {
      if (!tasks.length) {
        container.innerHTML = opts.only ? '' : '<div class="empty-state">还没有接收任务</div>'
        return
      }
      container.innerHTML = tasks.map(function (t) {
        return taskHtml(t, expanded[t.id] ? details[t.id] : null, !!opts.only)
      }).join('')
    }

    function refresh() {
      clearTimeout(timer)
      if (stopped) return Promise.resolve()
      var p = opts.only
        ? api('GET', '/receive/tasks/' + opts.only).then(function (t) { details[t.id] = t; return [t] })
        : api('GET', '/receive/tasks').then(function (res) { return res.tasks || [] })
      return p.then(function (tasks) {
        var jobs = tasks.filter(function (t) { return expanded[t.id] && !opts.only }).map(function (t) {
          return api('GET', '/receive/tasks/' + t.id).then(function (d) { details[t.id] = d })
        })
        return Promise.all(jobs).then(function () {
          render(tasks)
          if (opts.onUpdate) opts.onUpdate(tasks)
          var active = tasks.some(isActive)
          timer = setTimeout(refresh, active ? 1500 : 10000)
        })
      }).catch(function (err) {
        container.innerHTML = '<div class="msg err">' + esc(err.message) + '</div>'
        timer = setTimeout(refresh, 5000)
      })
    }

    container.addEventListener('click', function (e) {
      var btn = e.target.closest && e.target.closest('[data-act]')
      if (!btn) return
      var id = btn.closest('[data-task]').getAttribute('data-task')
      var act = btn.getAttribute('data-act')
      if (act === 'detail') {
        expanded[id] = !expanded[id]
        refresh()
        return
      }
      if (act === 'delete' && !window.confirm('删除这条任务记录？已存到网盘的文件不受影响。')) return
      btn.disabled = true
      var call = act === 'delete'
        ? api('DELETE', '/receive/tasks/' + id)
        : api('POST', '/receive/tasks/' + id + '/' + act)
      call.then(refresh).catch(function (err) { DriveCat.toast(err.message, 'error'); btn.disabled = false })
    })

    refresh()
    return { refresh: refresh, stop: function () { stopped = true; clearTimeout(timer) } }
  }

  // ── 接收表单：链接 / 旧分享码 → 预览 → 选择 → 开始 ──

  function ReceiveForm(container, opts) {
    opts = opts || {}
    container.innerHTML =
      '<label class="field">' + esc(opts.label || '分享链接（也可以粘贴旧 115:// 分享码，每行一条）') + '</label>' +
      '<textarea class="rf-text" rows="' + (opts.rows || 3) + '" placeholder="' + esc(opts.placeholder ||
        'https://relay.example.com/s/xxxxxxxxxxxx#k=…\ndc115://xxxxxxxxxxxx#…\n115://名称|大小|SHA1[|preid]') + '"></textarea>' +
      '<div class="rf-pwd-row hidden"><label class="field">提取码</label><input type="text" class="rf-pwd" autocomplete="off" placeholder="这个分享需要提取码"></div>' +
      '<div class="row"><button class="btn primary rf-parse">解析</button></div>' +
      '<div class="msg rf-msg"></div>' +
      '<div class="rf-preview hidden">' +
      '<div class="card"><div class="card-head"><span class="card-title rf-title"></span><span class="rf-online"></span></div>' +
      '<div class="meta rf-meta"></div><div class="msg warn rf-errors hidden"></div>' +
      '<div class="row"><label><input type="checkbox" class="rf-all" checked> 全选</label><span class="hint rf-count"></span></div>' +
      '<div class="tree rf-tree"></div></div>' +
      '<div class="rf-target"></div>' +
      '<div class="row end"><button class="btn primary rf-start">开始秒存</button></div>' +
      '</div>'
    var text = $('.rf-text', container)
    var pwdRow = $('.rf-pwd-row', container)
    var pwd = $('.rf-pwd', container)
    var msg = $('.rf-msg', container)
    var preview = $('.rf-preview', container)
    var picker = null
    var tree = null
    var lastText = ''

    if (opts.fixedTarget) {
      $('.rf-target', container).innerHTML = '<div class="hint">保存到：' + esc(opts.fixedTarget.label || '') + '</div>'
    }

    function reset() { preview.classList.add('hidden'); tree = null }
    text.addEventListener('input', function () { if (text.value.trim() !== lastText) reset() })

    function parse() {
      var value = text.value.trim()
      if (!value) { setMsg(msg, '请先粘贴分享链接或分享码', 'err'); return }
      lastText = value
      setMsg(msg, '解析中…')
      reset()
      var btn = $('.rf-parse', container)
      btn.disabled = true
      api('POST', '/receive/preview', { text: value, password: pwd.value })
        .then(function (res) {
          if (res.need_password) {
            pwdRow.classList.remove('hidden')
            setMsg(msg, '这个分享需要提取码（Relay：' + res.relay_host + '）', 'warn')
            pwd.focus()
            return
          }
          showPreview(res)
          setMsg(msg, '')
        })
        .catch(function (err) {
          if (err.data && err.data.need_password) pwdRow.classList.remove('hidden')
          setMsg(msg, err.message, 'err')
        })
        .then(function () { btn.disabled = false; DriveCat.resize() })
    }

    function showPreview(res) {
      preview.classList.remove('hidden')
      $('.rf-title', container).textContent = res.title || (res.kind === 'legacy' ? '旧分享码' : '未命名分享')
      var online = $('.rf-online', container)
      if (res.kind === 'legacy') {
        online.innerHTML = '<span class="badge">旧分享码 · 无 Relay</span>'
      } else {
        online.innerHTML = res.online
          ? '<span class="badge ok">分享方在线</span>'
          : '<span class="badge warn">分享方离线</span>'
      }
      var meta = [res.file_count + ' 个文件', fmtSize(res.total_size)]
      if (res.kind !== 'legacy') {
        meta.unshift('Relay：' + res.relay_host)
        meta.push(fmtExpire(res.expire_at))
        if (res.has_pwd) meta.push('有提取码')
      } else {
        meta.push('只能直接秒传或用整文件 / preid 应答；115 要求随机区间校验的文件会失败')
      }
      $('.rf-meta', container).innerHTML = meta.map(function (m) { return '<span>' + esc(m) + '</span>' }).join('')
      var errBox = $('.rf-errors', container)
      if (res.error_count) {
        errBox.classList.remove('hidden')
        errBox.textContent = res.error_count + ' 行无法解析，已忽略：' + res.errors.slice(0, 5).map(function (e) {
          return '第 ' + e.line + ' 行 ' + e.message
        }).join('；') + (res.error_count > 5 ? '…' : '')
      } else {
        errBox.classList.add('hidden')
      }
      var countEl = $('.rf-count', container)
      var allBox = $('.rf-all', container)
      tree = TreeSelect($('.rf-tree', container), res.items, res.empty_dirs, function (t) {
        countEl.textContent = '已选 ' + t.selectedIds().length + ' / ' + res.file_count + ' 个文件 · ' + fmtSize(t.selectedSize())
        allBox.checked = t.allSelected()
      })
      allBox.onchange = function () { tree.setAll(allBox.checked) }
      if (!opts.fixedTarget && !picker) picker = DirPicker($('.rf-target', container))
    }

    function start() {
      if (!tree) return
      var target = opts.fixedTarget || (picker && picker.get())
      if (!target || !target.drive_id) { setMsg(msg, '请选择目标网盘', 'err'); return }
      var ids = tree.selectedIds()
      var dirs = tree.selectedEmptyDirs()
      if (!ids.length && !dirs.length) { setMsg(msg, '请至少勾选一个文件', 'err'); return }
      var body = {
        text: lastText, password: pwd.value, drive_id: target.drive_id, parent_id: target.parent_id,
        target_label: target.label || '',
      }
      if (!tree.allSelected()) { body.selected_item_ids = ids; body.selected_empty_dirs = dirs }
      var btn = $('.rf-start', container)
      btn.disabled = true
      setMsg(msg, '正在创建任务…')
      api('POST', '/receive/tasks', body)
        .then(function (task) {
          setMsg(msg, '已开始在后台秒存', 'ok')
          reset()
          if (opts.onTask) opts.onTask(task)
        })
        .catch(function (err) { setMsg(msg, err.message, 'err') })
        .then(function () { btn.disabled = false })
    }

    $('.rf-parse', container).addEventListener('click', parse)
    $('.rf-start', container).addEventListener('click', start)
    pwd.addEventListener('keydown', function (e) { if (e.key === 'Enter') parse() })
    return { parse: parse, setText: function (v) { text.value = v } }
  }

  window.RU = {
    api: api, esc: esc, fmtSize: fmtSize, fmtTime: fmtTime, fmtExpire: fmtExpire, $: $, $all: $all,
    setMsg: setMsg, copyText: copyText, randomPassword: randomPassword,
    TreeSelect: TreeSelect, DirPicker: DirPicker, TaskList: TaskList, ReceiveForm: ReceiveForm, taskHtml: taskHtml,
  }
})()
