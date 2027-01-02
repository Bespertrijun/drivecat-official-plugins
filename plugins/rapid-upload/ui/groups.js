/**
 * 「群组」Tab（dc115-group-v1）：群列表 / 建群 / 加群 / 资源（搜索、隐藏已存、秒存、增量秒存、追更、
 * 标记已存 / 失效、撤回、认领保种、连载同步更新 / 自动同步）/ 我的保种（暂停 / 恢复 / 停止）/ 群告警 / 成员与邀请（审批、踢人默认作废邀请码、转让群主）/ 群设置（昵称、远程秒存与默认目录、
 * /bind 绑定码、群主资料与策略、Bot 配置、退群 / 解散 / 清除本机记录）。
 *
 * app.js 调用 RUGroups.init(container, { onTask }) 与 RUGroups.show()。
 *
 * 安全约定（P0-01）：群里来的一切数据——片名、标签、简介、公告、昵称，以及计数、状态、角色、告警、ID、命中文件名——
 * 都来自别人或（可能不可信的）Relay：拼进 innerHTML 前一律 esc()（数字字段也不例外：恶意 Relay 可以把计数换成 HTML），
 * 否则用 textContent。
 * 异步约定（P2-06）：每个异步回调渲染前都用 live(ticket) 确认仍是发起请求时的群与子页，防止快速切换时串渲染到别的群。
 * 邀请链接含群密钥：只在生成后展示这一次。
 */
;(function () {
  'use strict'

  var $ = RU.$
  var esc = RU.esc
  var api = RU.api
  var root = null
  var opts = {}
  var timer = null
  var searchTimer = null
  var S = {
    groups: [], gid: null, view: 'posts', posts: [], keyword: '', hideSaved: false, author: '', onlineOnly: false,
    sort: 'default', openPanel: null,
    authors: null, pickers: {}, claimPickers: {}, trees: {}, defaultPicker: null, defaultPickerOpen: false,
    localBusy: false, localSeq: 0, localOpByGid: Object.create(null), alerts: null, info: null,
    vseq: 0, pseq: 0, seriesSupported: false, pollSupported: false,
    dlgSeq: 0,   // P2-06：弹窗代次，dialog() / closeDialog() 每次递增
    syncCfgSeq: 0, // P2-4：连载同步设置弹窗异步拉取序号，防止晚到响应覆盖新弹窗
  }

  var POLL_CHOICES = [
    [3600, '每 1 小时'],
    [21600, '每 6 小时'],
    [43200, '每 12 小时'],
    [86400, '每 24 小时'],
  ]

  function pollSelectHtml(id, selected, disabled) {
    var curVal = Number(selected) || 21600
    return '<select id="' + id + '" style="width:auto;min-width:110px"' + (disabled ? ' disabled' : '') + '>' +
      POLL_CHOICES.map(function (c) {
        return '<option value="' + c[0] + '"' + (c[0] === curVal ? ' selected' : '') + '>' + c[1] + '</option>'
      }).join('') + '</select>'
  }

  // P2-05：与 rapid_group_crypto.py 协议校验完全一致的字符上限
  var LIM = { gname: 64, gdesc: 2000, ann: 4000, nick: 32, note: 200, title: 200, cdesc: 4000,
    tag: 32, tags: 16, summary: 500, q: 200 }

  var STATUS = {
    active: ['正常', 'ok'], pending: ['待审批', 'warn'], kicked: ['已被移出', 'err'], left: ['已退出', 'err'],
    rejected: ['申请被拒', 'err'], dissolved: ['已解散', 'err'], not_found: ['已失效', 'err'], verifying: ['校验中', 'info'],
  }

  // 2.19：完整信任边界告知（建群 / 加群 / 群设置共用）
  var TRUST = '<ol class="hint" style="margin:4px 0 8px;padding-left:20px">' +
    '<li>群里任何成员都能解密群资料、资源卡片和文件清单；Relay 只看得到密文与在线状态。</li>' +
    '<li>移出成员后不会轮换群密钥：撤销其访问依赖 Relay 正确执行鉴权。</li>' +
    '<li>浏览器网页端的页面代码由对应 Relay 下发：用网页端访问群即信任该 Relay 下发的代码。</li></ol>'

  // ── 小工具 ──

  function gp(rest, gid) { return '/groups/' + encodeURIComponent(gid || S.gid) + (rest || '') }
  function arr(res, key) { return Array.isArray(res) ? res : (res && Array.isArray(res[key]) ? res[key] : []) }
  function fail(err) { DriveCat.toast(err.message, 'error') }
  function byId(gid) { return S.groups.filter(function (g) { return g.group_id === gid })[0] || null }
  function cur() { return byId(S.gid) }
  function owner() { var g = cur(); return !!g && g.role === 'owner' && g.status === 'active' }
  function val(id) { var el = $('#' + id, root); return el ? el.value.trim() : '' }
  function raw(id) { var el = $('#' + id, root); return el ? el.value : '' }
  function on(id) { var el = $('#' + id, root); return !!(el && el.checked) }
  function msg(text, kind) { RU.setMsg($('#g-msg', root), text, kind) }
  function field(label, inner) { return '<label class="field">' + label + '</label>' + inner }
  function input(id, value, extra) {
    return '<input type="text" id="' + id + '" value="' + esc(value == null ? '' : value) + '"' + (extra || '') + '>'
  }
  function area(id, value, rows, max) {
    return '<textarea id="' + id + '" rows="' + rows + '" maxlength="' + max + '">' + esc(value == null ? '' : value) + '</textarea>'
  }
  function check(id, label, checked, extra) {
    return '<label class="row" style="margin-top:6px"><input type="checkbox" id="' + id + '"' +
      (checked ? ' checked' : '') + (extra || '') + '> ' + label + '</label>'
  }
  function card(title, inner) { return '<div class="card"><h3 style="margin-top:0">' + title + '</h3>' + inner + '</div>' }
  function busy(btn, p) {
    if (btn) btn.disabled = true
    return p.then(function (v) { if (btn) btn.disabled = false; return v },
      function (err) { if (btn) btn.disabled = false; throw err })
  }
  function busyKey(gid, pid, act) { return String(gid || '') + ':' + String(pid || '') + ':' + String(act || '') }
  function isActBusy(gid, pid, act) { return !!((S.busyActs || {})[busyKey(gid, pid, act)] > 0) }
  function applyBusyBtns(cardEl, gid, pid) {
    if (!cardEl) return
    RU.$all('[data-post-btns] [data-p]', cardEl).forEach(function (el) {
      el.disabled = isActBusy(gid, pid, el.getAttribute('data-p'))
    })
  }
  function syncBusyBtn(gid, pid, act) {
    if (!root || S.gid !== gid || S.view !== 'posts') return
    var curCard = RU.$all('[data-post]', root).filter(function (el) { return el.getAttribute('data-post') === pid })[0]
    if (!curCard) return
    var curBtn = $('[data-post-btns] [data-p="' + act + '"]', curCard)
    if (curBtn) curBtn.disabled = isActBusy(gid, pid, act)
  }
  function started(task, followOn) {
    DriveCat.toast('已开始秒存 ' + esc((task && task.total) || 0) + ' 个文件' +
      (followOn ? '（完成后自动追更）' : '') + '，可在「接收秒传」查看进度', 'success')
    if (opts.onTask) opts.onTask(task)
  }

  // P2-06：请求票据。renderDetail 每次（换群 / 换子页）都会 S.vseq++，旧票据随之失效
  function ticket() { return { gid: S.gid, view: S.view, v: S.vseq } }
  function live(t) { return !!root && t.gid === S.gid && t.view === S.view && t.v === S.vseq }
  function sameGroup(t) { return !!root && t.gid === S.gid }

  // 标签：按中英文逗号 / 空白切分，去重，单个 ≤ 32 字符、最多 16 个（与 validate_card 一致）
  // P2-05：按 Unicode 码点截断（Array.from），与 Python / GROUPS_PROTOCOL.md 一致，绝不劈开代理对；截断后再去重
  function parseTags(text) {
    var seen = Object.create(null)
    var out = []
    String(text || '').split(/[,，\s]+/).forEach(function (t) {
      t = Array.from(t.trim()).slice(0, LIM.tag).join('')
      if (!t || seen[t]) return
      seen[t] = true
      out.push(t)
    })
    return out.slice(0, LIM.tags)
  }

  // P2-06：弹窗票据 = 视图票据 + 弹窗代次。dialog() / closeDialog() 每次都 S.dlgSeq++，
  // 旧弹窗的异步回调晚到时绝不能关闭新弹窗、也不能把提示写进新弹窗
  // ⑧：弹窗回调必须同时满足视图票据 live(t)（同群 + 同子页 + 同 vseq）与弹窗代次；
  // renderDetail() 重建视图会 vseq++ 并关闭弹窗，此后旧弹窗的晚到回调一律作废
  function dlgTicket() { var t = ticket(); t.dlg = S.dlgSeq; return t }
  function dlgLive(t) { return !!t && live(t) && t.dlg === S.dlgSeq }

  // 简易弹窗（踢人确认 / 建群备份引导 / 资源详情 / 编辑 / 发布）；按钮仍走 root 上的 data-* 事件委托
  function dialog(title, inner, buttons) {
    S.dlgSeq++
    var box = $('#g-dlg', root)
    box.innerHTML = '<div style="position:fixed;inset:0;background:rgba(0,0,0,.35);z-index:50;display:flex;' +
      'align-items:flex-start;justify-content:center;overflow:auto;padding:16px">' +
      '<div class="card" style="max-width:640px;width:100%;margin:0"><h3 style="margin-top:0">' + title + '</h3>' +
      inner + '<div class="msg" id="g-dlg-msg"></div><div class="row end">' + buttons +
      '<button class="btn" data-g="dlg-close">关闭</button></div></div></div>'
    box.classList.remove('hidden')
    DriveCat.resize()
    return box
  }
  function closeDialog() {
    S.dlgSeq++                     // P2-06：关闭即作废旧弹窗票据（含手动关闭）
    if (S.trees && S.trees.picker && typeof S.trees.picker.destroy === 'function') S.trees.picker.destroy()
    if (S.trees && S.trees.tree && typeof S.trees.tree.destroy === 'function') S.trees.tree.destroy()
    var box = $('#g-dlg', root)
    if (!box) return
    box.innerHTML = ''
    box.classList.add('hidden')
    S.trees = {}
    DriveCat.resize()
  }
  function dlgMsg(text, kind) { RU.setMsg($('#g-dlg-msg', root), text, kind) }

  // ── 骨架 / 群列表 ──

  function panelCard(id, title, body) {
    return '<div class="card g-drawer hidden" id="' + id + '">' +
      '<div class="card-head"><span class="card-title">' + title + '</span>' +
      '<button class="btn small g-panel-close" data-g="panel-close">收起</button></div>' +
      body + '</div>'
  }

  function skeleton() {
    root.innerHTML =
      '<div class="card-head"><div style="flex:1"><h2>群组</h2>' +
      '<p class="hint">端到端加密的秒传群：群资料、资源卡片和文件清单只在成员本机解密，Relay 只存密文。' +
      '保种与远程秒存需要本机 DriveCat 保持运行。</p></div>' +
      '<div class="row g-head-actions">' +
      '<button class="btn small" data-g="panel" data-panel="create">+ 建群</button>' +
      '<button class="btn small" data-g="panel" data-panel="join">加群</button>' +
      '<button class="btn small" data-g="panel" data-panel="backup">凭证备份</button>' +
      '<button class="btn small" data-g="reload">刷新</button></div></div>' +
      '<div id="g-list"></div>' +
      '<div id="g-manage" class="hidden">' +
      panelCard('g-panel-create', '建群',
        field('群名称（最多 ' + LIM.gname + ' 字）', input('gc-name', '', ' maxlength="' + LIM.gname + '"')) +
        field('我的昵称（最多 ' + LIM.nick + ' 字）', input('gc-nick', '', ' maxlength="' + LIM.nick + '"')) +
        field('简介（可选）', input('gc-desc', '', ' maxlength="' + LIM.gdesc + '"')) +
        field('建群口令（Relay 要求时填写，填一次会记住）', input('gc-token', '', ' autocomplete="off"')) +
        '<p class="hint" style="margin-bottom:0">建群前请了解信任边界：</p>' + TRUST +
        '<div class="row end"><button class="btn primary" data-g="create">建群</button></div><div class="msg" id="gc-msg"></div>') +
      panelCard('g-panel-join', '加群',
        field('邀请链接', '<textarea id="gj-text" rows="3" placeholder="https://relay…/g/…#i=…&amp;k=… 或 dc115g://…"></textarea>') +
        field('我的昵称（最多 ' + LIM.nick + ' 字）', input('gj-nick', '', ' maxlength="' + LIM.nick + '"')) +
        field('申请备注（可选）', input('gj-note', '', ' maxlength="' + LIM.note + '"')) +
        '<p class="hint" style="margin-bottom:0">加群前请了解信任边界：</p>' + TRUST +
        '<div class="row end"><button class="btn primary" data-g="join">加入</button></div><div class="msg" id="gj-msg"></div>') +
      panelCard('g-panel-backup', '群凭证加密备份（防卸载 / 换机丢群主身份）',
        '<p class="hint" style="margin-top:6px">群密钥与成员凭证只保存在本机。导出时用你的口令加密，导入后自动恢复群列表与 Relay 连接。</p>' +
        field('备份口令（至少 8 个字符）', '<input type="password" id="gb-pass" autocomplete="off" placeholder="导出 / 导入共用此处口令">') +
        '<div class="row">' +
        '<button class="btn" data-g="backup-export">导出加密备份</button>' +
        '<button class="btn" data-g="backup-import">导入备份</button>' +
        '<label class="row"><input type="checkbox" id="gb-over"> 覆盖本机已有同群凭证</label>' +
        '</div>' +
        field('加密备份内容（导出结果可复制保存，导入时粘贴到此处）', '<textarea id="gb-text" rows="4" class="mono" placeholder=\'{"format":"dc115g-backup-v1",…}\'></textarea>') +
        '<div class="row end"><button class="btn small" data-g="backup-copy">复制备份</button></div>' +
        '<div class="msg" id="gb-msg"></div>') +
      '</div>' +
      '<div id="g-detail" class="hidden">' +
      '<div class="notice hidden" id="g-ann"></div>' +
      '<div class="notice hidden" id="g-alerts"></div>' +
      '<div class="tabs" id="g-views"><button class="tab" data-view="posts">资源</button>' +
      '<button class="tab" data-view="members">成员与邀请</button><button class="tab" data-view="seeds">我的保种</button><button class="tab" data-view="settings">群设置</button></div>' +
      '<div class="msg" id="g-msg"></div><div id="g-body"></div></div>' +
      '<div id="g-dlg" class="hidden"></div>'
  }

  function syncPanels() {
    var wrap = $('#g-manage', root)
    if (!wrap) return
    var onboard = !S.openPanel && !S.groups.length
    var showCreate = onboard || S.openPanel === 'create'
    var showJoin = onboard || S.openPanel === 'join'
    var showBackup = S.openPanel === 'backup'
    wrap.classList.toggle('hidden', !(showCreate || showJoin || showBackup))
    wrap.classList.toggle('grid2', onboard)
    $('#g-panel-create', root).classList.toggle('hidden', !showCreate)
    $('#g-panel-join', root).classList.toggle('hidden', !showJoin)
    $('#g-panel-backup', root).classList.toggle('hidden', !showBackup)
    RU.$all('.g-panel-close', wrap).forEach(function (b) { b.classList.toggle('hidden', onboard) })
    RU.$all('[data-g="panel"]', root).forEach(function (b) {
      b.classList.toggle('primary', b.getAttribute('data-panel') === S.openPanel)
    })
    DriveCat.resize()
  }

  function count(v) { var n = Number(v); return isFinite(n) && n > 0 ? Math.floor(n) : 0 }

  // 2.19：群列表角标（未读 / 待审 / 有更新 / 校验中）；计数一律先转数字再 esc
  function groupBadges(g) {
    var out = ''
    var unread = count(g.unread_count)
    var pend = count(g.pending_count)
    if (unread) out += ' <span class="badge info" data-badge="unread">' + esc(unread > 99 ? '99+' : unread) + ' 条新资源</span>'
    if (pend && g.role === 'owner') out += ' <span class="badge warn" data-badge="pending">' + esc(pend) + ' 人待审</span>'
    if (g.has_update === true) out += ' <span class="badge warn" data-badge="update">已存资源有更新</span>'
    if (g.status === 'verifying') out += ' <span class="badge info" data-badge="verifying">校验中</span>'
    return out
  }

  function groupChip(g) {
    var st = STATUS[g.status] || [g.status, '']
    var name = (g.profile || {}).name || g.group_id
    var state = g.status === 'active' ? (g.online ? '在线' : '离线') : st[0]
    return '<button class="btn' + (g.group_id === S.gid ? ' primary' : '') + '" data-gid="' + esc(g.group_id) + '">' +
      esc(name) + ' · ' + (g.role === 'owner' ? '群主' : '成员') + ' · ' + esc(state) + ' · ' +
      esc(count(g.post_count)) + ' 个资源' + groupBadges(g) + '</button>'
  }

  function renderList() {
    $('#g-list', root).innerHTML = S.groups.length
      ? '<div class="row">' + S.groups.map(groupChip).join('') + '</div>'
      : '<div class="empty-state">还没有加入任何群。在下方建群，或粘贴群友发给你的邀请链接加入。</div>'
    syncPanels()
  }

  function loadGroups() {
    clearTimeout(timer)
    return api('GET', '/groups').then(function (res) {
      S.groups = arr(res, 'groups')
      S.seriesSupported = !!(res && res.series_sync_supported)
      S.pollSupported = !!(res && res.series_poll_supported)
      if (S.gid && !cur()) S.gid = null
      if (!S.gid && S.groups.length) S.gid = S.groups[0].group_id
      renderList()
      renderDetail()
    }).catch(function (err) { RU.setMsg($('#g-list', root), err.message, 'err') })
      .then(function () { timer = setTimeout(refreshQuiet, 20000) })
  }

  function refreshQuiet() {          // 只刷新群列表（在线状态 / 资源数），不重画详情，避免冲掉正在填的表单
    if (!root.closest('.panel.active')) return
    var snapOps = Object.assign(Object.create(null), S.localOpByGid)
    api('GET', '/groups').then(function (res) {
      var prev = Object.create(null)
      S.groups.forEach(function (x) { if (x && x.group_id) prev[x.group_id] = x })
      S.groups = arr(res, 'groups').map(function (g) {
        if (g && g.group_id && (S.localOpByGid[g.group_id] || 0) !== (snapOps[g.group_id] || 0) && prev[g.group_id]) {
          return pickLocalPatch(g, prev[g.group_id], LOCAL_KEYS)
        }
        return g
      })
      renderList()
    })
      .catch(function () {})
      .then(function () { timer = setTimeout(refreshQuiet, 20000) })
  }

  function renderDetail() {
    // ⑧：重建详情视图时关闭仍打开的旧弹窗（closeDialog 会 dlgSeq++ 并清空 S.trees），
    // 旧弹窗不会悬浮在新视图上，其晚到回调也因 vseq / dlgSeq 双重失效而被丢弃
    var dlgBox = $('#g-dlg', root)
    if (dlgBox && !dlgBox.classList.contains('hidden')) closeDialog()
    S.vseq++                           // P2-06：换群 / 换子页后，之前发出的请求回调一律作废
    destroyDefaultPicker()
    S.defaultPickerOpen = false
    S.localBusy = false
    S.localSeq++
    var g = cur()
    $('#g-detail', root).classList.toggle('hidden', !g)
    if (!g) return
    if (S.authors && S.authors.gid !== g.group_id) S.authors = null
    if (S.info && S.info.gid !== g.group_id) S.info = null
    var ann = (g.profile || {}).announcement
    var annEl = $('#g-ann', root)
    annEl.classList.toggle('hidden', !ann)
    annEl.textContent = ann ? '📢 ' + ann : ''
    Array.prototype.forEach.call(root.querySelectorAll('#g-views .tab'), function (t) {
      t.classList.toggle('active', t.getAttribute('data-view') === S.view)
    })
    msg('')
    $('#g-alerts', root).classList.add('hidden')
    if (g.status !== 'active') {
      var st = STATUS[g.status] || [g.status, '']
      var btn = g.status === 'pending' ? '<button class="btn primary" data-g="refresh">检查审批结果</button>'
        : g.status === 'verifying' ? '<button class="btn primary" data-g="refresh">重新校验</button>'
          : '<button class="btn danger" data-g="forget">清除本机记录</button>'
      $('#g-body', root).innerHTML = '<div class="notice">这个群当前状态：<span class="badge ' + esc(st[1]) + '">' +
        esc(g.status_text || st[0]) + '</span>' +
        (g.verify_error ? '<div class="msg err">' + esc(g.verify_error) + '</div>' : '') +
        (g.status === 'verifying' ? '<div class="hint">正在用本机凭证校验群资料能否解密；若一直失败，请核对邀请链接或重新导入备份。</div>' : '') +
        '</div><div class="row">' + btn + '</div>'
      return
    }
    loadAlerts()
    if (S.view === 'posts') loadPosts(true)
    else if (S.view === 'members') loadMembers()
    else if (S.view === 'seeds') loadSeeds()
    else renderSettings()
  }

  // ── 资源 ──

  // 已存状态：优先用台账的 status（unsaved / partial / complete / has_update），兼容旧字段
  function savedStatus(s) {
    if (!s || typeof s !== 'object') return 'unsaved'
    var st = s.status
    if (st === 'unsaved' || st === 'partial' || st === 'complete' || st === 'has_update') return st
    if (!s.saved) return 'unsaved'
    return s.has_update ? 'has_update' : s.complete ? 'complete' : 'partial'
  }

  function savedBadge(s) {
    var st = savedStatus(s)
    if (st === 'unsaved') return ''
    if (st === 'has_update') return '<span class="badge warn" data-saved="has_update">有更新</span>'
    if (st === 'complete') {
      return '<span class="badge ok" data-saved="complete">' + (s.manual_marked ? '已标记已存' : '已存') + '</span>'
    }
    var total = s.total != null ? s.total : (s.file_count != null ? s.file_count : '?')
    return '<span class="badge info" data-saved="partial">已存 ' + esc(count(s.saved_count)) + '/' + esc(total) +
      (s.count_exact === false ? '（约）' : '') + '</span>'
  }

  function postBtnsHtml(p) {
    var c = p.card && typeof p.card === 'object' ? p.card : {}
    var s = p.saved && typeof p.saved === 'object' ? p.saved : {}
    var g = cur()
    var author = !!g && p.author_member_id === g.member_id     // 只有发布设备有本机发布记录，能同步连载 / 编辑 / 换文件
    var mine = !!g && (g.role === 'owner' || author)
    var st = savedStatus(s)
    var saved = st !== 'unsaved'
    return '<button class="btn small primary" data-p="save">秒存</button>' +
      '<button class="btn small" data-p="detail">详情 / 勾选秒存</button>' +
      (saved && st !== 'complete' ? '<button class="btn small primary" data-p="inc">增量秒存</button>' : '') +
      (saved ? '<button class="btn small" data-p="follow" data-next-follow="' + (s.auto_follow ? '0' : '1') + '">' +
        (s.auto_follow ? '关闭追更' : '开启追更') + '</button>' : '') +
      (saved ? '<button class="btn small" data-p="unmark">清除已存</button>' : '<button class="btn small" data-p="mark">标记已存</button>') +
      '<button class="btn small" data-p="report">' + (p.my_report ? '取消失效标记' : '标记失效') + '</button>' +
      (author && c.is_series ? '<button class="btn small" data-p="series-sync">同步更新</button>' +
        '<button class="btn small" data-p="auto-sync">同步设置</button>' : '') +
      (author ? '<button class="btn small" data-p="edit">编辑</button><button class="btn small" data-p="files">更换文件</button>'
        : '<button class="btn small" data-p="claim">认领保种</button>') +
      (mine ? '<button class="btn small danger" data-p="delete">撤回</button>' : '')
  }

  function postHtml(p) {
    var c = p.card && typeof p.card === 'object' ? p.card : {}
    var s = p.saved && typeof p.saved === 'object' ? p.saved : {}
    var st = savedStatus(s)
    var saved = st !== 'unsaved'
    var seeders = count(p.online_seeders)
    var reports = count(p.invalid_reports)
    var tags = (Array.isArray(c.tags) ? c.tags : []).map(function (t) { return '<span class="badge">#' + esc(t) + '</span>' }).join(' ')
    var files = (Array.isArray(p.matched_files) ? p.matched_files : []).slice(0, 3)
    var btns = postBtnsHtml(p)
    return '<div class="card" data-post="' + esc(p.post_id) + '">' +
      '<div class="card-head"><span class="card-title">#' + esc(p.seq) + ' ' + esc(c.title || '（无标题）') + '</span>' + savedBadge(s) +
      (s.auto_follow ? '<span class="badge follow" data-follow-tag>追更中</span>' : '') +
      (seeders ? '<span class="badge ok">' + esc(seeders) + ' 人在线保种</span>' : '<span class="badge warn">暂无在线保种</span>') +
      (reports ? '<span class="badge err">' + esc(reports) + ' 人标记失效</span>' : '') + '</div>' +
      '<div class="meta"><span>' + esc(count(c.file_count)) + ' 个文件 · ' + esc(RU.fmtSize(count(c.total_size))) + '</span>' +
      '<span>r' + esc(p.revision) + '</span><span>更新于 ' + esc(RU.fmtTime(p.updated_at)) + '</span>' +
      (saved && s.target_label ? '<span data-saved-target>上次存到 ' + esc(s.target_label) + '</span>' : '') + '</div>' +
      (tags ? '<div class="meta">' + tags + '</div>' : '') +
      (c.description ? '<div class="hint">' + esc(c.description) + '</div>' : '') +
      (files.length ? '<div class="meta" data-matched>命中文件：' + files.map(function (f) {
        return '<span class="mono">' + esc(f) + '</span>'
      }).join('') + '</div>' : '') +
      '<div class="row end" data-post-btns>' + btns + '</div><div class="g-save hidden"></div><div class="g-claim hidden"></div></div>'
  }

  // 关键词 / 发布者 / 在线筛选交给后端（q / author / online_only）；本地只做「隐藏已存」
  function match(p) { return !(S.hideSaved && savedStatus(p.saved) === 'complete') }
  function filtering() { return !!(S.keyword || S.author || S.onlineOnly) }

  var POST_SORTS = [
    ['default', '默认排序'],
    ['time_desc', '时间 最新'],
    ['time_asc', '时间 最早'],
    ['name_asc', '名称 A→Z'],
    ['name_desc', '名称 Z→A'],
    ['size_desc', '大小 大→小'],
    ['size_asc', '大小 小→大'],
    ['seeders_desc', '保种 多→少'],
  ]

  function sortPosts(list) {
    if (!S.sort || S.sort === 'default') return list
    var key = S.sort
    function cmpTitle(a, b) {
      var ta = String((a && a.card && a.card.title) || '')
      var tb = String((b && b.card && b.card.title) || '')
      return ta.localeCompare(tb, 'zh-CN', { numeric: true, sensitivity: 'base' })
    }
    return list.slice().sort(function (a, b) {
      var diff = 0
      if (key === 'time_desc') diff = (Number(b.updated_at) || 0) - (Number(a.updated_at) || 0)
      else if (key === 'time_asc') diff = (Number(a.updated_at) || 0) - (Number(b.updated_at) || 0)
      else if (key === 'name_asc') diff = cmpTitle(a, b)
      else if (key === 'name_desc') diff = cmpTitle(b, a)
      else if (key === 'size_desc') diff = count(b.card && b.card.total_size) - count(a.card && a.card.total_size)
      else if (key === 'size_asc') diff = count(a.card && a.card.total_size) - count(b.card && b.card.total_size)
      else if (key === 'seeders_desc') diff = count(b.online_seeders) - count(a.online_seeders)
      return diff || ((Number(b.seq) || 0) - (Number(a.seq) || 0))
    })
  }

  function renderPosts() {
    var box = $('#g-posts', root)
    if (!box) return
    Object.keys(S.pickers).forEach(function (k) { if (S.pickers[k] && S.pickers[k].destroy) S.pickers[k].destroy() })
    Object.keys(S.claimPickers).forEach(function (k) { if (S.claimPickers[k] && S.claimPickers[k].destroy) S.claimPickers[k].destroy() })
    S.pickers = {}
    S.claimPickers = {}
    var shown = sortPosts(S.posts.filter(match))
    box.innerHTML = shown.length ? shown.map(postHtml).join('')
      : '<div class="empty-state">' + (S.posts.length || filtering() ? '没有符合条件的资源'
        : '群里还没有资源。点上方「发布资源」选网盘文件发布，或「从已有分享发布」复用本机的普通分享。') + '</div>'
    RU.$all('[data-post]', box).forEach(function (el) { applyBusyBtns(el, S.gid, el.getAttribute('data-post')) })
    DriveCat.resize()
  }

  function authorOptions() {
    var list = S.authors && S.authors.gid === S.gid ? S.authors.list : []
    var has = false
    var html = list.map(function (m) {
      if (m.member_id === S.author) has = true
      return '<option value="' + esc(m.member_id) + '"' + (m.member_id === S.author ? ' selected' : '') + '>' +
        esc(m.nickname || m.member_id) + '</option>'
    }).join('')
    if (S.author && !has) html += '<option value="' + esc(S.author) + '" selected>' + esc(S.author) + '</option>'
    return '<option value="">全部发布者</option>' + html
  }

  function sortOptions() {
    return POST_SORTS.map(function (pair) {
      return '<option value="' + pair[0] + '"' + (pair[0] === S.sort ? ' selected' : '') + '>' + esc(pair[1]) + '</option>'
    }).join('')
  }

  function postsToolbar() {
    return '<div class="row posts-search">' +
      '<input type="text" id="gp-q" maxlength="' + LIM.q + '" placeholder="搜索片名 / 标签 / 简介 / 文件名" value="' +
      esc(S.keyword) + '">' +
      '<select id="gp-author">' + authorOptions() + '</select>' +
      '<select id="gp-sort" aria-label="排序方式">' + sortOptions() + '</select></div>' +
      '<div class="row posts-actions">' +
      '<label class="row"><input type="checkbox" id="gp-online"' + (S.onlineOnly ? ' checked' : '') + '> 仅看在线保种</label>' +
      '<label class="row"><input type="checkbox" id="gp-hide"' + (S.hideSaved ? ' checked' : '') + '> 隐藏已存</label>' +
      '<button class="btn small" data-g="sync">同步</button>' +
      '<div class="row end posts-publish"><button class="btn small primary" data-g="publish">发布资源</button>' +
      '<button class="btn small" data-g="publish-share">从已有分享发布</button></div></div>'
  }

  // 发布者下拉：用成员列表（只取 active）填充，每个群只拉一次
  function loadAuthors(t) {
    if (S.authors && S.authors.gid === t.gid) return
    api('GET', gp('/members', t.gid)).then(function (res) {
      if (!sameGroup(t)) return
      S.authors = { gid: t.gid, list: arr(res, 'members').filter(function (m) {
        return m && m.status === 'active' && typeof m.member_id === 'string'
      }) }
      var sel = $('#gp-author', root)
      if (sel && live(t)) sel.innerHTML = authorOptions()
    }).catch(function () {})
  }

  function postsQuery(sync) {
    var q = []
    if (!sync) q.push('sync=false')
    if (S.keyword) q.push('q=' + encodeURIComponent(S.keyword.slice(0, LIM.q)))
    if (S.author) q.push('author=' + encodeURIComponent(S.author))
    if (S.onlineOnly) q.push('online_only=true')
    return q.length ? '?' + q.join('&') : ''
  }

  function loadPosts(sync) {
    if (S.filterGid !== S.gid) { S.keyword = ''; S.author = ''; S.onlineOnly = false; S.filterGid = S.gid }
    $('#g-body', root).innerHTML = postsToolbar() + '<div id="g-posts"><div class="hint">加载中…</div></div>'
    loadAuthors(ticket())
    return fetchPosts(sync, true)
  }

  // 拉资源列表（搜索 / 筛选 / 操作后刷新都走这里）：只重画 #g-posts，不冲掉正在输入的搜索框
  function fetchPosts(sync, markAfter) {
    var t = ticket()
    var n = ++S.pseq
    return api('GET', gp('/posts', t.gid) + postsQuery(sync)).then(function (res) {
      if (!live(t) || n !== S.pseq) return
      S.posts = arr(res, 'posts')
      if (res && res.warning) msg('同步失败，显示的是本地缓存：' + res.warning, 'warn')
      renderPosts()
      renderAlerts()
      if (markAfter) markRead(t)
    }).catch(function (err) { if (live(t) && n === S.pseq) msg(err.message, 'err') })
  }

  // 2.19：资源列表加载成功后推进本群已读水位，并用返回的群视图刷新角标
  function markRead(t) {
    api('POST', gp('/mark-read', t.gid)).then(function (view) {
      if (!root || !view || typeof view !== 'object' || (view.group_id && view.group_id !== t.gid)) return
      S.groups = S.groups.map(function (x) { return x.group_id === t.gid ? Object.assign({}, x, view) : x })
      renderList()
    }).catch(function () {})
  }

  function hasDefaultTarget(g) {
    return !!g && typeof g.default_drive_id === 'number' && isFinite(g.default_drive_id) && g.default_drive_id > 0
  }

  function defaultTargetText(g) {
    if (!hasDefaultTarget(g)) return ''
    var drive = g.default_drive_name ? String(g.default_drive_name) : ('网盘 #' + g.default_drive_id)
    var pid = g.default_parent_id != null ? String(g.default_parent_id) : '0'
    var raw = String(g.default_target_label || '').trim()
    var trimmed = raw.replace(/^\/+/, '').replace(/\/+$/, '')
    if (pid && pid !== '0' && !trimmed) return drive + ' 目录 #' + pid
    var path = raw || '/'
    if (path.charAt(0) !== '/') path = '/' + path
    return drive + ' ' + path
  }

  function defaultSaveUi(g) {
    if (!hasDefaultTarget(g)) {
      return {
        ok: false,
        tip: '尚未在群设置里设置默认目录',
        hint: '<div class="hint" style="margin-top:4px">尚未设置本群默认目录，请先在「群设置」中选择</div>',
      }
    }
    var text = defaultTargetText(g)
    if (g.default_drive_available === false) {
      return {
        ok: false,
        tip: '默认目录所属网盘不可用，请到群设置重新选择',
        hint: '<div class="msg warn" style="margin-top:4px">本群默认目录（' + esc(text) + '）所属网盘不可用，请到「群设置」重新选择</div>',
      }
    }
    return {
      ok: true,
      tip: '存到 ' + text,
      hint: '<div class="hint" style="margin-top:4px">本群默认目录：' + esc(text) + '</div>',
    }
  }

  function isSeriesCard(post) {
    return !!(post && post.card && post.card.is_series === true)
  }

  function defaultFollowChecked(saved) {
    var s = saved && typeof saved === 'object' ? saved : {}
    return s.drive_id != null ? s.auto_follow === true : true
  }

  function syncInlineFollow(box, post) {
    if (!box || box.dataset.followTouched === '1') return
    var cb = $('.g-save-follow', box)
    if (cb) cb.checked = defaultFollowChecked(post && post.saved)
  }

  function setInlineSaveLocked(box, locked) {
    if (!box) return
    var def = defaultSaveUi(cur())
    var goBtn = $('[data-p="save-go"]', box)
    var defBtn = $('[data-p="save-default"]', box)
    if (goBtn) goBtn.disabled = !!locked
    if (defBtn) defBtn.disabled = !!locked || !def.ok
  }

  function syncCardSaved(pid, freshSaved) {
    // R2-P1-04 / R3-P2-03：刷新台账时同步更新内存状态、整组操作按钮（复用 postBtnsHtml，不触碰 .g-save/.g-claim）、
    // 追更/目标标签与已存徽标，保证首次保存前后及清除前后按钮集合与实际 PUT 方向完全一致
    if (!freshSaved || typeof freshSaved !== 'object') return
    var localPost = findPost(pid)
    if (localPost) localPost.saved = freshSaved
    var cardEl = RU.$all('[data-post]', root).filter(function (el) { return el.getAttribute('data-post') === pid })[0]
    if (!cardEl) return
    var btnRow = $('[data-post-btns]', cardEl)
    if (btnRow && localPost) {
      btnRow.innerHTML = postBtnsHtml(localPost)
      applyBusyBtns(cardEl, S.gid, pid)
    }
    var saved = savedStatus(freshSaved) !== 'unsaved'
    var followOn = freshSaved.auto_follow === true
    var meta = $('.meta', cardEl)
    if (meta) {
      var targetTag = $('[data-saved-target]', meta)
      if (saved && freshSaved.target_label) {
        if (!targetTag) {
          targetTag = document.createElement('span')
          targetTag.setAttribute('data-saved-target', '')
          meta.appendChild(targetTag)
        }
        targetTag.textContent = '上次存到 ' + String(freshSaved.target_label)
      } else if (targetTag) {
        targetTag.remove()
      }
    }
    var head = $('.card-head', cardEl)
    if (head) {
      var oldBadge = $('[data-saved]', head)
      var html = savedBadge(freshSaved)
      if (oldBadge) {
        if (html) oldBadge.outerHTML = html
        else oldBadge.remove()
      } else if (html) {
        var titleEl = $('.card-title', head)
        if (titleEl) titleEl.insertAdjacentHTML('afterend', html)
      }
      var followTag = $('[data-follow-tag]', head)
      if (followOn && !followTag) {
        var anchor = $('[data-saved]', head) || $('.card-title', head)
        if (anchor) anchor.insertAdjacentHTML('afterend', '<span class="badge follow" data-follow-tag>追更中</span>')
      } else if (!followOn && followTag) {
        followTag.remove()
      }
    }
  }

  function toggleSave(cardEl, pid) {
    var box = $('.g-save', cardEl)
    if (!box.classList.contains('hidden')) {
      box.classList.add('hidden')
      delete box.dataset.syncSeq
      delete box.dataset.syncing
      delete box.dataset.followTouched    // R3-P2-04：限定 followTouched 仅对当次打开有效，重开恢复同步与加载锁
      return
    }
    box.classList.remove('hidden')
    var t = ticket()
    var post = findPost(pid)
    var isSeries = isSeriesCard(post)
    var followChecked = defaultFollowChecked(post && post.saved)
    if (!S.pickers[pid]) {
      var def = defaultSaveUi(cur())
      var followHtml = isSeries
        ? '<label class="row" style="margin-top:6px"><input type="checkbox" class="g-save-follow"' +
          (followChecked ? ' checked' : '') + '> 有更新时自动追更（只存新增文件到同一目录）</label>'
        : ''
      box.innerHTML = '<div class="g-pick"></div>' + def.hint + followHtml +
        '<div class="row end">' +
        '<button class="btn" data-p="save-default" title="' + esc(def.tip) + '"' + (def.ok ? '' : ' disabled') + '>存到本群默认目录</button>' +
        '<button class="btn primary" data-p="save-go">秒存到选中目录</button></div>'
      delete box.dataset.followTouched
      var cb = $('.g-save-follow', box)
      if (cb) {
        cb.addEventListener('change', function () {
          box.dataset.followTouched = '1'
          if (box.dataset.syncing === '1') {
            delete box.dataset.syncing
            setInlineSaveLocked(box, false)
          }
        })
      }
      S.pickers[pid] = RU.DirPicker($('.g-pick', box), {})
    } else {
      syncInlineFollow(box, post)
    }
    if (isSeries) {
      // R2-P2-01 / R2-P1-04：显式传 sync=false 纯本地读取（不触发 Relay 同步），按请求序号与 DOM 实例防乱序覆盖，
      // 刷新未完成前临时禁用提交按钮（用户手动点勾选框则立即解除），防止快速提交带出过期默认勾选
      var seq = (S.inlineSyncSeq = (S.inlineSyncSeq || 0) + 1)
      box.dataset.syncSeq = String(seq)
      if (box.dataset.followTouched !== '1') {
        box.dataset.syncing = '1'
        setInlineSaveLocked(box, true)
      }
      api('GET', gp('/posts?sync=false', t.gid)).then(function (res) {
        if (!live(t) || !box.isConnected || box.classList.contains('hidden') || box.dataset.syncSeq !== String(seq)) return
        var fresh = arr(res, 'posts').filter(function (p) { return p && p.post_id === pid })[0]
        if (fresh && fresh.saved && typeof fresh.saved === 'object') {
          syncCardSaved(pid, fresh.saved)
          syncInlineFollow(box, findPost(pid) || fresh)
        }
      }).catch(function () {}).then(function () {
        if (!live(t) || !box.isConnected || box.classList.contains('hidden') || box.dataset.syncSeq !== String(seq)) return
        if (box.dataset.syncing === '1') {
          delete box.dataset.syncing
          setInlineSaveLocked(box, false)
        }
      })
    }
    DriveCat.resize()
  }

  function findPost(pid) { return S.posts.filter(function (p) { return p.post_id === pid })[0] || null }
  function pidPath(pid, rest) { return '/posts/' + encodeURIComponent(pid) + (rest || '') }
  function refreshAfter(t) { if (live(t)) return fetchPosts(false) }

  function startSave(pid, useDefault, btn) {
    var t0 = ticket()
    var body = {}
    if (!useDefault) {
      var t = S.pickers[pid] && S.pickers[pid].get()
      if (!t || !t.drive_id) { msg('请先选择网盘和目录', 'err'); return }
      body = { drive_id: t.drive_id, parent_id: t.parent_id, target_label: t.label || '' }
    }
    var cardEl = btn && btn.closest ? btn.closest('[data-post]') : null
    var followCb = cardEl ? $('.g-save-follow', cardEl) : null
    if (followCb) body.enable_auto_follow = !!followCb.checked
    busy(btn, api('POST', gp(pidPath(pid, '/save'), t0.gid), body))
      .then(function (task) { started(task, body.enable_auto_follow === true); return refreshAfter(t0) }).catch(fail)
  }

  // ── 资源详情：目录树勾选秒存（GET /posts/{pid} → POST /posts/{pid}/save + selected_*） ──

  function openDetail(pid) {
    var t = ticket()
    var post = findPost(pid)
    var title = post ? '#' + post.seq + ' ' + ((post.card || {}).title || '（无标题）') : '资源详情'
    var isSeries = isSeriesCard(post)
    var followChecked = defaultFollowChecked(post && post.saved)
    var followHtml = isSeries
      ? '<label class="row" style="margin-top:6px"><input type="checkbox" id="gd-follow"' +
        (followChecked ? ' checked' : '') + '> 有更新时自动追更（只追未来新增文件，不补存未勾选项）</label>'
      : ''
    var def = defaultSaveUi(cur())
    dialog(esc(title),
      '<div id="gd-info" class="hint">加载文件清单中…</div><div id="gd-tree" class="tree rf-tree"></div>' +
      '<div class="row"><label class="row"><input type="checkbox" id="gd-all" checked> 全选</label>' +
      '<span class="hint" id="gd-count"></span></div><div id="gd-pick"></div>' + def.hint + followHtml,
      '<button class="btn" data-g="detail-save-default" title="' + esc(def.tip) + '"' + (def.ok ? '' : ' disabled') + '>存到本群默认目录</button>' +
      '<button class="btn primary" data-g="detail-save">秒存勾选项到选中目录</button>')
    var dt = dlgTicket()             // P2-06：dialog() 已递增代次，票据必须在其后记录
    S.trees = {
      kind: 'detail', gid: t.gid, pid: pid, revision: null, followTouched: false,
      tree: null, picker: RU.DirPicker($('#gd-pick', root), {}),
    }
    var gdFollow = $('#gd-follow', root)
    if (gdFollow) {
      gdFollow.addEventListener('change', function () {
        if (S.trees.kind === 'detail' && S.trees.pid === pid) S.trees.followTouched = true
      })
    }
    api('GET', gp(pidPath(pid), t.gid)).then(function (d) {
      var st = S.trees
      if (!dlgLive(dt) || st.kind !== 'detail' || st.pid !== pid) return
      // P1-05：记录详情实际展示的清单 revision，部分勾选提交时传 expected_revision 防升版误跳过
      st.revision = (d && typeof d.revision === 'number' && Number.isInteger(d.revision) && d.revision >= 1)
        ? d.revision : null
      // P2-05 / R2-P1-04：用详情接口带回的最新台账同步复选框与卡片按钮状态（用户已手动切换时不覆盖复选框）
      if (d && d.saved && typeof d.saved === 'object') {
        syncCardSaved(pid, d.saved)
        if (!st.followTouched) {
          var fcb = $('#gd-follow', root)
          if (fcb) fcb.checked = defaultFollowChecked(d.saved)
        }
      }
      var items = (d && Array.isArray(d.items) ? d.items : []).filter(function (i) {
        return i && i.id != null && typeof i.path === 'string'
      }).map(function (i) { return { id: String(i.id), path: i.path, size: count(i.size), has_preid: !!i.has_preid } })
      var dirs = (d && Array.isArray(d.empty_dirs) ? d.empty_dirs : []).filter(function (p) { return typeof p === 'string' })
      $('#gd-info', root).textContent = count(d && d.file_count != null ? d.file_count : items.length) + ' 个文件 · ' +
        RU.fmtSize(count(d && d.total_size)) + (dirs.length ? ' · ' + dirs.length + ' 个空目录' : '') +
        '。可只勾选需要的文件 / 空目录。'
      st.tree = RU.TreeSelect($('#gd-tree', root), items, dirs, function (tree) {
        var c = $('#gd-count', root)
        if (c) c.textContent = '已选 ' + tree.selectedFileCount() + ' / ' + items.length + ' 个文件 · ' + RU.fmtSize(tree.selectedSize())
        var all = $('#gd-all', root)
        if (all) all.checked = tree.allSelected()
      })
      DriveCat.resize()
    }).catch(function (err) {
      if (dlgLive(dt) && S.trees.kind === 'detail' && S.trees.pid === pid) {
        $('#gd-info', root).textContent = ''
        dlgMsg(err.message, 'err')
      }
    })
  }

  function detailSave(useDefault, btn) {
    var d = S.trees
    if (d.kind !== 'detail' || d.gid !== S.gid) return
    if (!d.tree) { dlgMsg('文件清单还没加载好', 'err'); return }
    if (!d.tree.selectedFileCount() && !d.tree.selectedEmptyCount()) { dlgMsg('请至少勾选一个文件或空目录', 'err'); return }
    var body = {}
    if (!useDefault) {
      var t = d.picker && d.picker.get()
      if (!t || !t.drive_id) { dlgMsg('请先选择网盘和目录', 'err'); return }
      body = { drive_id: t.drive_id, parent_id: t.parent_id, target_label: t.label || '' }
    }
    if (!d.tree.allSelected()) {
      body.selected_item_ids = d.tree.selectedIds()
      body.selected_empty_dirs = d.tree.selectedEmptyDirs()
      if (typeof d.revision === 'number' && d.revision >= 1) body.expected_revision = d.revision
    }   // 全选时不传子集
    var followCb = $('#gd-follow', root)
    if (followCb) body.enable_auto_follow = !!followCb.checked
    var t0 = ticket()
    var dt = dlgTicket()             // P2-06：只有发起请求的那个弹窗仍在时才关闭 / 写提示
    busy(btn, api('POST', gp(pidPath(d.pid, '/save'), d.gid), body)).then(function (task) {
      if (dlgLive(dt)) closeDialog()
      started(task, body.enable_auto_follow === true)   // 任务已在后端创建：提示照常
      return refreshAfter(t0)
    }).catch(function (err) { if (dlgLive(dt)) dlgMsg(err.message, 'err') })
  }

  // ── 作者：编辑卡片（PATCH /posts/{pid}，只提交改动字段） / 更换文件（PUT /posts/{pid}/files） ──

  function cardFields(prefix, c, withSummary) {
    return field('标题（最多 ' + LIM.title + ' 字' + (withSummary ? '' : '，留空用文件名') + '）',
      input(prefix + '-title', c.title, ' maxlength="' + LIM.title + '"')) +
      field('简介（最多 ' + LIM.cdesc + ' 字）', area(prefix + '-desc', c.description, 3, LIM.cdesc)) +
      field('标签（逗号或空格分隔，最多 ' + LIM.tags + ' 个，每个 ≤ ' + LIM.tag + ' 字）',
        input(prefix + '-tags', (Array.isArray(c.tags) ? c.tags : []).join(', '), ' maxlength="' + (LIM.tags * (LIM.tag + 2)) + '"')) +
      (withSummary ? field('更新说明（可选，最多 ' + LIM.summary + ' 字）', input(prefix + '-sum', '', ' maxlength="' + LIM.summary + '"')) : '')
  }

  function openEdit(pid) {
    var post = findPost(pid)
    var c = post && post.card && typeof post.card === 'object' ? post.card : {}
    dialog('编辑资源卡片', cardFields('ge', c, true), '<button class="btn primary" data-g="edit-save">保存</button>')
    S.trees = { kind: 'edit', gid: S.gid, pid: pid, base: {
      title: String(c.title || ''), description: String(c.description || ''),
      tags: (Array.isArray(c.tags) ? c.tags : []).map(String) } }
  }

  function saveEdit(btn) {
    var e = S.trees
    if (e.kind !== 'edit' || e.gid !== S.gid) return
    var body = {}
    var title = val('ge-title')
    if (!title) { dlgMsg('标题不能为空', 'err'); return }
    if (title !== e.base.title) body.title = title
    var desc = val('ge-desc')
    if (desc !== e.base.description) body.description = desc
    var tags = parseTags(raw('ge-tags'))
    if (tags.join('\n') !== e.base.tags.join('\n')) body.tags = tags
    var sum = val('ge-sum')
    if (sum) body.change_summary = sum
    if (!Object.keys(body).length) { dlgMsg('没有任何修改', 'warn'); return }
    var t0 = ticket()
    var dt = dlgTicket()             // P2-06：旧弹窗晚到的回调不关闭 / 不污染新弹窗
    busy(btn, api('PATCH', gp(pidPath(e.pid), e.gid), body)).then(function () {
      if (dlgLive(dt)) closeDialog()
      DriveCat.toast('资源卡片已更新', 'success')
      return refreshAfter(t0)
    }).catch(function (err) { if (dlgLive(dt)) dlgMsg(err.message, 'err') })
  }

  function openFiles(pid) {
    dialog('更换 / 重新扫描资源文件',
      '<p class="hint">勾选新的网盘文件或目录后点「用勾选项替换」；只想把原目录里新增 / 删除的文件同步上去，点「按原选择重新扫描」。' +
      '更新后群友会看到新版本，旧版本的保种自动失效。</p><div id="gf-pick"></div>' +
      field('更新说明（可选，最多 ' + LIM.summary + ' 字）', input('gf-sum', '', ' maxlength="' + LIM.summary + '"')),
      '<button class="btn" data-g="files-rescan">按原选择重新扫描</button>' +
      '<button class="btn primary" data-g="files-save">用勾选项替换</button>')
    S.trees = { kind: 'files', gid: S.gid, pid: pid, picker: RU.DirPicker($('#gf-pick', root), { files: true }) }
  }

  function pickedItems(picker) {
    var t = picker && picker.get()
    var items = picker ? picker.picked() : []
    if (!t || !t.drive_id || !items.length) return null
    var parent = String(t.parent_id || '0')
    return { drive_id: t.drive_id, parent_id: parent, items: items.map(function (i) {
      return { id: String(i.id), name: String(i.name || ''), is_dir: !!i.is_dir, parent_id: i.parent_id != null ? String(i.parent_id) : parent }
    }) }
  }

  function saveFiles(rescan, btn) {
    var f = S.trees
    if (f.kind !== 'files' || f.gid !== S.gid) return
    var body = { change_summary: val('gf-sum') }
    if (!rescan) {
      var sel = pickedItems(f.picker)
      if (!sel) { dlgMsg('请选择网盘并勾选新的文件或目录', 'err'); return }
      body.drive_id = sel.drive_id
      body.parent_id = sel.parent_id
      body.items = sel.items
    }
    var t0 = ticket()
    var dt = dlgTicket()             // P2-06：旧弹窗晚到的回调不关闭 / 不污染新弹窗
    busy(btn, api('PUT', gp(pidPath(f.pid, '/files'), f.gid), body)).then(function (r) {
      if (dlgLive(dt)) closeDialog()
      var skipped = r && Array.isArray(r.skipped) ? r.skipped.length : 0
      DriveCat.toast('资源文件已更新' + (skipped ? '，' + skipped + ' 项缺少 SHA1 未加入' : ''), 'success')
      return refreshAfter(t0)
    }).catch(function (err) { if (dlgLive(dt)) dlgMsg(err.message, 'err') })
  }

  // ── 群内直接发布（POST /posts） / 复用已有分享（GET /shares → POST /posts/from-share） ──

  function cardBody(prefix) {
    var body = { description: val(prefix + '-desc'), tags: parseTags(raw(prefix + '-tags')), is_series: on(prefix + '-series') }
    var title = val(prefix + '-title')
    if (title) body.title = title
    return body
  }

  // P2-06：dt 为发起请求时的弹窗票据；旧弹窗晚到时不关闭新弹窗（发布已成功，提示与刷新照常）
  function published(r, t0, dt) {
    if (dlgLive(dt)) closeDialog()
    var c = r && r.card && typeof r.card === 'object' ? r.card : (r || {})
    var skipped = r && Array.isArray(r.skipped) ? r.skipped.length : 0
    DriveCat.toast('已发布' + (r && r.seq != null ? ' #' + count(r.seq) : '') + '：' + count(c.file_count) + ' 个文件' +
      (skipped ? '，' + skipped + ' 项缺少 SHA1 未加入' : ''), 'success')
    return refreshAfter(t0)
  }

  function openPublish() {
    var okHook = S.seriesSupported
    var okPoll = S.pollSupported
    var anyCap = okHook || okPoll
    var seriesOpts = '<div id="gpub-series-opts" class="hidden" style="margin:6px 0 0 22px;padding-left:10px;border-left:2px solid var(--border, #ddd)">' +
      check('gpub-auto', okHook ? '事件实时同步（DriveCat 上传/转存时即时同步）' : '事件实时同步（当前版本不支持文件事件）',
        okHook, okHook ? '' : ' disabled') +
      '<div class="row" style="margin-top:6px;flex-wrap:wrap">' +
      '<label class="row"><input type="checkbox" id="gpub-poll"' + (okPoll ? ' checked' : ' disabled') + '> ' +
      (okPoll ? '定时同步（检查 115 外部变动）' : '定时同步（当前版本不支持，请升级 DriveCat）') + '</label>' +
      pollSelectHtml('gpub-poll-int', 21600, !okPoll) + '</div></div>'
    dialog('发布资源到本群', '<div id="gpub-pick"></div>' + cardFields('gpub', {}, false) +
      check('gpub-series', '这是连载（之后新增文件可同步更新）', false) +
      (anyCap ? seriesOpts : '<p class="hint" style="margin-top:4px">当前 DriveCat 版本不支持自动同步，发布后可手动「同步更新」。</p>'),
      '<button class="btn primary" data-g="publish-go">发布</button>')
    S.trees = { kind: 'publish', gid: S.gid, picker: RU.DirPicker($('#gpub-pick', root), { files: true }) }
  }

  function doPublish(btn) {
    var p = S.trees
    if (p.kind !== 'publish' || p.gid !== S.gid) return
    var sel = pickedItems(p.picker)
    if (!sel) { dlgMsg('请选择网盘并勾选要发布的文件或目录', 'err'); return }
    var body = Object.assign({ drive_id: sel.drive_id, parent_id: sel.parent_id, items: sel.items }, cardBody('gpub'))
    if (body.is_series) {
      body.auto_sync = !!(S.seriesSupported && on('gpub-auto'))
      body.poll_interval = (S.pollSupported && on('gpub-poll'))
        ? Number((($('#gpub-poll-int', root) && $('#gpub-poll-int', root).value) || 21600)) : 0
    }
    var t0 = ticket()
    var dt = dlgTicket()
    dlgMsg('正在扫描文件并发布，文件多时需要一会儿…')
    busy(btn, api('POST', gp('/posts', p.gid), body)).then(function (r) { return published(r, t0, dt) })
      .catch(function (err) { if (dlgLive(dt)) dlgMsg(err.message, 'err') })
  }

  // ── 作者：连载同步设置弹窗（事件实时同步 + 定时平铺同步两个独立开关） ──

  function openSyncConfig(pid, btn) {
    var t0 = ticket()
    var seq = ++S.syncCfgSeq
    var baseDlg = S.dlgSeq
    var base = gp(pidPath(pid), t0.gid)
    busy(btn, api('GET', base + '/sync')).then(function (st) {
      if (!live(t0) || seq !== S.syncCfgSeq || S.dlgSeq !== baseDlg) return
      st = st || {}
      var okHook = !!st.supported
      var okPoll = !!st.poll_supported
      var hasSel = st.has_selection !== false
      var canSave = hasSel && (okHook || okPoll)
      var pollOn = okPoll && Number(st.poll_interval) > 0
      var pollVal = Number(st.poll_interval) > 0 ? Number(st.poll_interval) : 21600
      var notices = []
      if (!hasSel) notices.push('<div class="notice">本连载缺少源目录记录（例如从普通分享复用发布），请先点「更换文件」选择源目录后再开启自动同步。</div>')
      if (st.source_missing) notices.push('<div class="notice">源目录已不存在（可能被移动或删除），自动同步已暂停；请先点「同步更新」或「更换文件」。</div>')
      if (st.sync_error) notices.push('<div class="notice">同步已暂停：' + esc(st.sync_error) + '</div>')
      var hookHint = !okHook ? '当前 DriveCat 版本没有文件事件，请升级后使用'
        : (st.watching ? '监听中（' + esc(count(st.watch_count)) + ' 项）' : (st.auto_sync ? '等待建立监听' : '已关闭'))
      var pollMeta = []
      if (st.last_poll_at) pollMeta.push('上次定检：' + RU.fmtTime(st.last_poll_at))
      if (st.next_poll_at) pollMeta.push('下次预计：' + RU.fmtTime(st.next_poll_at))
      var body = notices.join('') +
        '<div style="margin:6px 0">' +
        check('gsync-auto', '事件实时同步（通过 DriveCat 上传/转存时立即同步）', !!st.auto_sync && okHook && hasSel,
          (okHook && hasSel) ? '' : ' disabled') +
        '<p class="hint" style="margin:2px 0 8px 22px">' + hookHint + '</p>' +
        '<div class="row" style="margin-top:8px;flex-wrap:wrap">' +
        '<label class="row"><input type="checkbox" id="gsync-poll"' + (pollOn && hasSel ? ' checked' : '') +
        ((okPoll && hasSel) ? '' : ' disabled') + '> 定时同步（115 平铺检查外部变动）</label>' +
        pollSelectHtml('gsync-poll-int', pollVal, !(okPoll && hasSel && pollOn)) + '</div>' +
        '<p class="hint" style="margin:2px 0 0 22px">' +
        (!okPoll ? '当前 DriveCat 版本不支持定时平铺同步，请升级后使用'
          : (pollMeta.length ? esc(pollMeta.join(' · ')) : '每轮以 115 平铺方式检查深层新增 / 删除 / 文件改名，不扫描空文件夹')) +
        '</p></div>'
      dialog('连载同步设置', body,
        canSave ? '<button class="btn primary" data-g="sync-cfg-save">保存</button>' : '')
      S.trees = { kind: 'sync-cfg', gid: t0.gid, pid: pid, okHook: okHook, okPoll: okPoll, hasSel: hasSel }
    }).catch(function (err) {
      if (live(t0) && seq === S.syncCfgSeq && S.dlgSeq === baseDlg) fail(err)
    })
  }

  function saveSyncConfig(btn) {
    var sc = S.trees
    if (sc.kind !== 'sync-cfg' || sc.gid !== S.gid || !sc.hasSel) return
    var body = {}
    if (sc.okHook) body.auto_sync = on('gsync-auto')
    if (sc.okPoll) {
      body.poll_interval = on('gsync-poll')
        ? Number((($('#gsync-poll-int', root) && $('#gsync-poll-int', root).value) || 21600)) : 0
    }
    if (!Object.keys(body).length) { dlgMsg('当前 DriveCat 版本暂不支持修改自动同步设置', 'warn'); return }
    var t0 = ticket()
    var dt = dlgTicket()
    busy(btn, api('PUT', gp(pidPath(sc.pid, '/sync-config'), sc.gid), body)).then(function (st) {
      if (dlgLive(dt)) closeDialog()
      var parts = []
      if (st && st.auto_sync) parts.push('实时同步')
      if (st && Number(st.poll_interval) > 0) parts.push('定时同步')
      DriveCat.toast(parts.length ? '同步设置已保存（已开启：' + parts.join(' + ') + '）' : '已关闭自动同步', 'success')
      return refreshAfter(t0)
    }).catch(function (err) { if (dlgLive(dt)) dlgMsg(err.message, 'err') })
  }

  function openFromShare() {
    var t = ticket()
    dialog('从已有分享发布到本群',
      '<p class="hint">复用本机普通分享的文件记录直接发布，分享密码与链接密钥不会进入群。</p>' +
      '<div id="gfs-list"><div class="hint">加载本机分享中…</div></div>' + cardFields('gfs', {}, false) +
      check('gfs-series', '这是连载', false),
      '<button class="btn primary" data-g="from-share-go">发布</button>')
    var dt = dlgTicket()             // P2-06：dialog() 已递增代次，票据必须在其后记录
    S.trees = { kind: 'share', gid: t.gid }
    api('GET', '/shares').then(function (res) {
      if (!dlgLive(dt) || S.trees.kind !== 'share') return
      var list = arr(res, 'shares').filter(function (s) { return s && typeof s.share_id === 'string' })
      $('#gfs-list', root).innerHTML = list.length ? list.map(function (s, i) {
        return '<label class="row"><input type="radio" name="gfs-pick" value="' + esc(s.share_id) + '"' + (i ? '' : ' checked') + '> ' +
          esc(s.title || s.share_id) + ' <span class="hint">' + esc(count(s.file_count)) + ' 个文件 · ' +
          esc(RU.fmtSize(count(s.total_size))) + '</span></label>'
      }).join('') : '<div class="empty-state">本机还没有普通分享。可改用「发布资源」从网盘选择文件。</div>'
      DriveCat.resize()
    }).catch(function (err) { if (dlgLive(dt) && S.trees.kind === 'share') dlgMsg(err.message, 'err') })
  }

  function doFromShare(btn) {
    var p = S.trees
    if (p.kind !== 'share' || p.gid !== S.gid) return
    var picked = root.querySelector('input[name="gfs-pick"]:checked')
    if (!picked) { dlgMsg('请选择一个本机分享', 'err'); return }
    var body = Object.assign({ share_id: picked.value }, cardBody('gfs'))
    var t0 = ticket()
    var dt = dlgTicket()             // P2-06：旧弹窗晚到的回调不关闭 / 不污染新弹窗
    busy(btn, api('POST', gp('/posts/from-share', p.gid), body)).then(function (r) { return published(r, t0, dt) })
      .catch(function (err) { if (dlgLive(dt)) dlgMsg(err.message, 'err') })
  }

  function postAction(act, pid, btn, cardEl) {
    var t0 = ticket()
    var post = findPost(pid) || {}
    var s = post.saved || {}
    var base = gp(pidPath(pid), t0.gid)
    var job
    if (act === 'save') return toggleSave(cardEl, pid)
    if (act === 'save-go' || act === 'save-default') return startSave(pid, act === 'save-default', btn)
    if (act === 'detail') return openDetail(pid)
    if (act === 'edit') return openEdit(pid)
    if (act === 'files') return openFiles(pid)
    if (act === 'claim') return toggleClaim(cardEl, pid)
    if (act === 'claim-go') return startClaim(pid, btn)
    if (act === 'auto-sync') return openSyncConfig(pid, btn)
    if (isActBusy(t0.gid, pid, act)) return
    if (act === 'series-sync') {
      job = api('POST', base + '/sync').then(function () { DriveCat.toast('已同步更新', 'success'); if (live(t0)) loadAlerts() })
    } else if (act === 'inc') job = api('POST', base + '/save-incremental', {}).then(started)
    else if (act === 'follow') {
      var nextFollow = btn && btn.hasAttribute('data-next-follow')
        ? btn.getAttribute('data-next-follow') === '1'
        : !s.auto_follow
      job = api('PUT', base + '/auto-follow?enabled=' + nextFollow).then(function (r) {
        DriveCat.toast(r.auto_follow ? '已开启追更：有新文件时自动存到上次的目录' : '已关闭追更', 'success')
      })
    } else if (act === 'mark') job = api('POST', base + '/saved')
    else if (act === 'unmark') job = api('DELETE', base + '/saved')
    else if (act === 'report') job = api(post.my_report ? 'DELETE' : 'POST', base + '/report-invalid')
    else if (act === 'delete') {
      if (!window.confirm('撤回后群友就看不到这个资源了，已存到网盘的文件不受影响。确定撤回？')) return
      job = api('DELETE', base)
    } else return
    // R4-P2-03：按 (gid, pid, act) 登记忙碌态，syncCardSaved() 重建按钮行时保留禁用，避免异步中重复点击
    S.busyActs = S.busyActs || Object.create(null)
    var bkey = busyKey(t0.gid, pid, act)
    S.busyActs[bkey] = (S.busyActs[bkey] || 0) + 1
    function releaseBusy() {
      var left = (S.busyActs[bkey] || 0) - 1
      if (left > 0) S.busyActs[bkey] = left
      else delete S.busyActs[bkey]
      // R5-P2-02：切走子页再切回时 vseq 已递增，仍需按最新计数同步当前同群同帖按钮禁用态；refreshAfter(t0) 仍受 live(t0) 保护
      syncBusyBtn(t0.gid, pid, act)
    }
    busy(btn, job).then(function () {
      releaseBusy()
      return refreshAfter(t0)
    }, function (err) {
      releaseBusy()
      fail(err)
    })
  }

  // ── 认领保种 / 我的保种 / 群告警 ──

  function toggleClaim(cardEl, pid) {
    var box = $('.g-claim', cardEl)
    if (!box.classList.contains('hidden')) { box.classList.add('hidden'); return }
    box.classList.remove('hidden')
    if (!S.claimPickers[pid]) {
      box.innerHTML = '<p class="hint">网盘里已经有同款文件？进入它们所在的<b>具体子目录</b>（递归查找），按大小和 SHA1 认领后，' +
        '本机就能帮群友应答 115 校验。为避免全盘扫描，不能认领网盘根目录。</p><div class="g-pick"></div><div class="row end">' +
        '<button class="btn primary" data-p="claim-go">认领</button></div>'
      S.claimPickers[pid] = RU.DirPicker($('.g-pick', box), {})
    }
    DriveCat.resize()
  }

  function startClaim(pid, btn) {
    var t0 = ticket()
    var t = S.claimPickers[pid] && S.claimPickers[pid].get()
    if (!t || !t.drive_id) { msg('请先选择网盘和目录', 'err'); return }
    var folder = String(t.parent_id || '0')
    if (folder === '0') { msg('不能认领整个网盘根目录：请进入存放同款文件的具体子目录后再认领', 'err'); return }
    busy(btn, api('POST', gp(pidPath(pid, '/seed/claim'), t0.gid), { drive_id: t.drive_id, folder_id: folder }))
      .then(function (r) {
        var matched = count(r && r.matched)
        var total = count(r && r.total)
        if (!matched) {
          DriveCat.toast('没有在该目录里找到同款文件（按大小 + SHA1 匹配 0 / ' + total + '），未开始保种', 'warning')
        } else if (r && r.paused === true) {
          // 2.1：seeding 为整型条目数，paused 为布尔；已有映射处于暂停时不能提示「开始保种」
          DriveCat.toast('已匹配 ' + matched + ' / ' + total + ' 个文件，但该资源的保种处于暂停状态，恢复保种后生效', 'warning')
        } else {
          DriveCat.toast('已认领 ' + matched + ' / ' + total + ' 个文件，开始保种（本机共保种 ' +
            count(r && r.seeding) + ' 个文件）', 'success')
        }
        return refreshAfter(t0)
      }).catch(fail)
  }

  function seedTitle(pid) {
    var p = S.posts.filter(function (x) { return x.post_id === pid })[0]
    return p ? '#' + p.seq + ' ' + ((p.card || {}).title || '（无标题）') : '资源 ' + String(pid).slice(0, 8)
  }

  function seedHtml(s) {
    return '<div class="card" data-seed="' + esc(s.post_id) + '"><div class="card-head"><span class="card-title">' +
      esc(seedTitle(s.post_id)) + '</span>' +
      (s.paused ? '<span class="badge warn">已暂停</span>' : '<span class="badge ok">保种中</span>') + '</div>' +
      '<div class="meta"><span>' + esc(count(s.files)) + ' / ' + esc(count(s.item_count)) + ' 个文件</span><span>' +
      esc(RU.fmtSize(count(s.size))) + '</span><span>r' + esc(s.revision) + '</span></div>' +
      '<div class="row end"><button class="btn small" data-s="' + (s.paused ? 'resume' : 'pause') + '">' +
      (s.paused ? '恢复' : '暂停') + '</button><button class="btn small danger" data-s="remove">停止保种</button></div></div>'
  }

  function loadSeeds() {
    var t = ticket()
    $('#g-body', root).innerHTML = '<p class="hint">本机为这个群保种的资源：群友秒存时 115 抽查的文件片段由这里在线应答。' +
      '暂停后本机不再为它应答校验。</p><div id="g-seeds"><div class="hint">加载中…</div></div>'
    return reloadSeeds(t)
  }

  function reloadSeeds(t) {
    return api('GET', '/group-seeds').then(function (res) {
      if (!live(t)) return
      var list = arr(res, 'seeds').filter(function (s) { return s && s.group_id === t.gid })
      $('#g-seeds', root).innerHTML = list.length ? list.map(seedHtml).join('')
        : '<div class="empty-state">本机还没有为这个群保种。在群设置里打开「秒存完自动保种」，或在资源卡片上「认领保种」。</div>'
      DriveCat.resize()
    }).catch(function (err) { if (live(t)) msg(err.message, 'err') })
  }

  function seedAction(act, pid, btn) {
    var t = ticket()
    var base = gp(pidPath(pid, '/seed'), t.gid)
    var job
    if (act === 'pause' || act === 'resume') job = api('PUT', base + '/paused?paused=' + (act === 'pause'))
    else if (act === 'remove') {
      if (!window.confirm('停止保种并删除本机的保种记录？网盘里的文件不受影响。')) return
      job = api('DELETE', base)
    } else return
    busy(btn, job).then(function () { if (live(t)) return reloadSeeds(t) }).catch(fail)
  }

  // M3 / 2.19：插件本地告警（连载、保种异常成员、摘要冲突、密钥不一致、Bot 播报失败、绑定被覆盖）
  var ALERT_TEXT = {
    series_sync: '连载同步', provider_misbehaving: '保种异常成员', digest_conflict: '资源内容冲突',
    key_mismatch: '群密钥不一致', bot_notify_failed: 'Bot 播报失败', binding_overwritten: '外部账号绑定被覆盖',
  }
  var ALERT_KIND = {
    provider_misbehaving: 'err', digest_conflict: 'err', key_mismatch: 'err',
    bot_notify_failed: 'warn', binding_overwritten: 'warn', series_sync: 'warn',
  }
  var ALERT_HINT = {
    provider_misbehaving: '该成员多次被举报保种应答异常，可在「成员与邀请」里核实后移出。',
    digest_conflict: '同一版本收到了内容不同的密文，已拒绝覆盖本地缓存，请留意 Relay 是否可信。',
    key_mismatch: '本机群密钥无法解密群资料，请核对邀请链接或重新导入备份。',
    bot_notify_failed: '请检查群设置里的 Bot 配置与网络。',
    binding_overwritten: '有外部账号的 /bind 绑定被新的绑定覆盖。',
  }

  function alertHtml(a) {
    var type = typeof a.type === 'string' ? a.type : ''
    var who = a.member_nickname || a.nickname || a.member_id
    return '<div class="hint" data-alert="' + esc(type) + '"><span class="badge ' + esc(ALERT_KIND[type] || 'warn') + '">' +
      esc(ALERT_TEXT[type] || type || '提醒') + '</span> ' + esc(RU.fmtTime(a.at)) +
      (a.post_id ? ' · ' + esc(seedTitle(a.post_id)) : '') +
      (who ? ' · 成员 ' + esc(who) : '') +
      (a.count != null ? ' · ' + esc(count(a.count)) + ' 次' : '') +
      '：' + esc(a.message || '') + (ALERT_HINT[type] ? ' <i>' + esc(ALERT_HINT[type]) + '</i>' : '') + '</div>'
  }

  function renderAlerts() {          // 资源列表加载后也会再调用一次：告警里的资源标题依赖 S.posts
    var box = $('#g-alerts', root)
    if (!box) return
    var list = S.alerts && S.alerts.gid === S.gid ? S.alerts.list : []
    box.classList.toggle('hidden', !list.length)
    box.innerHTML = list.length
      ? '<div class="card-head"><b style="flex:1">⚠️ ' + esc(list.length) + ' 条提醒</b>' +
        '<button class="btn small" data-g="clear-alerts">一键清空</button></div>' +
        list.slice(0, 8).map(alertHtml).join('') + (list.length > 8 ? '<div class="hint">…</div>' : '')
      : ''
    DriveCat.resize()
  }

  function loadAlerts() {
    var t = ticket()
    return api('GET', gp('/alerts', t.gid)).then(function (res) {
      if (!sameGroup(t)) return
      S.alerts = { gid: t.gid, list: arr(res, 'alerts').filter(function (a) { return a && typeof a === 'object' }) }
      renderAlerts()
    }).catch(function () {})
  }

  // ── 成员与邀请 ──

  function memberHtml(m, g, isOwner) {
    var st = STATUS[m.status] || [m.status, '']
    var me = m.member_id === g.member_id
    var acts = ''
    if (isOwner && !me) {
      if (m.status === 'pending') {
        acts = '<button class="btn small primary" data-m="approve">同意</button><button class="btn small" data-m="reject">拒绝</button>'
      } else if (m.status === 'active') {
        acts = '<button class="btn small danger" data-m="kick">踢出</button>' +
          (m.client_type === 'plugin' ? '<button class="btn small" data-m="transfer">转让群主</button>' : '')
      }
    }
    return '<div class="card" data-mid="' + esc(m.member_id) + '"><div class="card-head"><span class="card-title">' +
      esc(m.nickname || m.member_id) + (me ? '（我）' : '') + '</span>' +
      (m.role === 'owner' ? '<span class="badge info">群主</span>' : '') +
      '<span class="badge ' + esc(st[1]) + '">' + esc(st[0]) + '</span>' + (m.online === true ? '<span class="badge ok">在线</span>' : '') +
      '<span class="badge">' + (m.client_type === 'web' ? '网页端' : '插件') + '</span></div>' +
      (m.join_note ? '<div class="hint">申请备注：' + esc(m.join_note) + '</div>' : '') +
      '<div class="meta"><span class="mono">' + esc(m.member_id) + '</span>' +
      (m.created_at ? '<span>加入于 ' + esc(RU.fmtTime(m.created_at)) + '</span>' : '') + '</div>' +
      (acts ? '<div class="row end">' + acts + '</div>' : '') + '</div>'
  }

  function inviteHtml(i) {
    var max = count(i.max_uses)
    return '<div class="row" data-inv="' + esc(i.invite_id) + '"><span class="mono">' + esc(i.invite_id) + '</span>' +
      '<span class="hint">已用 ' + esc(count(i.used_count)) + ' / ' + esc(max ? max : '不限') + ' · ' +
      esc(i.expire_at ? RU.fmtExpire(i.expire_at) : '长期有效') + '</span>' +
      '<button class="btn small danger" data-g="revoke-invite">作废</button></div>'
  }

  // P2-09：ttl_seconds = 0（长期有效）或 3600..2592000
  var INVITE_TTL = [[3600, '1 小时'], [86400, '1 天'], [604800, '7 天'], [2592000, '30 天'], [0, '长期有效']]

  function loadMembers() {
    var t = ticket()
    var g = cur()
    var isOwner = owner()
    var body = $('#g-body', root)
    body.innerHTML = '<div class="hint">加载中…</div>'
    return Promise.all([api('GET', gp('/members', t.gid)), isOwner ? api('GET', gp('/invites', t.gid)) : Promise.resolve([])])
      .then(function (res) {
        if (!live(t)) return
        var members = arr(res[0], 'members').filter(function (m) { return m && typeof m === 'object' }).slice().sort(function (a, b) {
          return (a.status === 'pending' ? 0 : 1) - (b.status === 'pending' ? 0 : 1)
        })
        var invites = arr(res[1], 'invites').filter(function (i) { return i && typeof i === 'object' })
        body.innerHTML = card('邀请',
          '<p class="hint">邀请链接含群密钥，只发给信任的人。' + (isOwner ? '' : '群主关闭「允许成员邀请」时只有群主能生成。') + '</p>' +
          '<div class="row gi-form"><label class="row">次数（0 不限）<input type="number" id="gi-uses" min="0" value="1"></label>' +
          '<label class="row">有效期<select id="gi-ttl">' + INVITE_TTL.map(function (o) {
            return '<option value="' + o[0] + '"' + (o[0] === 604800 ? ' selected' : '') + '>' + o[1] + '</option>'
          }).join('') + '</select></label>' +
          '<button class="btn primary" data-g="invite">生成邀请链接</button></div>' +
          '<div class="hint" style="margin-top:8px">长期有效的邀请不会自动过期，泄露后请及时在下方作废。</div><div id="gi-result"></div>' +
          (invites.length ? '<h4 class="gi-sub">有效邀请</h4>' + invites.map(inviteHtml).join('') : '')) +
          '<h3>成员（' + esc(members.length) + '）</h3>' + members.map(function (m) { return memberHtml(m, g, isOwner) }).join('')
        DriveCat.resize()
      }).catch(function (err) { if (live(t)) { body.innerHTML = ''; msg(err.message, 'err') } })
  }

  function refreshMembers(t) { if (live(t)) return loadMembers() }

  // 2.19：踢人确认弹窗——「作废其邀请码」默认勾选可取消，「删除其资源」默认不勾选
  function openKick(mid) {
    var el = root.querySelector('[data-mid="' + (window.CSS && CSS.escape ? CSS.escape(mid) : mid) + '"] .card-title')
    var name = el ? el.textContent : mid
    dialog('移出成员：' + esc(name),
      '<p class="hint">移出后对方无法再访问群（依赖 Relay 正确鉴权；群密钥不会轮换）。</p>' +
      check('gk-revoke', '同时作废该成员使用的邀请码', true) +
      check('gk-del', '同时删除该成员发布的资源', false),
      '<button class="btn danger" data-g="kick-go">确认移出</button>')
    S.trees = { kind: 'kick', gid: S.gid, mid: mid, t: ticket() }
  }

  function doKick(btn) {
    var k = S.trees
    if (k.kind !== 'kick' || k.gid !== S.gid) return
    var body = { delete_posts: on('gk-del'), revoke_invite: on('gk-revoke') }
    var dt = dlgTicket()             // P2-06：旧弹窗晚到的回调不关闭 / 不污染新弹窗
    busy(btn, api('POST', gp('/members/' + encodeURIComponent(k.mid) + '/kick', k.gid), body)).then(function () {
      if (dlgLive(dt)) closeDialog()
      DriveCat.toast('已移出该成员', 'success')   // 已在 Relay 生效：提示照常
      return refreshMembers(k.t)
    }).catch(function (err) { if (dlgLive(dt)) dlgMsg(err.message, 'err') })
  }

  function memberAction(act, mid, btn) {
    var t = ticket()
    var base = gp('/members/' + encodeURIComponent(mid), t.gid)
    var job
    if (act === 'approve' || act === 'reject') job = api('POST', base + '/' + act)
    else if (act === 'kick') return openKick(mid)
    else if (act === 'transfer') {
      if (!window.confirm('把群主转让给这位成员？转让后你变成普通成员，本机的群 Bot 会立即停止。')) return
      return busy(btn, api('POST', base + '/transfer-owner')).then(loadGroups).catch(fail)
    } else return
    busy(btn, job).then(function () { return refreshMembers(t) }).catch(fail)
  }

  function createInvite(btn) {
    var t = ticket()
    var ttl = Number(raw('gi-ttl'))
    if (!(ttl === 0 || (ttl >= 3600 && ttl <= 2592000))) ttl = 604800
    busy(btn, api('POST', gp('/invites', t.gid), { max_uses: Math.max(0, Math.floor(Number(val('gi-uses')) || 0)), ttl_seconds: ttl }))
      .then(function (inv) {
        if (!live(t)) return
        var link = String((inv && inv.link) || '')
        $('#gi-result', root).innerHTML = '<div class="linkbox"><input type="text" readonly value="' + esc(link) + '">' +
          '<button class="btn small" data-copy="' + esc(link) + '">复制</button></div>' +
          '<div class="hint">这个链接只显示这一次，关掉后无法再看到。' + (ttl === 0 ? '该邀请长期有效。' : '') + '</div>'
        DriveCat.resize()
      }).catch(fail)
  }

  // ── 群设置 ──

  // P0-02：策略只认 GET /groups/{gid} 返回的 info；加载完成前整张表单（含保存按钮）禁用，绝不用默认 false 覆盖
  var POLICY_IDS = ['gp-name', 'gp-desc', 'gp-ann', 'gp-approval', 'gp-invite', 'gp-max']

  function policyCard() {
    var dis = ' disabled'
    return card('群资料与策略（群主）',
      '<div class="msg" id="gp-loading">正在加载群详情，加载完成前不能保存…</div>' +
      field('群名称（最多 ' + LIM.gname + ' 字）', input('gp-name', '', ' maxlength="' + LIM.gname + '"' + dis)) +
      field('简介（最多 ' + LIM.gdesc + ' 字）', '<textarea id="gp-desc" rows="2" maxlength="' + LIM.gdesc + '"' + dis + '></textarea>') +
      field('公告（显示在群顶部，网页端也能看到；最多 ' + LIM.ann + ' 字）',
        '<textarea id="gp-ann" rows="2" maxlength="' + LIM.ann + '"' + dis + '></textarea>') +
      check('gp-approval', '入群需要我审批', false, dis) +
      check('gp-invite', '允许成员生成邀请链接', false, dis) +
      field('本群最多保留的资源数（超出时最早的自动淘汰）', '<input type="number" id="gp-max" min="1"' + dis + '>') +
      '<div class="row end"><button class="btn primary" data-g="policy" disabled>保存</button></div>')
  }

  function loadInfo(t) {
    var box = function () { return $('#gp-loading', root) }
    return api('GET', gp('', t.gid)).then(function (d) {
      if (!live(t)) return
      var p = d && d.profile && typeof d.profile === 'object' ? d.profile : {}
      var info = d && d.info && typeof d.info === 'object' ? d.info : null
      if (!info || typeof info.require_approval !== 'boolean' || typeof info.allow_member_invite !== 'boolean') {
        RU.setMsg(box(), '群详情缺少策略字段，暂不能保存（避免误改入群审批），请稍后刷新重试', 'err')
        return
      }
      var base = {
        name: String(p.name || '').trim(), description: String(p.description || '').trim(),
        announcement: String(p.announcement || '').trim(), require_approval: info.require_approval,
        allow_member_invite: info.allow_member_invite, max_posts: count(info.max_posts) || null,
      }
      S.info = { gid: t.gid, base: base, limit: count(info.max_posts_limit) || null }
      $('#gp-name', root).value = base.name
      $('#gp-desc', root).value = base.description
      $('#gp-ann', root).value = base.announcement
      $('#gp-approval', root).checked = base.require_approval
      $('#gp-invite', root).checked = base.allow_member_invite
      var max = $('#gp-max', root)
      max.value = base.max_posts ? String(base.max_posts) : ''
      if (S.info.limit) max.max = String(S.info.limit)
      POLICY_IDS.forEach(function (id) { var el = $('#' + id, root); if (el) el.disabled = false })
      $('[data-g="policy"]', root).disabled = false
      RU.setMsg(box(), S.info.limit ? '本 Relay 允许每群最多保留 ' + S.info.limit + ' 个资源' : '')
    }).catch(function (err) { if (live(t)) RU.setMsg(box(), '加载群详情失败，暂不能保存：' + err.message, 'err') })
  }

  function renderDefaultDir() {
    var box = $('#gs-def-status', root)
    if (!box) return
    var g = cur()
    var has = hasDefaultTarget(g)
    var unavailable = has && g.default_drive_available === false
    var remoteEl = $('#gs-remote', root)
    var remoteOn = remoteEl ? remoteEl.checked : !!(g && g.remote_save_enabled)
    var rfEl = $('#gs-remote-follow', root)
    if (rfEl) rfEl.disabled = S.localBusy || !remoteOn
    var html = ''
    if (has) {
      html += (unavailable ? '<span class="badge warn">网盘不可用</span>' : '<span class="badge ok">已设置</span>') +
        '<span class="mono" id="gs-def-path" style="word-break:break-all">' + esc(defaultTargetText(g)) + '</span>' +
        (unavailable ? '<span class="hint">该网盘已停用或已删除，请重新选择</span>' : '')
      if (!S.defaultPickerOpen) {
        html += '<button class="btn small" data-g="def-pick">' + (unavailable ? '重新选择' : '修改目录') + '</button>'
      }
      html += '<button class="btn small danger" data-g="def-clear">清除</button>'
    } else {
      html += '<span class="badge' + (remoteOn ? ' warn' : '') + '">未设置</span>' +
        '<span class="hint">' + (remoteOn
          ? '已开启远程秒存，需设置默认目录后 Bot 的 /save 才能生效'
          : '用于「存到本群默认目录」及 Bot 远程 /save') + '</span>'
      if (!S.defaultPickerOpen) html += '<button class="btn small" data-g="def-pick">选择目录</button>'
    }
    box.innerHTML = html
    var localBtn = $('[data-g="local"]', root)
    if (localBtn) localBtn.textContent = S.defaultPickerOpen ? '保存本机设置及默认目录' : '保存本机设置'
  }

  function destroyDefaultPicker() {
    if (S.defaultPicker && typeof S.defaultPicker.destroy === 'function') S.defaultPicker.destroy()
    S.defaultPicker = null
  }

  function openDefaultPicker() {
    if (S.localBusy) return
    var wrap = $('#gs-picker-wrap', root)
    var pickEl = $('#gs-picker', root)
    if (!wrap || !pickEl) return
    var g = cur()
    var has = hasDefaultTarget(g)
    destroyDefaultPicker()
    S.defaultPickerOpen = true
    wrap.classList.remove('hidden')
    S.defaultPicker = RU.DirPicker(pickEl, {
      label: '选择默认保存目录（点击进入子目录，当前所在目录即为目标）',
      currentPrefix: '当前选中：',
      initialDriveId: has ? g.default_drive_id : 0,
      initialParentId: has ? g.default_parent_id : '0',
      initialLabel: has ? g.default_target_label : '',
      requireExplicitDrive: has,
    })
    RU.setMsg($('#gs-local-msg', root), '')
    renderDefaultDir()
    DriveCat.resize()
  }

  function closeDefaultPicker() {
    destroyDefaultPicker()
    S.defaultPickerOpen = false
    var wrap = $('#gs-picker-wrap', root)
    var pickEl = $('#gs-picker', root)
    if (wrap) wrap.classList.add('hidden')
    if (pickEl) pickEl.innerHTML = ''
    renderDefaultDir()
    DriveCat.resize()
  }

  function renderSettings() {
    var t = ticket()
    var g = cur()
    var isOwner = owner()
    destroyDefaultPicker()
    S.defaultPickerOpen = false
    S.localBusy = false
    S.localSeq++
    var html = card('我的设置',
      field('我在群里的昵称（最多 ' + LIM.nick + ' 字）', '<div class="inline">' + input('gs-nick', g.nickname, ' maxlength="' + LIM.nick + '"') +
        '<button class="btn" data-g="nick">保存</button></div>') +
      check('gs-remote', '允许远程秒存（群主 Bot 收到你的 /save 后，存到本群默认目录）', g.remote_save_enabled) +
      '<div style="margin-left:22px">' +
      check('gs-remote-follow', '远程 /save 连载资源时自动开启追更（仅连载生效）', g.remote_save_auto_follow,
        g.remote_save_enabled ? '' : ' disabled') +
      '</div>' +
      check('gs-seed', '秒存完自动保种（帮群友接力应答 115 校验）', g.auto_seed) +
      '<label class="field">本群默认秒存目录</label>' +
      '<div id="gs-def-status" class="row" style="margin-top:4px"></div>' +
      '<div id="gs-picker-wrap" class="subpanel hidden"><div id="gs-picker"></div>' +
      '<div class="row end"><button class="btn" data-g="def-cancel">取消</button>' +
      '<button class="btn primary" data-g="def-save">设为默认目录</button></div></div>' +
      '<div class="msg" id="gs-local-msg"></div>' +
      '<div class="row end"><button class="btn primary" data-g="local">保存本机设置</button></div>') +
      card('绑定 TG / QQ', '<p class="hint">生成 8 位绑定码（10 分钟有效），私聊群主的 Bot 发送 <span class="mono">/bind 绑定码</span>。' +
        '绑定后在群里发 <span class="mono">/save 序号</span> 就会存到你的 115（需打开上面的「允许远程秒存」并设好默认目录）。</p>' +
        '<div class="row"><button class="btn" data-g="bind">生成绑定码</button><b class="mono" id="gs-bind"></b><span class="hint" id="gs-bind-exp"></span></div>')
    if (isOwner) html += policyCard() + '<div id="gs-bot">' + card('Bot 播报与指令（群主）', '<div class="hint">加载中…</div>') + '</div>'
    html += card('信任边界与退出', TRUST + '<div class="row">' +
      (isOwner ? '<button class="btn danger" data-g="dissolve">解散群</button><span class="hint">群主要退群请先转让群主</span>'
        : '<button class="btn danger" data-g="leave">退出群</button>') + '</div>')
    $('#g-body', root).innerHTML = html
    renderDefaultDir()
    if (isOwner) { loadInfo(t); loadBot(t) }
    DriveCat.resize()
  }

  function loadBot(t, lastError) {
    t = t || ticket()
    return api('GET', gp('/bot', t.gid)).then(function (c) {
      if (!live(t)) return
      c = c && typeof c === 'object' ? c : {}
      var tg = c.telegram || {}
      var ob = c.onebot || {}
      var wh = c.webhook || {}
      var st = []
      if (tg.enabled) {
        st.push('<span class="badge ' + (tg.running ? 'ok' : 'warn') + '">TG ' + (tg.running ? '轮询中' +
          (tg.bot_username ? ' @' + esc(tg.bot_username) : '') : '未运行') + '</span>' + (tg.error ? '<span class="hint">' + esc(tg.error) + '</span>' : ''))
      }
      if (ob.enabled) {
        st.push('<span class="badge ' + (ob.online ? 'ok' : 'warn') + '">QQ ' + (ob.online ? '已连接' : '未连接') + '</span>' +
          (ob.error ? '<span class="hint">' + esc(ob.error) + '</span>' : ''))
      }
      $('#gs-bot', root).innerHTML = card('Bot 播报与指令（群主）',
        (c.alert ? '<div class="msg err" id="gs-bot-alert">⚠ ' + esc(c.alert) + '</div>' : '') +
        (lastError ? '<div class="msg err" id="gs-bot-err">保存失败：' + esc(lastError) + '</div>' : '') +
        '<p class="hint">新资源 / 更新会播报到 TG 群和 QQ 群（显示片名与标签，链接不含群密钥）；群友可以在群里用 /latest、/search、/info、/save。' +
        '已绑定 ' + esc(count(c.bindings)) + ' 个外部账号。一个 TG 群只能绑定一个 DriveCat 群，同一个 Token 只能配一个 API 反代。</p>' +
        '<p class="hint">地址里的参数值显示为 <span class="mono">***</span> 是脱敏，原样保存表示不修改；' +
        '修改 API 反代 / OneBot 地址到其他站点时，必须重新填写 Token / access_token（旧凭证不会发往新地址）。</p>' +
        (st.length ? '<div class="meta">' + st.join('') + '</div>' : '') +
        '<h4>Telegram</h4>' + check('bt-tg-en', '启用', tg.enabled) +
        field('Bot Token', input('bt-tg-token', '', ' autocomplete="off" placeholder="' + (tg.token_set ? '已设置，留空不修改' : '123456:ABC…') + '"')) +
        '<div class="grid2"><div>' + field('TG 群 chat_id', input('bt-tg-chat', tg.chat_id, ' placeholder="-100…"')) + '</div><div>' +
        field('API 反代（可选）', input('bt-tg-api', tg.api_base, ' placeholder="https://api.telegram.org"')) + '</div></div>' +
        '<h4>QQ（OneBot v11）</h4>' + check('bt-ob-en', '启用', ob.enabled) +
        '<div class="grid2"><div>' + field('正向 WebSocket', input('bt-ob-ws', ob.ws_url, ' placeholder="ws://127.0.0.1:3001"')) + '</div><div>' +
        field('HTTP 地址（可选，WS 断开时兜底）', input('bt-ob-http', ob.http_url, ' placeholder="http://127.0.0.1:3000"')) + '</div></div>' +
        '<div class="grid2"><div>' + field('QQ 群号', input('bt-ob-group', ob.group_id)) + '</div><div>' +
        field('access_token', input('bt-ob-token', '', ' autocomplete="off" placeholder="' + (ob.access_token_set ? '已设置，留空不修改' : '可选') + '"')) + '</div></div>' +
        '<h4>Webhook</h4>' + check('bt-wh-en', '启用', wh.enabled) + field('URL', input('bt-wh-url', wh.url, ' placeholder="https://…"')) +
        '<div class="row end"><button class="btn primary" data-g="bot">保存 Bot 设置</button></div>')
      DriveCat.resize()
    }).catch(function (err) { if (live(t)) $('#gs-bot', root).innerHTML = '<div class="msg err">' + esc(err.message) + '</div>' })
  }

  function saveBot(btn) {
    var t = ticket()
    var qq = Number(val('bt-ob-group'))
    var body = {
      telegram: { enabled: on('bt-tg-en'), token: val('bt-tg-token'), chat_id: val('bt-tg-chat'), api_base: val('bt-tg-api') },
      onebot: { enabled: on('bt-ob-en'), ws_url: val('bt-ob-ws'), http_url: val('bt-ob-http'),
        access_token: val('bt-ob-token'), group_id: qq > 0 ? qq : null },
      webhook: { enabled: on('bt-wh-en'), url: val('bt-wh-url') },
    }
    busy(btn, api('PUT', gp('/bot', t.gid), body)).then(function () {
      DriveCat.toast('Bot 设置已保存', 'success')
      if (live(t)) return loadBot(t)
    }).catch(function (err) {
      fail(err)
      // 409（同 Token 不同反代等）后重新拉配置：后端会在 bot_config.alert 里给出提示
      if (live(t)) return loadBot(t, err.message)
    })
  }

  var LOCAL_KEYS = ['remote_save_enabled', 'remote_save_auto_follow', 'auto_seed', 'default_drive_id', 'default_drive_name',
    'default_drive_available', 'default_parent_id', 'default_target_label']
  var DIR_KEYS = ['default_drive_id', 'default_drive_name', 'default_drive_available',
    'default_parent_id', 'default_target_label']

  function pickLocalPatch(base, updated, keys) {
    var out = Object.assign({}, base)
    if (updated && typeof updated === 'object') {
      keys.forEach(function (k) {
        if (Object.prototype.hasOwnProperty.call(updated, k)) out[k] = updated[k]
      })
    }
    return out
  }

  function nextLocalOp(gid) {
    var n = (S.localOpByGid[gid] || 0) + 1
    S.localOpByGid[gid] = n
    return n
  }

  function mergeGroupView(gid, patch) {
    S.groups = S.groups.map(function (x) { return x.group_id === gid ? Object.assign({}, x, patch) : x })
  }

  function setLocalDisabled(flag) {
    S.localBusy = !!flag
    RU.$all('#gs-remote, #gs-remote-follow, #gs-seed, [data-g="local"], [data-g="def-pick"], [data-g="def-save"], [data-g="def-cancel"], [data-g="def-clear"]', root)
      .forEach(function (el) { el.disabled = S.localBusy })
    if (!S.localBusy) {
      var rf = $('#gs-remote-follow', root)
      if (rf) rf.disabled = !on('gs-remote')
    }
    if (S.defaultPicker && typeof S.defaultPicker.setDisabled === 'function') S.defaultPicker.setDisabled(S.localBusy)
  }

  function saveLocal(includeDir) {
    if (S.localBusy) return
    var t = ticket()
    var g = cur()
    if (!g) return
    var wantDir = !!(includeDir || S.defaultPickerOpen)
    var body = {
      remote_save_enabled: on('gs-remote'),
      remote_save_auto_follow: on('gs-remote-follow'),
      auto_seed: on('gs-seed'),
    }
    var picked = null
    if (wantDir) {
      picked = S.defaultPicker && S.defaultPicker.get()
      if (!picked || !picked.drive_id) {
        RU.setMsg($('#gs-local-msg', root), '请先选择可用的 115 网盘和目录', 'err')
        return
      }
      if (picked.state === 'loading') {
        RU.setMsg($('#gs-local-msg', root), '目录正在加载中，请稍候再保存', 'warn')
        return
      }
      if (!picked.ready) {
        RU.setMsg($('#gs-local-msg', root), '当前目录无法访问（可能已被删除），请重新选择目录', 'err')
        return
      }
      body.default_drive_id = picked.drive_id
      body.default_parent_id = picked.parent_id
      body.default_target_label = picked.label || ''
    }
    var seq = ++S.localSeq
    var opSeq = nextLocalOp(t.gid)
    RU.setMsg($('#gs-local-msg', root), '')
    setLocalDisabled(true)
    api('PUT', gp('/local-settings', t.gid), body).then(function (updated) {
      if (opSeq !== S.localOpByGid[t.gid]) return
      var base = Object.assign({}, body)
      if (picked && picked.drive_name) base.default_drive_name = picked.drive_name
      if (wantDir) base.default_drive_available = true
      var validUpd = updated && typeof updated === 'object' && (!updated.group_id || updated.group_id === t.gid) ? updated : null
      mergeGroupView(t.gid, pickLocalPatch(base, validUpd, LOCAL_KEYS))
      if (!live(t) || seq !== S.localSeq) return
      setLocalDisabled(false)
      if (wantDir) closeDefaultPicker()
      else renderDefaultDir()
      var dirText = wantDir ? defaultTargetText(cur()) : ''
      var okText = dirText ? '本机设置已保存，当前默认目录：' + dirText : '本机设置已保存'
      RU.setMsg($('#gs-local-msg', root), okText, 'ok')
      DriveCat.toast(dirText ? '默认目录已保存：' + dirText : '本机设置已保存', 'success')
      DriveCat.resize()
    }).catch(function (err) {
      if (!live(t) || seq !== S.localSeq) return
      setLocalDisabled(false)
      RU.setMsg($('#gs-local-msg', root), err.message, 'err')
      fail(err)
    })
  }

  function clearDefaultDir() {
    if (S.localBusy) return
    var t = ticket()
    var seq = ++S.localSeq
    var opSeq = nextLocalOp(t.gid)
    var body = { default_drive_id: null, default_parent_id: '0', default_target_label: '' }
    RU.setMsg($('#gs-local-msg', root), '')
    setLocalDisabled(true)
    api('PUT', gp('/local-settings', t.gid), body).then(function (updated) {
      if (opSeq !== S.localOpByGid[t.gid]) return
      var base = { default_drive_id: null, default_drive_name: '', default_drive_available: false,
        default_parent_id: '0', default_target_label: '' }
      var validUpd = updated && typeof updated === 'object' && (!updated.group_id || updated.group_id === t.gid) ? updated : null
      mergeGroupView(t.gid, pickLocalPatch(base, validUpd, DIR_KEYS))
      if (!live(t) || seq !== S.localSeq) return
      setLocalDisabled(false)
      if (S.defaultPickerOpen) closeDefaultPicker()
      else renderDefaultDir()
      RU.setMsg($('#gs-local-msg', root), '已清除本群默认秒存目录', 'ok')
      DriveCat.toast('已清除本群默认秒存目录', 'success')
      DriveCat.resize()
    }).catch(function (err) {
      if (!live(t) || seq !== S.localSeq) return
      setLocalDisabled(false)
      RU.setMsg($('#gs-local-msg', root), err.message, 'err')
      fail(err)
    })
  }

  // P0-02：只提交与 GET /groups/{gid} 加载基线相比真正改动的字段；基线未就绪绝不提交
  function savePolicy(btn) {
    var t = ticket()
    var info = S.info
    if (!info || info.gid !== t.gid || !info.base) {
      msg('群详情尚未加载完成，暂不能保存（避免误改入群审批等策略）', 'err')
      return
    }
    var b = info.base
    var body = {}
    var name = val('gp-name')
    if (!name) { msg('群名称不能为空', 'err'); return }
    if (name !== b.name) body.name = name
    var desc = val('gp-desc')
    if (desc !== b.description) body.description = desc
    var ann = val('gp-ann')
    if (ann !== b.announcement) body.announcement = ann
    var appr = on('gp-approval')
    if (appr !== b.require_approval) body.require_approval = appr
    var inv = on('gp-invite')
    if (inv !== b.allow_member_invite) body.allow_member_invite = inv
    var maxRaw = val('gp-max')
    if (maxRaw) {
      var max = Math.floor(Number(maxRaw))
      if (!(max > 0)) { msg('资源数必须是正整数', 'err'); return }
      if (info.limit && max > info.limit) { msg('本 Relay 每群最多保留 ' + info.limit + ' 个资源', 'err'); return }
      if (max !== b.max_posts) body.max_posts = max
    }
    if (!Object.keys(body).length) { DriveCat.toast('没有任何修改', 'warning'); return }
    busy(btn, api('PATCH', gp('', t.gid), body)).then(function () {
      // 保存成功即把已提交字段并入基线：避免重新加载完成前再次点击保存时重复提交同样的改动
      if (S.info === info && info.base) Object.keys(body).forEach(function (k) { info.base[k] = body[k] })
      DriveCat.toast('群资料已保存', 'success')
      return loadGroups()
    }).catch(fail)
  }

  // ── 建群 / 加群 / 其他 ──

  // 2.19：建群后强制引导备份（消费 backup_required）
  function openBackupGuide() {
    dialog('⚠ 请立即备份群主凭证',
      '<div class="msg warn">群密钥与群主凭证只保存在本机。卸载插件、换机或数据损坏后无法恢复群主身份，也没有人能帮你找回。</div>' +
      field('备份口令（至少 8 个字符，请牢记）', '<input type="password" id="gbg-pass" autocomplete="off">') +
      field('加密备份内容（导出后请复制保存到安全的地方）', '<textarea id="gbg-text" rows="3" class="mono" readonly></textarea>'),
      '<button class="btn primary" data-g="guide-export">立即导出加密备份</button>' +
      '<button class="btn" data-g="guide-copy">复制备份</button>')
    S.trees = { kind: 'backup' }
  }

  function guideExport(btn) {
    var pass = raw('gbg-pass')
    if (pass.length < 8) { dlgMsg('备份口令至少 8 个字符', 'err'); return }
    // P2-06：备份引导不属于某个群，只校验弹窗代次——旧弹窗晚到的回调不把备份 / 错误写进新弹窗
    var seq = S.dlgSeq
    function alive() { return !!root && seq === S.dlgSeq && S.trees.kind === 'backup' }
    busy(btn, api('POST', '/groups/backup/export', { passphrase: pass })).then(function (res) {
      if (!alive()) return
      $('#gbg-text', root).value = JSON.stringify(res)
      dlgMsg('已导出 ' + count(res && res.count) + ' 个群的加密备份，请复制保存文本并牢记口令', 'ok')
    }).catch(function (err) { if (alive()) dlgMsg(err.message, 'err') })
  }

  // P0-05：建群口令只属于填写时的默认 Relay。表单记录加载时的默认 Relay origin（S.formRelay）；
  // 设置页改了默认 Relay（relayChanged）或提交时发现 origin 已变 → 清空口令、要求为新 Relay 重填，绝不跨源发送
  function relayOrigin(url) {
    try { var u = new URL(String(url || '')); return u.protocol + '//' + u.host.toLowerCase() } catch (e) { return '' }
  }
  function clearCreateToken() { var el = $('#gc-token', root); if (el) el.value = '' }
  function loadFormRelay() {
    return api('GET', '/settings').then(function (res) {
      var url = (res && res.settings && res.settings.relay_url) || ''
      S.formRelay = relayOrigin(url)
      S.formRelayUrl = String(url)                      // P0-05：保留原始地址（可能带路径前缀），提交时固定发往它
      return S.formRelay
    })
  }
  function relayChanged(url) {
    var o = relayOrigin(url)
    if (S.formRelay != null && o === S.formRelay) return
    var had = !!raw('gc-token')
    clearCreateToken()
    S.formRelay = o
    if (had) RU.setMsg($('#gc-msg', root), '默认 Relay 已变更，建群口令已清空，请为新 Relay 重新填写', 'warn')
  }

  function createGroup(btn) {
    var box = $('#gc-msg', root)
    var body = { name: val('gc-name'), nickname: val('gc-nick'), description: val('gc-desc') }
    if (!body.name || !body.nickname) { RU.setMsg(box, '请填写群名称和昵称', 'err'); return }
    var token = val('gc-token')
    clearCreateToken()                                  // P0-05：读取后立即清空，口令不在表单里残留
    var formRelay = S.formRelay
    // P0-05 ⑥：无论是否带口令都重新核验默认 Relay，并把核验过的地址绑定进请求体（body.relay），
    // 后端固定只向该 origin 发送；期间别的页面把默认 Relay 改成 B，也绝不会把 A 的口令发给 B
    busy(btn, loadFormRelay().then(function (now) {
      var url = S.formRelayUrl || ''
      // 表单记录的 origin 未知（fail closed）、与当前默认 Relay 不一致，或锁定地址与核验 origin 不符：不发送旧口令
      if (token && (formRelay == null || now !== formRelay || !url || relayOrigin(url) !== now)) {
        var e = new Error('默认 Relay 已变更，为防止把旧 Relay 的建群口令发给新 Relay，口令已清空，请为新 Relay 重新填写')
        e.relayChanged = true
        throw e
      }
      if (url && relayOrigin(url) === now) body.relay = url
      if (token) body.create_token = token
      return api('POST', '/groups', body)
    })).then(function (g) {
      S.gid = g.group_id
      S.view = 'members'
      S.openPanel = null
      $('#gc-name', root).value = ''
      RU.setMsg(box, '建群成功。群密钥与群主凭证只保存在本机，丢失后无法恢复群主身份，请尽快做好备份。', 'warn')
      return loadGroups().then(function () { if (g && g.backup_required !== false) openBackupGuide() })
    }).catch(function (err) { RU.setMsg(box, err.message, err.relayChanged ? 'warn' : 'err') })
  }

  function warnText(w) {
    if (!w) return ''
    if (typeof w === 'string') return w
    return String((w && (w.message || w.code)) || '群密钥与群资料不匹配')
  }

  function joinGroup(btn) {
    var box = $('#gj-msg', root)
    var body = { text: val('gj-text'), nickname: val('gj-nick'), join_note: val('gj-note') }
    if (!body.text || !body.nickname) { RU.setMsg(box, '请粘贴邀请链接并填写昵称', 'err'); return }
    busy(btn, api('POST', '/groups/join', body)).then(function (g) {
      S.gid = g.group_id
      S.view = 'posts'
      $('#gj-text', root).value = ''
      var kw = warnText(g && g.key_warning)
      if (kw) {
        // 2.1：群密钥校验异常不能当普通成功提示
        RU.setMsg(box, '⚠ 已提交加入，但群密钥校验异常：' + kw + '。可能是邀请链接不完整或被篡改：请向群友核对完整链接后重新加入，' +
          '或导入正确的加密备份修复凭证。在修复前群资料与资源可能无法解密。', 'err')
        DriveCat.toast('入群群密钥校验异常，请核对邀请链接', 'error')
      } else {
        S.openPanel = null
        var okText = g.status === 'pending' ? '已提交入群申请，等待群主审批' : '已加入群'
        RU.setMsg(box, okText, g.status === 'pending' ? 'warn' : 'ok')
        DriveCat.toast(okText, 'success')
      }
      return loadGroups()
    }).catch(function (err) { RU.setMsg(box, err.message, 'err') })
  }

  function importDone(res) {
    res = res && typeof res === 'object' ? res : {}
    var results = Array.isArray(res.results) ? res.results : []
    var warns = results.filter(function (r) { return r && r.key_warning })
    var text = '导入完成：新增/恢复 ' + count(res.imported) + ' 个群' + (res.skipped ? '，跳过已存在 ' + count(res.skipped) + ' 个' : '') +
      (res.identity_reset ? '；' + count(res.identity_reset === true ? 1 : res.identity_reset) + ' 个群的成员身份已重置（旧缓存与保种已隔离）' : '')
    if (warns.length) {
      text += '。⚠ ' + warns.length + ' 个群密钥校验异常：' + warns.slice(0, 3).map(function (r) {
        return String(r.name || r.group_id || '') + '（' + warnText(r.key_warning) + '）'
      }).join('；') + '。请确认备份来源正确，或重新加入 / 导入正确的备份修复凭证。'
      DriveCat.toast('部分群密钥校验异常，请查看导入结果', 'error')
    }
    RU.setMsg($('#gb-msg', root), text, warns.length ? 'err' : 'ok')
    return loadGroups()
  }

  function groupAction(act, btn) {
    var t = ticket()
    var job
    if (act === 'reload') return loadGroups()
    if (act === 'panel') {
      var p = btn && btn.getAttribute('data-panel')
      S.openPanel = S.openPanel === p ? null : p
      syncPanels()
      return
    }
    if (act === 'panel-close') { S.openPanel = null; syncPanels(); return }
    if (act === 'create') return createGroup(btn)
    if (act === 'join') return joinGroup(btn)
    if (act === 'sync') return fetchPosts(true)
    if (act === 'invite') return createInvite(btn)
    if (act === 'local') return saveLocal(false)
    if (act === 'def-pick') return openDefaultPicker()
    if (act === 'def-cancel') { if (!S.localBusy) closeDefaultPicker(); return }
    if (act === 'def-save') return saveLocal(true)
    if (act === 'def-clear') return clearDefaultDir()
    if (act === 'policy') return savePolicy(btn)
    if (act === 'bot') return saveBot(btn)
    if (act === 'dlg-close') return closeDialog()
    if (act === 'detail-save' || act === 'detail-save-default') return detailSave(act === 'detail-save-default', btn)
    if (act === 'edit-save') return saveEdit(btn)
    if (act === 'files-save' || act === 'files-rescan') return saveFiles(act === 'files-rescan', btn)
    if (act === 'publish') return openPublish()
    if (act === 'publish-go') return doPublish(btn)
    if (act === 'sync-cfg-save') return saveSyncConfig(btn)
    if (act === 'publish-share') return openFromShare()
    if (act === 'from-share-go') return doFromShare(btn)
    if (act === 'kick-go') return doKick(btn)
    if (act === 'guide-export') return guideExport(btn)
    if (act === 'guide-copy') {
      var gtxt = raw('gbg-text').trim()
      if (!gtxt) { dlgMsg('请先导出备份', 'err'); return }
      RU.copyText(gtxt)
      return
    }
    if (act === 'refresh') {
      // 2.1：审批通过转 active 时 /refresh 可能带回 key_warning / verify_error：先醒目告警，再刷新群列表
      job = api('POST', gp('/refresh', t.gid)).then(function (r) {
        var kw = warnText(r && r.key_warning)
        var ve = r && r.verify_error ? warnText(r.verify_error) : ''
        var warn = kw ? '群密钥校验异常：' + kw : (ve ? '群身份核验失败：' + ve : '')
        if (warn) DriveCat.toast(warn, 'error')
        return loadGroups().then(function () {
          if (warn && sameGroup(t)) {
            msg('⚠ ' + warn + '。在修复前群资料与资源可能无法解密：请向群友核对完整邀请链接后重新加入，或导入正确的加密备份。', 'err')
          }
        })
      })
    }
    else if (act === 'clear-alerts') {
      job = api('DELETE', gp('/alerts', t.gid)).then(function () { if (sameGroup(t)) return loadAlerts() })
    } else if (act === 'nick') {
      job = api('PUT', gp('/me', t.gid), { nickname: val('gs-nick') }).then(function () { DriveCat.toast('昵称已更新', 'success') })
    } else if (act === 'revoke-invite') {
      var id = btn.closest('[data-inv]').getAttribute('data-inv')
      job = api('DELETE', gp('/invites/' + encodeURIComponent(id), t.gid)).then(function () { return refreshMembers(t) })
    } else if (act === 'bind') {
      job = api('POST', gp('/bind-code', t.gid)).then(function (r) {
        if (!live(t)) return                     // P2-06：换了群 / 子页就不再写入绑定码
        var code = String((r && r.code) || '')
        $('#gs-bind', root).textContent = code
        $('#gs-bind-exp', root).textContent = '有效至 ' + RU.fmtTime(r && r.expire_at) + '，私聊群主的 Bot：/bind ' + code
      })
    } else if (act === 'leave') {
      if (!window.confirm('退出这个群？')) return
      job = api('POST', gp('/leave', t.gid), { delete_posts: window.confirm('同时删除你发布的资源？（取消 = 保留）') }).then(loadGroups)
    } else if (act === 'dissolve') {
      if (!window.confirm('解散后所有成员都无法再访问这个群，不能恢复。确定解散？')) return
      job = api('DELETE', gp('', t.gid)).then(loadGroups)
    } else if (act === 'forget') {
      if (!window.confirm('清除本机关于这个群的全部记录（凭证、缓存、已存标记）？')) return
      job = api('DELETE', gp('/local', t.gid)).then(function () { if (S.gid === t.gid) S.gid = null; return loadGroups() })
    } else if (act === 'backup-export') {
      var pass = ($('#gb-pass', root) && $('#gb-pass', root).value) || ''
      if (pass.length < 8) { RU.setMsg($('#gb-msg', root), '请先输入备份口令（至少 8 个字符）', 'err'); return }
      job = api('POST', '/groups/backup/export', { passphrase: pass }).then(function (res) {
        $('#gb-text', root).value = JSON.stringify(res)
        RU.setMsg($('#gb-msg', root), '已导出 ' + count(res && res.count) + ' 个群的加密备份，请妥善保存文本和口令', 'ok')
      })
    } else if (act === 'backup-import') {
      var ipass = ($('#gb-pass', root) && $('#gb-pass', root).value) || ''
      var text = ($('#gb-text', root) && $('#gb-text', root).value || '').trim()
      if (!ipass || !text) { RU.setMsg($('#gb-msg', root), '请填写口令并粘贴备份内容', 'err'); return }
      job = api('POST', '/groups/backup/import', { backup: text, passphrase: ipass, overwrite: on('gb-over') }).then(importDone)
    } else if (act === 'backup-copy') {
      var txt = ($('#gb-text', root) && $('#gb-text', root).value || '').trim()
      if (!txt) { RU.setMsg($('#gb-msg', root), '没有可复制的备份内容', 'err'); return }
      RU.copyText(txt)
      return
    } else return
    busy(btn, job).catch(fail)
  }

  function onClick(e) {
    var t = e.target
    if (!t || !t.closest) return
    var copy = t.getAttribute('data-copy')
    if (copy != null) { RU.copyText(copy); return }
    var el
    if ((el = t.closest('[data-gid]'))) {
      closeDialog()
      S.gid = el.getAttribute('data-gid')
      S.view = 'posts'
      S.openPanel = null
      renderList()
      renderDetail()
    } else if ((el = t.closest('[data-view]'))) {
      closeDialog()
      S.view = el.getAttribute('data-view')
      renderDetail()
    } else if ((el = t.closest('[data-p]'))) {
      var c = el.closest('[data-post]')
      if (c) postAction(el.getAttribute('data-p'), c.getAttribute('data-post'), el, c)
    } else if ((el = t.closest('[data-s]'))) {
      seedAction(el.getAttribute('data-s'), el.closest('[data-seed]').getAttribute('data-seed'), el)
    } else if ((el = t.closest('[data-m]'))) {
      memberAction(el.getAttribute('data-m'), el.closest('[data-mid]').getAttribute('data-mid'), el)
    } else if ((el = t.closest('[data-g]'))) {
      groupAction(el.getAttribute('data-g'), el)
    }
  }

  // 搜索框：防抖后交给后端 q（标题 / 简介 / 标签 / 已缓存清单文件名）
  function onInput(e) {
    if (e.target.id !== 'gp-q') return
    var v = e.target.value.trim().slice(0, LIM.q)
    clearTimeout(searchTimer)
    searchTimer = setTimeout(function () {
      if (v === S.keyword) return
      S.keyword = v
      fetchPosts(false)
    }, 300)
  }

  function onChange(e) {
    var id = e.target.id
    if (id === 'gp-hide') { S.hideSaved = e.target.checked; renderPosts() }
    else if (id === 'gp-sort') { S.sort = e.target.value || 'default'; renderPosts() }
    else if (id === 'gp-author') { S.author = e.target.value; fetchPosts(false) }
    else if (id === 'gp-online') { S.onlineOnly = e.target.checked; fetchPosts(false) }
    else if (id === 'gs-remote') renderDefaultDir()
    else if (id === 'gd-all' && S.trees.kind === 'detail' && S.trees.tree) S.trees.tree.setAll(e.target.checked)
    else if (id === 'gpub-series') {
      var box = $('#gpub-series-opts', root)
      if (box) box.classList.toggle('hidden', !e.target.checked)
      DriveCat.resize()
    } else if (id === 'gpub-poll') {
      var sel = $('#gpub-poll-int', root)
      if (sel) sel.disabled = !S.pollSupported || !e.target.checked
    } else if (id === 'gsync-poll') {
      var s2 = $('#gsync-poll-int', root)
      if (s2) s2.disabled = !(S.trees.kind === 'sync-cfg' && S.trees.okPoll && S.trees.hasSel && e.target.checked)
    }
  }

  // P0-05：切回群组页时重新核对默认 Relay，变了就清空建群口令（读取失败保持 fail closed，不更新记录）
  function syncFormRelay() {
    return api('GET', '/settings').then(function (res) {
      relayChanged(res && res.settings && res.settings.relay_url)
    }).catch(function () {})
  }

  window.RUGroups = {
    init: function (container, o) {
      root = container
      opts = o || {}
      skeleton()
      root.addEventListener('click', onClick)
      root.addEventListener('input', onInput)
      root.addEventListener('change', onChange)
      loadFormRelay().catch(function () { S.formRelay = null })   // P0-05：记录建群表单加载时的默认 Relay origin
    },
    show: function () { if (root) { loadGroups(); syncFormRelay() } },
    // P0-05：设置页保存默认 relay_url 后调用：origin 变化即清空建群口令并刷新表单记录
    relayChanged: function (url) { if (root) relayChanged(url) },
  }
})()
