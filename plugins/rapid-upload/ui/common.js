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

  // ── 预览目录树（迭代建树 + O(1) 计数 + 固定行高虚拟滚动） ──

  var TREE_ROW_H = 28
  var TREE_OVERSCAN = 12
  var TREE_EXPAND_ALL_MAX = 200

  function buildTree(items, emptyDirs) {
    function makeDir(name, path, parent) {
      return {
        name: name, path: path, parent: parent, dirs: dict(), order: [], files: [],
        empty: false, fileCount: 0, emptyCount: 0, size: 0,
        selFiles: 0, selEmpties: 0, selSize: 0,
      }
    }
    var root = makeDir('', '', null)
    var index = dict()
    function dirNode(parts) {
      var node = root
      var path = ''
      for (var i = 0; i < parts.length; i++) {
        var seg = parts[i]
        path = path ? path + '/' + seg : seg
        var child = node.dirs[seg]
        if (!child) {
          child = makeDir(seg, path, node)
          node.dirs[seg] = child
          node.order.push(seg)
          index[path] = child
        }
        node = child
      }
      return node
    }
    for (var i = 0; i < items.length; i++) {
      var it = items[i]
      var parts = it.path.split('/')
      var name = parts.pop()
      var parent = dirNode(parts)
      parent.files.push({ id: it.id, name: name, size: it.size, path: it.path, parent: parent })
    }
    var eList = emptyDirs || []
    for (var j = 0; j < eList.length; j++) {
      dirNode(eList[j].split('/')).empty = true
    }

    // 迭代先序排序 + 后序汇总，零递归、零 concat 复制
    var post = []
    var stack = [root]
    while (stack.length) {
      var node = stack.pop()
      node.order.sort()
      node.files.sort(function (a, b) { return a.name < b.name ? -1 : a.name > b.name ? 1 : 0 })
      post.push(node)
      for (var k = node.order.length - 1; k >= 0; k--) {
        stack.push(node.dirs[node.order[k]])
      }
    }
    for (var p = post.length - 1; p >= 0; p--) {
      var cur = post[p]
      var fc = cur.files.length
      var ec = cur.empty ? 1 : 0
      var sz = 0
      for (var fi = 0; fi < cur.files.length; fi++) sz += cur.files[fi].size
      for (var di = 0; di < cur.order.length; di++) {
        var ch = cur.dirs[cur.order[di]]
        fc += ch.fileCount
        ec += ch.emptyCount
        sz += ch.size
      }
      cur.fileCount = fc
      cur.emptyCount = ec
      cur.size = sz
    }

    // 单遍先序收集规范顺序的 ids / empties 与文件查找表
    var allIds = []
    var allEmpties = []
    var fileById = dict()
    var walk = [root]
    while (walk.length) {
      var cur2 = walk.pop()
      if (cur2._afterDirs) {
        var dnode = cur2.node
        for (var fi2 = 0; fi2 < dnode.files.length; fi2++) {
          var f = dnode.files[fi2]
          allIds.push(f.id)
          fileById[f.id] = f
        }
        if (dnode.empty) allEmpties.push(dnode.path)
        continue
      }
      walk.push({ _afterDirs: true, node: cur2 })
      for (var di2 = cur2.order.length - 1; di2 >= 0; di2--) {
        walk.push(cur2.dirs[cur2.order[di2]])
      }
    }
    return { root: root, index: index, allIds: allIds, allEmpties: allEmpties, fileById: fileById, post: post }
  }

  function TreeSelect(container, items, emptyDirs, onChange) {
    if (typeof container.__ruTreeDestroy === 'function') container.__ruTreeDestroy()
    var tree = buildTree(items, emptyDirs)
    var sel = dict()
    var selDirs = dict()
    var expanded = dict()
    var expandAll = (tree.allIds.length + tree.allEmpties.length) <= TREE_EXPAND_ALL_MAX

    // 初始全选（O(N)）
    for (var i = 0; i < tree.allIds.length; i++) sel[tree.allIds[i]] = true
    for (var j = 0; j < tree.allEmpties.length; j++) selDirs[tree.allEmpties[j]] = true
    for (var p = 0; p < tree.post.length; p++) {
      var dn = tree.post[p]
      dn.selFiles = dn.fileCount
      dn.selEmpties = dn.emptyCount
      dn.selSize = dn.size
      if (dn.path && (expandAll || dn.parent === tree.root)) expanded[dn.path] = true
    }

    container.classList.add('tree')
    container.scrollTop = 0

    var visible = []
    var lastStart = -1
    var lastEnd = -1
    var rafId = 0
    var destroyed = false
    var inner = null
    var rowsEl = null

    if (!tree.root.order.length && !tree.root.files.length) {
      container.innerHTML = '<div class="empty-state">没有文件</div>'
    } else {
      container.innerHTML = '<div class="vtree-inner"><div class="vtree-rows"></div></div>'
      inner = container.firstChild
      rowsEl = inner.firstChild
    }

    function rebuildVisible() {
      visible = []
      var stack = [{ node: tree.root, depth: -1 }]
      while (stack.length) {
        var cur = stack.pop()
        var n = cur.node
        var childDepth = cur.depth + 1
        // 先压文件再压目录，使弹出顺序为「目录在前、文件在后」
        for (var fi = n.files.length - 1; fi >= 0; fi--) {
          stack.push({ isFile: true, file: n.files[fi], depth: childDepth })
        }
        for (var di = n.order.length - 1; di >= 0; di--) {
          stack.push({ isDir: true, node: n.dirs[n.order[di]], depth: childDepth })
        }
        while (stack.length && (stack[stack.length - 1].isFile || stack[stack.length - 1].isDir)) {
          var item = stack.pop()
          if (item.isFile) {
            visible.push(item)
          } else {
            var d = item.node
            var hasChildren = d.order.length > 0 || d.files.length > 0
            visible.push({ isDir: true, node: d, depth: item.depth, hasChildren: hasChildren })
            if (hasChildren && expanded[d.path]) {
              stack.push({ node: d, depth: item.depth })
              break
            }
          }
        }
      }
      if (inner) {
        var totalH = visible.length * TREE_ROW_H
        inner.style.height = totalH + 'px'
        var maxTop = Math.max(0, totalH - (container.clientHeight || 340))
        if (container.scrollTop > maxTop) container.scrollTop = maxTop
      }
    }

    function rowHtml(row) {
      var pad = 6 + row.depth * 18
      if (row.isDir) {
        var d = row.node
        var info = d.fileCount ? d.fileCount + ' 个文件 · ' + fmtSize(d.size) : '空目录'
        var isOpen = row.hasChildren && !!expanded[d.path]
        var a11y = row.hasChildren ? ' role="button" tabindex="0" aria-expanded="' + (isOpen ? 'true' : 'false') + '"' : ''
        return '<div class="node dir-node' + (isOpen ? ' open' : '') + '" data-toggle="' + esc(d.path) + '"' + a11y + ' style="padding-left:' + pad + 'px">' +
          '<span class="caret">' + (row.hasChildren ? '▶' : '') + '</span>' +
          '<input type="checkbox" data-dir="' + esc(d.path) + '">' +
          '<span>📁</span><span class="name" title="' + esc(d.path) + '">' + esc(d.name) + '</span>' +
          '<span class="size">' + info + '</span></div>'
      }
      var f = row.file
      return '<label class="node" style="padding-left:' + pad + 'px">' +
        '<span class="caret"></span>' +
        '<input type="checkbox" data-id="' + esc(f.id) + '">' +
        '<span>📄</span><span class="name" title="' + esc(f.path) + '">' + esc(f.name) + '</span>' +
        '<span class="size">' + fmtSize(f.size) + '</span></label>'
    }

    function syncMountedChecks() {
      if (!rowsEl) return
      $all('input[data-id]', rowsEl).forEach(function (cb) {
        cb.checked = !!sel[cb.getAttribute('data-id')]
        cb.indeterminate = false
      })
      $all('input[data-dir]', rowsEl).forEach(function (cb) {
        var node = tree.index[cb.getAttribute('data-dir')]
        if (!node) return
        var total = node.fileCount + node.emptyCount
        var on = node.selFiles + node.selEmpties
        cb.checked = total > 0 && on === total
        cb.indeterminate = on > 0 && on < total
      })
    }

    function renderWindow(force) {
      if (destroyed || !rowsEl) return
      var viewH = container.clientHeight || 340
      var top = container.scrollTop || 0
      var start = Math.max(0, Math.floor(top / TREE_ROW_H) - TREE_OVERSCAN)
      var end = Math.min(visible.length, Math.ceil((top + viewH) / TREE_ROW_H) + TREE_OVERSCAN)
      if (!force && start === lastStart && end === lastEnd) return
      lastStart = start
      lastEnd = end
      rowsEl.style.top = (start * TREE_ROW_H) + 'px'
      var html = ''
      for (var i = start; i < end; i++) html += rowHtml(visible[i])
      rowsEl.innerHTML = html
      syncMountedChecks()
    }

    function toggleFile(id, on) {
      var f = tree.fileById[id]
      if (!f || !!sel[id] === on) return
      sel[id] = on
      var delta = on ? 1 : -1
      var dSize = delta * f.size
      for (var p = f.parent; p; p = p.parent) {
        p.selFiles += delta
        p.selSize += dSize
      }
    }

    function toggleDir(node, on) {
      var dFiles = 0
      var dEmpties = 0
      var dSize = 0
      var stack = [node]
      while (stack.length) {
        var cur = stack.pop()
        for (var fi = 0; fi < cur.files.length; fi++) {
          var f = cur.files[fi]
          if (!!sel[f.id] !== on) {
            sel[f.id] = on
            dFiles += on ? 1 : -1
            dSize += on ? f.size : -f.size
          }
        }
        if (cur.empty && !!selDirs[cur.path] !== on) {
          selDirs[cur.path] = on
          dEmpties += on ? 1 : -1
        }
        cur.selFiles = on ? cur.fileCount : 0
        cur.selEmpties = on ? cur.emptyCount : 0
        cur.selSize = on ? cur.size : 0
        for (var di = 0; di < cur.order.length; di++) stack.push(cur.dirs[cur.order[di]])
      }
      if (dFiles || dEmpties || dSize) {
        for (var p = node.parent; p; p = p.parent) {
          p.selFiles += dFiles
          p.selEmpties += dEmpties
          p.selSize += dSize
        }
      }
    }

    function notify() {
      syncMountedChecks()
      if (onChange) onChange(api_)
    }

    function onScroll() {
      if (rafId || destroyed) return
      rafId = window.requestAnimationFrame(function () {
        rafId = 0
        renderWindow(false)
      })
    }

    function onChangeEvt(e) {
      var cb = e.target
      if (!cb || cb.type !== 'checkbox') return
      if (cb.hasAttribute('data-id')) {
        toggleFile(cb.getAttribute('data-id'), cb.checked)
      } else if (cb.hasAttribute('data-dir')) {
        var node = tree.index[cb.getAttribute('data-dir')]
        if (node) toggleDir(node, cb.checked)
      }
      notify()
    }

    function toggleExpand(path, refocus) {
      var node = tree.index[path]
      if (!node || (!node.order.length && !node.files.length)) return
      expanded[path] = !expanded[path]
      rebuildVisible()
      renderWindow(true)
      if (refocus && rowsEl) {
        var nodes = $all('[data-toggle]', rowsEl)
        for (var i = 0; i < nodes.length; i++) {
          if (nodes[i].getAttribute('data-toggle') === path) {
            if (typeof nodes[i].focus === 'function') nodes[i].focus()
            break
          }
        }
      }
    }

    function onClickEvt(e) {
      if (e.target && e.target.type === 'checkbox') return
      var row = e.target && e.target.closest ? e.target.closest('[data-toggle]') : null
      if (!row || !container.contains(row)) return
      toggleExpand(row.getAttribute('data-toggle'), false)
    }

    function onKeyDownEvt(e) {
      if (e.target && e.target.type === 'checkbox') return
      if (e.key !== 'Enter' && e.key !== ' ' && e.key !== 'Spacebar') return
      var row = e.target && e.target.closest ? e.target.closest('[data-toggle]') : null
      if (!row || !container.contains(row)) return
      e.preventDefault()
      toggleExpand(row.getAttribute('data-toggle'), true)
    }

    container.addEventListener('scroll', onScroll, { passive: true })
    container.addEventListener('change', onChangeEvt)
    container.addEventListener('click', onClickEvt)
    container.addEventListener('keydown', onKeyDownEvt)

    function destroy() {
      if (destroyed) return
      destroyed = true
      if (rafId) { window.cancelAnimationFrame(rafId); rafId = 0 }
      container.removeEventListener('scroll', onScroll)
      container.removeEventListener('change', onChangeEvt)
      container.removeEventListener('click', onClickEvt)
      container.removeEventListener('keydown', onKeyDownEvt)
      visible = []
      container.innerHTML = ''
      if (container.__ruTreeDestroy === destroy) delete container.__ruTreeDestroy
    }
    container.__ruTreeDestroy = destroy

    var api_ = {
      setAll: function (on) {
        on = !!on
        for (var i = 0; i < tree.allIds.length; i++) sel[tree.allIds[i]] = on
        for (var j = 0; j < tree.allEmpties.length; j++) selDirs[tree.allEmpties[j]] = on
        for (var p = 0; p < tree.post.length; p++) {
          var n = tree.post[p]
          n.selFiles = on ? n.fileCount : 0
          n.selEmpties = on ? n.emptyCount : 0
          n.selSize = on ? n.size : 0
        }
        notify()
      },
      selectedFileCount: function () { return tree.root.selFiles },
      selectedEmptyCount: function () { return tree.root.selEmpties },
      selectedIds: function () { return tree.allIds.filter(function (id) { return sel[id] }) },
      selectedEmptyDirs: function () { return tree.allEmpties.filter(function (p) { return selDirs[p] }) },
      selectedSize: function () { return tree.root.selSize },
      allSelected: function () {
        return tree.root.selFiles === tree.root.fileCount && tree.root.selEmpties === tree.root.emptyCount
      },
      refresh: function () { renderWindow(true) },
      destroy: destroy,
    }

    if (rowsEl) {
      rebuildVisible()
      renderWindow(true)
    }
    if (onChange) onChange(api_)
    return api_
  }

  // ── 目录选择器（115 网盘） ──

  function DirPicker(container, opts) {
    opts = opts || {}
    var dirLabel = opts.label || (opts.files ? '选择要导出的文件或目录' : '保存到目录（点击进入子目录，当前所在目录即为目标）')
    var currentPrefix = opts.currentPrefix || '将保存到：'
    var showRecent = !opts.files && opts.recent !== false
    var token = (Number(container.__dpGen) || 0) + 1
    container.__dpGen = token
    var alive = true
    var disabled = false
    function active() { return alive && container.__dpGen === token }

    var sortOptions =
      '<option value="name_asc">名称 A→Z</option>' +
      '<option value="name_desc">名称 Z→A</option>' +
      '<option value="time_desc">时间 最新</option>' +
      '<option value="time_asc">时间 最早</option>' +
      (opts.files
        ? '<option value="size_desc">大小 大→小</option><option value="size_asc">大小 小→大</option>'
        : '')

    container.innerHTML =
      '<label class="field">目标网盘</label><select class="dp-drive"></select>' +
      (showRecent ? '<div class="dp-recent hidden"></div>' : '') +
      '<label class="field">' + esc(dirLabel) + '</label>' +
      '<div class="picker">' +
      '<div class="crumbs dp-crumbs"></div>' +
      '<div class="dp-search">' +
      '<input type="text" class="dp-search-input" maxlength="200" placeholder="筛选当前目录，按回车全盘搜索">' +
      '<select class="dp-sort" aria-label="排序方式">' + sortOptions + '</select>' +
      '<button type="button" class="btn small dp-search-btn">全盘搜</button>' +
      '<button type="button" class="btn small dp-search-clear hidden">清除</button>' +
      '</div>' +
      '<div class="dirlist dp-list"></div></div>' +
      (opts.files ? '' : '<div class="hint dp-current" style="margin-top:6px"></div>') +
      '<div class="msg dp-msg"></div>'
    var driveSel = $('.dp-drive', container)
    var recentBox = showRecent ? $('.dp-recent', container) : null
    var crumbs = $('.dp-crumbs', container)
    var searchInput = $('.dp-search-input', container)
    var sortSel = $('.dp-sort', container)
    var searchBtn = $('.dp-search-btn', container)
    var searchClear = $('.dp-search-clear', container)
    var list = $('.dp-list', container)
    var currentEl = $('.dp-current', container)
    var msg = $('.dp-msg', container)
    var stack = [{ id: '0', name: '根目录' }]
    var entries = []
    var shownEntries = []
    var drivesList = []
    var recentTargets = []
    var canSearch = true
    var sortBy = 'name_asc'
    var searchMode = false
    var searchQuery = ''
    var searchResults = []
    var filterText = ''
    var nextPageToken = null
    var loadingMore = false
    var isPaged = false
    var checked = dict()
    var loadSeq = 0
    var state = 'loading' // loading | ready | error | need_drive

    function sortParams() {
      if (sortBy === 'name_desc') return { order_by: 'name', order_dir: 'desc' }
      if (sortBy === 'time_desc') return { order_by: 'modified_at', order_dir: 'desc' }
      if (sortBy === 'time_asc') return { order_by: 'modified_at', order_dir: 'asc' }
      if (sortBy === 'size_desc') return { order_by: 'size', order_dir: 'desc' }
      if (sortBy === 'size_asc') return { order_by: 'size', order_dir: 'asc' }
      return { order_by: 'name', order_dir: 'asc' }
    }

    function displayPath() {
      return '/' + stack.slice(1).map(function (c) { return c.name }).join('/')
    }

    function pathLabel() {
      if (stack.length === 2 && stack[1].synthetic) return ''
      var segs = stack.slice(1).filter(function (c) { return !c.synthetic }).map(function (c) { return c.name })
      return segs.length ? '/' + segs.join('/') : '/'
    }

    function syncSearchControls() {
      var hasText = !!(searchInput.value || '').trim()
      searchBtn.classList.toggle('hidden', !canSearch)
      searchClear.classList.toggle('hidden', !hasText && !searchMode)
      searchInput.placeholder = canSearch
        ? (opts.files ? '筛选当前目录，按回车全盘搜索' : '筛选当前目录，按回车全盘搜索')
        : '筛选当前目录…'
    }

    function clearSearchState() {
      searchMode = false
      searchQuery = ''
      searchResults = []
      filterText = ''
      searchInput.value = ''
      syncSearchControls()
    }

    function renderRecent() {
      if (!recentBox || !active()) return
      var valid = recentTargets.filter(function (t) {
        return drivesList.some(function (d) { return Number(d.id) === Number(t.drive_id) })
      })
      if (!valid.length) {
        recentBox.classList.add('hidden')
        recentBox.innerHTML = ''
        return
      }
      var curDrive = Number(driveSel.value) || 0
      var curPid = String(stack[stack.length - 1].id || '0')
      var multiDrive = drivesList.length > 1
      recentBox.classList.remove('hidden')
      recentBox.innerHTML = '<span class="dp-recent-label">最近秒存：</span>' + valid.map(function (t, i) {
        var isCur = curDrive === Number(t.drive_id) && curPid === String(t.parent_id || '0')
        var pathText = t.label || (String(t.parent_id || '0') === '0' ? '/' : ('目录 #' + t.parent_id))
        var title = (t.drive_name ? t.drive_name + ' ' : '') + pathText
        var text = (multiDrive && t.drive_name ? t.drive_name + ' ' : '') + pathText
        return '<span class="dp-chip' + (isCur ? ' active' : '') + '">' +
          '<button type="button" class="dp-chip-btn" data-recent="' + i + '" title="' + esc(title) + '"' + (disabled ? ' disabled' : '') + '>📁 ' + esc(text) + '</button>' +
          '<button type="button" class="dp-chip-del" data-recent-del="' + i + '" title="移除记录" aria-label="移除记录"' + (disabled ? ' disabled' : '') + '>×</button>' +
          '</span>'
      }).join('')
    }

    function cmpName(a, b) {
      return String(a.name || '').localeCompare(String(b.name || ''), 'zh-CN', { numeric: true, sensitivity: 'base' })
    }

    function sortEntries(items) {
      return items.slice().sort(function (a, b) {
        if (!!a.is_dir !== !!b.is_dir) return a.is_dir ? -1 : 1
        var diff = 0
        if (sortBy === 'name_desc') diff = cmpName(b, a)
        else if (sortBy === 'time_desc') diff = (Number(b.modified_at) || 0) - (Number(a.modified_at) || 0)
        else if (sortBy === 'time_asc') diff = (Number(a.modified_at) || 0) - (Number(b.modified_at) || 0)
        else if (sortBy === 'size_desc') diff = (Number(b.size) || 0) - (Number(a.size) || 0)
        else if (sortBy === 'size_asc') diff = (Number(a.size) || 0) - (Number(b.size) || 0)
        else diff = cmpName(a, b)
        return diff || cmpName(a, b)
      })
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
      renderRecent()
      syncSearchControls()

      var source = searchMode ? searchResults : entries
      var q = !searchMode ? filterText.toLowerCase() : ''
      var filtered = q
        ? source.filter(function (e) { return String(e.name || '').toLowerCase().indexOf(q) !== -1 })
        : source
      // 未加载完的分页目录以 115 服务端 order_by 顺序为准；已拉全或全盘搜索结果由前端即时排
      shownEntries = (!searchMode && isPaged && nextPageToken) ? filtered : sortEntries(filtered)
      var showTime = sortBy === 'time_desc' || sortBy === 'time_asc'

      var head = searchMode
        ? '<div class="dp-search-head">全盘搜索「' + esc(searchQuery) + '」找到 ' + shownEntries.length + ' 项' +
          (opts.files ? '（可勾选文件或点击文件夹进入）' : '（点击文件夹直接进入）') + '</div>'
        : ''
      var moreHtml = (!searchMode && nextPageToken)
        ? '<div class="dp-more">' +
          '<button type="button" class="btn small dp-more-btn"' + (disabled || loadingMore ? ' disabled' : '') + '>' +
          (loadingMore ? '加载中…' : '加载更多（已加载 ' + entries.length + ' 项）') + '</button>' +
          (q ? '<span class="hint">仅筛选已加载项，可点加载更多或全盘搜</span>' : '') +
          '</div>'
        : ''

      if (!shownEntries.length) {
        var fallbackEmpty = emptyText
          || (searchMode
            ? '未找到匹配的' + (opts.files ? '文件或目录' : '目录')
            : (q ? (nextPageToken ? '当前已加载目录无匹配项，可点下方「加载更多」' : '当前目录无匹配项') + (canSearch ? '，按回车或点「全盘搜」查找整个网盘' : '')
              : (opts.files ? '空目录' : '没有子目录')))
        list.innerHTML = head + '<div class="empty">' + esc(fallbackEmpty) + '</div>' + moreHtml
      } else {
        list.innerHTML = head + shownEntries.map(function (e, i) {
          var box = opts.files ? '<input type="checkbox" data-pick="' + i + '"' + (checked[e.id] ? ' checked' : '') + (disabled ? ' disabled' : '') + '>' : ''
          var loc = searchMode && e.location ? '<span class="dp-loc" title="' + esc('所在目录：' + e.location) + '">' + esc(e.location) + '</span>' : ''
          var mtime = showTime && Number(e.modified_at) > 0 ? '<span class="hint dp-mtime">' + esc(fmtTime(e.modified_at)) + '</span>' : ''
          return '<div class="entry" data-i="' + i + '">' + box + '<span>' + (e.is_dir ? '📁' : '📄') + '</span>' +
            '<span class="name" title="' + esc(e.name) + '">' + esc(e.name) + '</span>' +
            loc + mtime + (e.is_dir ? '' : '<span class="hint">' + fmtSize(e.size) + '</span>') + '</div>'
        }).join('') + moreHtml
      }
      if (window.DriveCat && typeof DriveCat.resize === 'function') DriveCat.resize()
    }

    function browseUrl(driveId, parentId, loadOpts) {
      var qs = ['parent_id=' + encodeURIComponent(parentId)]
      if (opts.files) qs.push('files=true')
      if (sortBy !== 'name_asc') {
        var sp = sortParams()
        qs.push('order_by=' + encodeURIComponent(sp.order_by))
        qs.push('order_dir=' + encodeURIComponent(sp.order_dir))
      }
      if (loadOpts && loadOpts.pageToken) qs.push('page_token=' + encodeURIComponent(loadOpts.pageToken))
      if (loadOpts && loadOpts.needAncestors && parentId !== '0') qs.push('include_ancestors=true')
      return '/drives/' + driveId + '/browse?' + qs.join('&')
    }

    function load(loadOpts) {
      loadOpts = loadOpts || {}
      if (!active()) return Promise.resolve()
      var append = !!loadOpts.append
      var driveId = Number(driveSel.value)
      if (!append) {
        var seq = ++loadSeq
        checked = dict()
        nextPageToken = null
        loadingMore = false
        isPaged = false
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
        return api('GET', browseUrl(driveId, cur.id, { needAncestors: !!loadOpts.needAncestors }))
          .then(function (res) {
            if (!active() || seq !== loadSeq) return
            if (cur.id !== '0' && Array.isArray(res.ancestors) && res.ancestors.length) {
              var anc = res.ancestors.filter(function (a) { return a && a.id && String(a.id) !== '0' })
                .map(function (a) { return { id: String(a.id), name: String(a.name || '') } })
              if (anc.length) {
                if (String(anc[anc.length - 1].id) !== String(cur.id)) {
                  anc.push({ id: String(cur.id), name: cur.name })
                }
                stack = [{ id: '0', name: '根目录' }].concat(anc)
              }
            }
            state = 'ready'
            entries = res.items || []
            nextPageToken = res.next_page_token || null
            isPaged = !!res.paged || !!nextPageToken
            render()
          })
          .catch(function (err) { if (!active() || seq !== loadSeq) return; state = 'error'; entries = []; nextPageToken = null; render('目录加载失败'); setMsg(msg, err.message, 'err') })
      }
      if (loadingMore || !nextPageToken || !driveId) return Promise.resolve()
      var moreSeq = loadSeq
      loadingMore = true
      render()
      var curMore = stack[stack.length - 1]
      return api('GET', browseUrl(driveId, curMore.id, { pageToken: nextPageToken }))
        .then(function (res) {
          if (!active() || moreSeq !== loadSeq) return
          loadingMore = false
          var seen = dict()
          entries.forEach(function (it) { seen[it.id] = true })
          ;(res.items || []).forEach(function (it) {
            if (!seen[it.id]) { seen[it.id] = true; entries.push(it) }
          })
          nextPageToken = res.next_page_token || null
          isPaged = true
          render()
        })
        .catch(function (err) {
          if (!active() || moreSeq !== loadSeq) return
          loadingMore = false
          setMsg(msg, err.message, 'err')
          render()
        })
    }

    function runSearch() {
      if (!active() || disabled || !canSearch) return Promise.resolve()
      var q = (searchInput.value || '').trim()
      if (!q) {
        clearSearchState()
        render()
        searchInput.focus()
        return Promise.resolve()
      }
      var driveId = Number(driveSel.value)
      if (!driveId) {
        setMsg(msg, '请先选择目标网盘', 'warn')
        return Promise.resolve()
      }
      var seq = ++loadSeq
      searchMode = true
      searchQuery = q
      searchResults = []
      checked = dict()
      syncSearchControls()
      setMsg(msg, '')
      list.innerHTML = '<div class="empty">正在全盘搜索「' + esc(q) + '」…</div>'
      return api('GET', '/drives/' + driveId + '/search?q=' + encodeURIComponent(q) + (opts.files ? '&files=true' : ''))
        .then(function (res) {
          if (!active() || seq !== loadSeq) return
          searchResults = res.items || []
          render()
        })
        .catch(function (err) {
          if (!active() || seq !== loadSeq) return
          searchResults = []
          render('搜索失败')
          setMsg(msg, err.message, 'err')
        })
    }

    function refreshRecent() {
      if (!showRecent || !active()) return Promise.resolve()
      return api('GET', '/recent-targets')
        .then(function (res) {
          if (!active()) return
          recentTargets = Array.isArray(res && res.targets) ? res.targets : []
          renderRecent()
        })
        .catch(function () {})
    }

    if (recentBox) {
      recentBox.addEventListener('click', function (e) {
        if (!active() || disabled) return
        var valid = recentTargets.filter(function (t) {
          return drivesList.some(function (d) { return Number(d.id) === Number(t.drive_id) })
        })
        var delBtn = e.target.closest && e.target.closest('[data-recent-del]')
        if (delBtn) {
          var di = Number(delBtn.getAttribute('data-recent-del'))
          var dt = valid[di]
          if (!dt) return
          api('DELETE', '/recent-targets?drive_id=' + encodeURIComponent(dt.drive_id) + '&parent_id=' + encodeURIComponent(dt.parent_id || '0'))
            .then(function (res) {
              if (!active()) return
              recentTargets = Array.isArray(res && res.targets) ? res.targets : recentTargets.filter(function (x) {
                return !(Number(x.drive_id) === Number(dt.drive_id) && String(x.parent_id || '0') === String(dt.parent_id || '0'))
              })
              renderRecent()
            })
            .catch(function () {})
          return
        }
        var btn = e.target.closest && e.target.closest('[data-recent]')
        if (!btn) return
        var idx = Number(btn.getAttribute('data-recent'))
        var item = valid[idx]
        if (!item) return
        driveSel.value = String(item.drive_id)
        var pid = String(item.parent_id || '0')
        var clean = String(item.label || '').trim().replace(/^\/+/, '').replace(/\/+$/, '')
        stack = pid !== '0'
          ? [{ id: '0', name: '根目录' }, { id: pid, name: clean || ('目录 #' + pid), synthetic: !clean }]
          : [{ id: '0', name: '根目录' }]
        clearSearchState()
        load({ needAncestors: pid !== '0' })
      })
    }

    searchInput.addEventListener('input', function () {
      if (!active() || disabled) return
      filterText = (searchInput.value || '').trim()
      if (searchMode) {
        searchMode = false
        searchQuery = ''
        searchResults = []
        setMsg(msg, '')
      }
      render()
    })
    searchInput.addEventListener('keydown', function (e) {
      if (e.key === 'Enter') {
        e.preventDefault()
        if (canSearch) runSearch()
      } else if (e.key === 'Escape') {
        clearSearchState()
        setMsg(msg, '')
        render()
      }
    })
    sortSel.addEventListener('change', function () {
      if (!active() || disabled) return
      sortBy = sortSel.value || 'name_asc'
      // 目录还有未加载分页时，重新向后端带 order_by / order_dir 拉首页，确保对整层目录排序准确
      if (!searchMode && nextPageToken) load()
      else render()
    })
    searchBtn.addEventListener('click', function () { runSearch() })
    searchClear.addEventListener('click', function () {
      if (!active() || disabled) return
      clearSearchState()
      setMsg(msg, '')
      render()
    })

    crumbs.addEventListener('click', function (e) {
      if (!active() || disabled) return
      var i = e.target.getAttribute && e.target.getAttribute('data-i')
      if (i == null) return
      stack = stack.slice(0, Number(i) + 1)
      clearSearchState()
      load()
    })
    list.addEventListener('click', function (e) {
      if (!active() || disabled) return
      if (e.target.closest && e.target.closest('.dp-more-btn')) {
        load({ append: true })
        return
      }
      if (e.target.hasAttribute && e.target.hasAttribute('data-pick')) {
        var item = shownEntries[Number(e.target.getAttribute('data-pick'))]
        if (item) {
          if (e.target.checked) checked[item.id] = item
          else delete checked[item.id]
        }
        return
      }
      var row = e.target.closest && e.target.closest('.entry')
      if (!row) return
      var entry = shownEntries[Number(row.getAttribute('data-i'))]
      if (entry && entry.is_dir) {
        var fromSearch = searchMode
        if (fromSearch) {
          stack = [{ id: '0', name: '根目录' }, { id: entry.id, name: entry.name }]
        } else {
          stack.push({ id: entry.id, name: entry.name })
        }
        clearSearchState()
        load({ needAncestors: fromSearch })
      }
    })
    driveSel.addEventListener('change', function () {
      if (!active() || disabled) return
      stack = [{ id: '0', name: '根目录' }]
      clearSearchState()
      load()
    })

    var recentReq = showRecent
      ? api('GET', '/recent-targets').catch(function () { return { targets: [] } })
      : Promise.resolve({ targets: [] })

    var ready = Promise.all([api('GET', '/drives'), recentReq]).then(function (pair) {
      if (!active()) return
      var res = pair[0] || {}
      var recRes = pair[1] || {}
      canSearch = res.can_search !== false
      recentTargets = Array.isArray(recRes.targets) ? recRes.targets : []
      var drives = (res.drives || []).filter(function (d) { return d.is_active })
      drivesList = drives
      driveSel.innerHTML = drives.length
        ? drives.map(function (d) { return '<option value="' + d.id + '">' + esc(d.name) + '</option>' }).join('')
        : '<option value="">没有可用的 115 网盘</option>'
      renderRecent()
      syncSearchControls()
      var initDrive = Number(opts.initialDriveId) || 0
      var initNeedAncestors = false
      if (initDrive > 0) {
        if (drives.some(function (d) { return Number(d.id) === initDrive })) {
          driveSel.value = String(initDrive)
          var initPid = opts.initialParentId != null ? String(opts.initialParentId) : '0'
          var initLbl = String(opts.initialLabel || '').trim().replace(/^\/+/, '').replace(/\/+$/, '')
          if (initPid && initPid !== '0') {
            stack = [{ id: '0', name: '根目录' }, { id: initPid, name: initLbl || ('目录 #' + initPid), synthetic: !initLbl }]
            initNeedAncestors = true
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
      return load({ needAncestors: initNeedAncestors })
    }).catch(function (err) { if (active()) { state = 'error'; setMsg(msg, err.message, 'err') } })

    return {
      ready: ready,
      refreshRecent: refreshRecent,
      destroy: function () {
        alive = false
        loadSeq++
        if (container.__dpGen === token) container.__dpGen = token + 1
      },
      setDisabled: function (flag) {
        disabled = !!flag
        driveSel.disabled = disabled
        searchInput.disabled = disabled
        sortSel.disabled = disabled
        searchBtn.disabled = disabled
        searchClear.disabled = disabled
        $all('input[data-pick], .dp-more-btn', list).forEach(function (el) { el.disabled = disabled })
        if (recentBox) $all('button', recentBox).forEach(function (b) { b.disabled = disabled })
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
        return Object.keys(checked).map(function (id) {
          var e = checked[id]
          var out = { id: e.id, name: e.name, is_dir: e.is_dir }
          if (e.parent_id != null) out.parent_id = String(e.parent_id)
          return out
        })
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
      ((task.warnings || []).length ? '<div class="msg warn">' + esc(task.warnings.slice(0, 3).join('；')) +
        ((task.warnings.length > 3 || task.warnings_omitted)
          ? '（另有 ' + (Math.max(0, task.warnings.length - 3) + (task.warnings_omitted || 0)) + ' 条告警已省略）'
          : '') + '</div>' : '') +
      (task.status === 'running' && (task.current || []).length ? '<div class="hint">正在处理：' + esc(task.current.join('、')) + '</div>' : '') +
      '<div class="row">' +
      (isActive(task) ? '<button class="btn small danger" data-act="cancel">取消</button>' : '') +
      (!isActive(task) && retryable ? '<button class="btn small primary" data-act="retry">' + (c.pending ? '继续' : '重试失败项') + '</button>' : '') +
      '<button class="btn small" data-act="detail">' + (detail ? '收起明细' : '查看明细') + '</button>' +
      (!isActive(task) && !compact ? '<button class="btn small danger" data-act="delete">删除记录</button>' : '') +
      '</div>'
    if (detail) {
      if (detail.lost) {
        html += '<div class="itemlist"><div class="msg err">任务明细文件丢失或损坏</div></div>'
      } else if (Array.isArray(detail.items)) {
        var shown = detail.items.filter(function (i) { return i.status !== 'success' }).slice(0, 300)
        var emptyMsg = total === 0
          ? '无文件条目（仅包含空目录）'
          : ((c.success || 0) >= total ? '全部成功' : '当前暂无非成功明细')
        html += '<div class="itemlist">' + (shown.length ? shown.map(function (i) {
          return '<div class="it"><span class="badge ' + (own(ITEM_CLASS, i.status) || '') + '">' + (own(ITEM_TEXT, i.status) || esc(i.status)) + '</span>' +
            '<span class="p">' + esc(i.path) + '</span><span class="m">' + esc(i.message || '') + '</span></div>'
        }).join('') + (detail.items_truncated ? '<div class="hint">仅展示前 300 条未成功项</div>' : '')
          : '<div class="hint">' + emptyMsg + '</div>') + '</div>'
      }
    }
    return html + '</div>'
  }

  /** 任务列表：有进行中的任务时 1.5 秒刷新一次。opts.only = 只显示该任务。 */
  function TaskList(container, opts) {
    opts = opts || {}
    var expanded = dict()
    var details = dict()
    var detailVer = dict()
    var timer = null
    var stopped = false
    var reqSeq = 0

    function taskDetailKey(t) {
      var c = t.counts || {}
      return [t.status, t.view_gen || 0, t.updated_at || 0, t.finished_at || 0, c.pending || 0, c.success || 0, c.failed || 0].join('|')
    }

    function needsDetailFetch(t) {
      if (!expanded[t.id]) return false
      if (!details[t.id]) return true
      if (isActive(t)) return true
      return detailVer[t.id] !== taskDetailKey(t)
    }

    function render(tasks) {
      if (!tasks.length) {
        container.innerHTML = opts.only ? '' : '<div class="empty-state">还没有接收任务</div>'
        return
      }
      container.innerHTML = tasks.map(function (t) {
        return taskHtml(t, expanded[t.id] ? details[t.id] : null, !!opts.only)
      }).join('')
    }

    function detailQuery() { return '?exclude_status=success&items_limit=300' }

    function refresh() {
      clearTimeout(timer)
      if (stopped) return Promise.resolve()
      var seq = ++reqSeq
      var p = opts.only
        ? api('GET', '/receive/tasks/' + opts.only + '?include_items=0').then(function (t) { return [t] })
        : api('GET', '/receive/tasks').then(function (res) { return res.tasks || [] })
      return p.then(function (tasks) {
        if (stopped || seq !== reqSeq) return
        var live = dict()
        tasks.forEach(function (t) { live[t.id] = true })
        Object.keys(details).forEach(function (id) {
          if (!live[id] || !expanded[id]) { delete details[id]; delete detailVer[id] }
        })
        var jobs = tasks.filter(needsDetailFetch).map(function (t) {
          var key = taskDetailKey(t)
          return api('GET', '/receive/tasks/' + t.id + detailQuery()).then(function (d) {
            if (!stopped && seq === reqSeq) { details[t.id] = d; detailVer[t.id] = key }
          })
        })
        return Promise.all(jobs).then(function () {
          if (stopped || seq !== reqSeq) return
          render(tasks)
          if (opts.onUpdate) opts.onUpdate(tasks)
          var active = tasks.some(isActive)
          timer = setTimeout(refresh, active ? 1500 : 10000)
        })
      }).catch(function (err) {
        if (stopped || seq !== reqSeq) return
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
        if (!expanded[id]) { delete details[id]; delete detailVer[id] }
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
    var parseBtn = $('.rf-parse', container)
    var picker = null
    var tree = null
    var lastText = ''
    var parseSeq = 0

    if (opts.fixedTarget) {
      $('.rf-target', container).innerHTML = '<div class="hint">保存到：' + esc(opts.fixedTarget.label || '') + '</div>'
    }

    function reset() {
      parseSeq++
      lastText = ''
      preview.classList.add('hidden')
      if (tree && typeof tree.destroy === 'function') tree.destroy()
      tree = null
      parseBtn.disabled = false
    }
    text.addEventListener('input', function () {
      if (text.value.trim() !== lastText) reset()
    })

    function parse() {
      var value = text.value.trim()
      if (!value) { setMsg(msg, '请先粘贴分享链接或分享码', 'err'); return }
      reset()
      var mySeq = parseSeq
      lastText = value
      setMsg(msg, '解析中…')
      parseBtn.disabled = true
      api('POST', '/receive/preview', { text: value, password: pwd.value })
        .then(function (res) {
          if (mySeq !== parseSeq) return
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
          if (mySeq !== parseSeq) return
          if (err.data && err.data.need_password) pwdRow.classList.remove('hidden')
          setMsg(msg, err.message, 'err')
        })
        .then(function () {
          if (mySeq === parseSeq) parseBtn.disabled = false
          DriveCat.resize()
        })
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
      if (tree && typeof tree.destroy === 'function') tree.destroy()
      tree = TreeSelect($('.rf-tree', container), res.items, res.empty_dirs, function (t) {
        countEl.textContent = '已选 ' + t.selectedFileCount() + ' / ' + res.file_count + ' 个文件 · ' + fmtSize(t.selectedSize())
        allBox.checked = t.allSelected()
      })
      allBox.onchange = function () { tree.setAll(allBox.checked) }
      if (!opts.fixedTarget && !picker) picker = DirPicker($('.rf-target', container))
      else if (picker && picker.refreshRecent) picker.refreshRecent()
    }

    function start() {
      if (!tree) return
      var target = opts.fixedTarget || (picker && picker.get())
      if (!target || !target.drive_id) { setMsg(msg, '请选择目标网盘', 'err'); return }
      if (!tree.selectedFileCount() && !tree.selectedEmptyCount()) { setMsg(msg, '请至少勾选一个文件', 'err'); return }
      var body = {
        text: lastText, password: pwd.value, drive_id: target.drive_id, parent_id: target.parent_id,
        target_label: target.label || '',
      }
      if (!tree.allSelected()) {
        body.selected_item_ids = tree.selectedIds()
        body.selected_empty_dirs = tree.selectedEmptyDirs()
      }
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
    return {
      parse: parse,
      setText: function (v) {
        text.value = v
        if (text.value.trim() !== lastText) reset()
      },
    }
  }

  window.RU = {
    api: api, esc: esc, fmtSize: fmtSize, fmtTime: fmtTime, fmtExpire: fmtExpire, $: $, $all: $all,
    setMsg: setMsg, copyText: copyText, randomPassword: randomPassword,
    TreeSelect: TreeSelect, DirPicker: DirPicker, TaskList: TaskList, ReceiveForm: ReceiveForm, taskHtml: taskHtml,
  }
})()
