/**
 * 右键「创建 115 秒传分享」：选中项（可多选）→ 加密清单上传 Relay → 展示链接。
 */
;(function () {
  'use strict'

  var $ = RU.$
  var state = { driveId: 0, parentId: '0', items: [], started: false }

  function selection(ctx) {
    var files = Array.isArray(ctx.selected_files) && ctx.selected_files.length
      ? ctx.selected_files
      : (ctx.selected_file ? [ctx.selected_file] : [])
    return files.map(function (f) {
      return {
        id: String(f.id),
        name: f.name || '',
        is_dir: !!f.is_dir,
        parent_id: f.parent_id != null && f.parent_id !== '' ? String(f.parent_id) : null,
      }
    })
  }

  function renderSelection() {
    var names = state.items.map(function (i) { return (i.is_dir ? '📁 ' : '📄 ') + i.name })
    var shown = names.slice(0, 8).join('、')
    $('#sel-list').textContent = state.items.length
      ? '已选 ' + state.items.length + ' 项：' + shown + (names.length > 8 ? ' 等' : '')
      : '没有选中任何文件'
  }

  function busy(on) {
    $('#create').disabled = on
    $('#export-codes').disabled = on
  }

  function checkRelay() {
    return RU.api('GET', '/settings').then(function (res) {
      $('#relay-setup').classList.toggle('hidden', !!res.settings.relay_url)
    }).catch(function (err) { RU.setMsg($('#msg'), err.message, 'err') })
  }

  $('#relay-save').addEventListener('click', function () {
    var url = $('#relay-input').value.trim()
    if (!url) return
    RU.api('PUT', '/settings', { relay_url: url })
      .then(function () { RU.setMsg($('#msg'), 'Relay 地址已保存', 'ok'); return checkRelay() })
      .catch(function (err) { RU.setMsg($('#msg'), err.message, 'err') })
  })

  $('#pwd-random').addEventListener('click', function () { $('#password').value = RU.randomPassword() })

  $('#create').addEventListener('click', function () {
    if (!state.items.length) return
    busy(true)
    RU.setMsg($('#msg'), '正在扫描目录并创建分享，文件多时需要一会儿…')
    RU.api('POST', '/shares', {
      drive_id: state.driveId,
      parent_id: state.parentId,
      items: state.items,
      title: $('#title').value.trim(),
      // 不在前端 trim：JS trim() 会去掉全角空格等 Unicode 空白；提取码只去首尾 ASCII 空白，由后端处理（PROTOCOL §2）
      password: $('#password').value,
      ttl_seconds: Number($('#ttl').value),
      max_challenges: Math.max(0, Number($('#max-challenges').value) || 0),
    }).then(function (share) {
      RU.setMsg($('#msg'), '')
      $('#form').classList.add('hidden')
      $('#result').classList.remove('hidden')
      $('#res-title').textContent = share.title
      $('#res-meta').innerHTML = '<span>' + RU.esc(share.file_count) + ' 个文件 · ' + RU.esc(RU.fmtSize(share.total_size)) + '</span>' +
        '<span>' + RU.esc(RU.fmtExpire(share.expire_at)) + '</span><span>Relay：' + RU.esc(share.relay_url) + '</span>'
      $('#res-link').value = share.link
      $('#res-code').value = share.compact_code
      $('#res-pwd').innerHTML = share.password ? '<span>提取码：<b class="mono">' + RU.esc(share.password) + '</b></span>' : ''
      state.share = share
      var skipped = share.skipped || []
      if (skipped.length) {
        var box = $('#res-skipped')
        box.classList.remove('hidden')
        box.textContent = '有 ' + skipped.length + ' 项没有加入分享：' + skipped.slice(0, 6).map(function (s) {
          return s.path + '（' + s.reason + '）'
        }).join('；') + (skipped.length > 6 ? '…' : '')
      }
      DriveCat.toast('分享已创建', 'success')
      DriveCat.resize()
    }).catch(function (err) {
      var skipped = (err.data && err.data.skipped) || []
      RU.setMsg($('#msg'), err.message + (skipped.length ? '（跳过 ' + skipped.length + ' 项：' +
        skipped.slice(0, 3).map(function (s) { return s.path + ' ' + s.reason }).join('；') + '）' : ''), 'err')
    }).then(function () { busy(false) })
  })

  $('#export-codes').addEventListener('click', function () {
    if (!state.items.length) return
    busy(true)
    RU.setMsg($('#msg'), '正在读取目录…')
    RU.api('POST', '/codes/export', { drive_id: state.driveId, parent_id: state.parentId, items: state.items })
      .then(function (res) {
        RU.setMsg($('#msg'), '')
        $('#codes').classList.remove('hidden')
        $('#codes-text').value = res.text
        var skipped = Array.isArray(res.skipped) ? res.skipped : []
        var skipInfo = skipped.length
          ? ' · 已跳过 ' + skipped.length + ' 项（' + skipped.slice(0, 3).map(function (s) {
            return s.path + '：' + s.reason
          }).join('；') + (skipped.length > 3 ? '…' : '') + '）'
          : ''
        $('#codes-info').textContent = res.count + ' 条 · ' + RU.fmtSize(res.total_size) + skipInfo
        DriveCat.resize()
      })
      .catch(function (err) { RU.setMsg($('#msg'), err.message, 'err') })
      .then(function () { busy(false) })
  })

  $('#copy-link').addEventListener('click', function () {
    var s = state.share
    RU.copyText(s.link + (s.password ? '\n提取码：' + s.password : ''))
  })
  $('#copy-code').addEventListener('click', function () { RU.copyText($('#res-code').value) })
  $('#codes-copy').addEventListener('click', function () { RU.copyText($('#codes-text').value) })
  $('#done').addEventListener('click', function () { DriveCat.close() })

  // ── 发布到群组（可多选，逐个群顺序发布） ──

  var ROLE_TEXT = { owner: '群主', admin: '管理员', member: '成员' }
  var gstate = {
    loaded: false, groups: [], seriesSupported: false, pollSupported: false, blocked: false, publishing: false,
    body: null, order: [], results: {},
  }

  function groupName(g) {
    return (g && g.profile && g.profile.name) || ('群 ' + String((g && g.group_id) || '').slice(0, 8))
  }

  function groupById(gid) {
    for (var i = 0; i < gstate.groups.length; i++) if (gstate.groups[i].group_id === gid) return gstate.groups[i]
    return { group_id: gid }
  }

  function setMode(mode) {
    var group = mode === 'group'
    $('#link-mode').classList.toggle('hidden', group)
    $('#group-mode').classList.toggle('hidden', !group)
    $('#mode-link').classList.toggle('primary', !group)
    $('#mode-group').classList.toggle('primary', group)
    $('#page-title').textContent = group ? '发布到 115 秒传群组' : '创建 115 秒传分享'
    RU.setMsg($('#msg'), '')
    if (group && !gstate.loaded) loadGroups()
    DriveCat.resize()
  }

  function picked() {
    return Array.prototype.map.call(document.querySelectorAll('input[name="g-pick"]:checked'),
      function (el) { return el.value })
  }

  function updatePublishBtn() {
    $('#g-publish').disabled = gstate.blocked || gstate.publishing || !state.items.length || !picked().length
  }

  function renderGroups() {
    var list = $('#group-list')
    var usable = gstate.groups.filter(function (g) { return g.status === 'active' })
    $('#group-empty').classList.toggle('hidden', gstate.groups.length > 0)
    list.classList.toggle('hidden', !gstate.groups.length)
    list.innerHTML = gstate.groups.map(function (g) {
      var ok = g.status === 'active'
      var meta = [ROLE_TEXT[g.role] || '成员', (g.post_count || 0) + ' 个资源']
      if (!ok) meta.push(g.status_text || '当前不可发布')
      else if (!g.online) meta.push('未连上 Relay')
      return '<label class="' + (ok ? '' : 'disabled') + '">' +
        '<input type="checkbox" name="g-pick" value="' + RU.esc(g.group_id) + '"' +
        (ok ? (usable.length === 1 ? ' checked' : '') : ' disabled') + '>' +
        '<span class="g-name">' + RU.esc(groupName(g)) + '</span>' +
        '<span class="g-meta">' + RU.esc(meta.join(' · ')) + '</span></label>'
    }).join('')
    updatePublishBtn()
  }

  var POLL_LABELS = { 3600: '每 1 小时', 21600: '每 6 小时', 43200: '每 12 小时', 86400: '每 24 小时' }

  function updateSeriesOpts() {
    var onSeries = !!$('#g-series').checked
    var anyCap = gstate.seriesSupported || gstate.pollSupported
    $('#g-series-opts').classList.toggle('hidden', !onSeries || !anyCap)
    $('#g-poll-interval').disabled = !gstate.pollSupported || !$('#g-poll').checked
    DriveCat.resize()
  }

  function renderSeries() {
    var okHook = gstate.seriesSupported
    var okPoll = gstate.pollSupported
    var anyCap = okHook || okPoll
    $('#g-series-hint').classList.toggle('hidden', anyCap)
    $('#g-series-wrap').classList.toggle('disabled', !anyCap)
    // 旧宿主没有事件与平铺同步能力：仍可标记为连载，只是要在群组 Tab 里手动「同步更新」
    $('#g-series-wrap span').textContent = anyCap
      ? '连载：源目录有新文件时自动同步更新到群'
      : '连载（当前版本只能手动同步更新）'
    $('#g-auto').disabled = !okHook
    $('#g-auto').checked = okHook
    $('#g-auto-wrap').classList.toggle('disabled', !okHook)
    $('#g-auto-wrap span').textContent = okHook
      ? '事件实时同步（通过 DriveCat 上传/转存时即时同步）'
      : '事件实时同步（当前版本不支持文件事件）'
    $('#g-poll').disabled = !okPoll
    $('#g-poll').checked = okPoll
    $('#g-poll-wrap').classList.toggle('disabled', !okPoll)
    $('#g-poll-wrap span').textContent = okPoll
      ? '定时同步（检查 115 外部变动）'
      : '定时同步（当前版本不支持，请升级 DriveCat）'
    if (okPoll) $('#g-poll-interval').value = '21600'
    updateSeriesOpts()
  }

  function loadGroups() {
    gstate.loaded = true
    RU.api('GET', '/groups').then(function (res) {
      gstate.groups = Array.isArray(res.groups) ? res.groups : []
      gstate.seriesSupported = !!res.series_sync_supported
      gstate.pollSupported = !!res.series_poll_supported
      renderGroups()
      renderSeries()
    }).catch(function (err) {
      gstate.loaded = false                      // 允许切回来时重新拉取
      $('#group-list').innerHTML = '<span class="hint">群列表读取失败</span>'
      RU.setMsg($('#msg'), err.message, 'err')
    }).then(function () { DriveCat.resize() })
  }

  // P2-05：按 Unicode 码点截断（Array.from），与 Python / GROUPS_PROTOCOL.md 一致，绝不劈开代理对；截断后再去重
  function parseTags(text) {
    var seen = Object.create(null), out = []
    String(text || '').split(/[,，、;；\s]+/).forEach(function (t) {
      t = Array.from(t.trim()).slice(0, 32).join('')
      if (!t || seen[t]) return
      seen[t] = true
      out.push(t)
    })
    return out.slice(0, 16)
  }

  function publishTo(gids) {
    if (!gids.length || !gstate.body) return Promise.resolve()
    gstate.publishing = true
    updatePublishBtn()
    $('#g-retry').disabled = true
    var chain = Promise.resolve()
    gids.forEach(function (gid, i) {
      if (gstate.order.indexOf(gid) < 0) gstate.order.push(gid)
      chain = chain.then(function () {
        RU.setMsg($('#msg'), '正在发布到「' + groupName(groupById(gid)) + '」（' + (i + 1) + '/' + gids.length +
          '），文件多时扫描目录需要一会儿…')
        return RU.api('POST', '/groups/' + encodeURIComponent(gid) + '/posts', gstate.body).then(function (post) {
          gstate.results[gid] = { ok: true, post: post || {} }
        }, function (err) {
          gstate.results[gid] = { ok: false, error: err.message, skipped: (err.data && err.data.skipped) || [] }
        })
      })
    })
    return chain.then(function () {
      gstate.publishing = false
      RU.setMsg($('#msg'), '')
      showGroupResults()
    })
  }

  function showGroupResults() {
    var all = gstate.order.map(function (gid) { return { gid: gid, r: gstate.results[gid] } })
    var okList = all.filter(function (x) { return x.r && x.r.ok })
    var first = okList.length ? okList[0].r.post : null

    $('#mode-switch').classList.add('hidden')
    $('#group-form').classList.add('hidden')
    $('#group-result').classList.remove('hidden')

    // 后端发布响应把卡片放在 card 里（rapid_group_posts.publish → {post_id, seq, card: {...}, ...}）；兼容旧的顶层字段
    var fc = first ? (first.card && typeof first.card === 'object' ? first.card : first) : null
    $('#g-res-title').textContent = (fc && fc.title) || gstate.body.title || '发布结果'
    var badge = $('#g-res-badge')
    var allOk = okList.length === all.length
    badge.className = 'badge ' + (allOk ? 'ok' : okList.length ? 'warn' : 'err')
    badge.textContent = allOk ? '已发布' : okList.length ? '部分成功' : '发布失败'

    var meta = []
    if (fc && fc.file_count != null) meta.push(fc.file_count + ' 个文件')
    if (fc && fc.total_size != null) meta.push(RU.fmtSize(fc.total_size))
    if (gstate.body.is_series) {
      var parts = []
      if (gstate.body.auto_sync) parts.push('实时同步')
      if (gstate.body.poll_interval > 0) parts.push((POLL_LABELS[gstate.body.poll_interval] || '定时') + '同步')
      meta.push('连载 · ' + (parts.length ? parts.join(' + ') : '手动同步'))
    }
    $('#g-res-meta').innerHTML = meta.map(function (m) { return '<span>' + RU.esc(m) + '</span>' }).join('')

    $('#g-res-list').innerHTML = all.map(function (x) {
      var r = x.r || { ok: false, error: '未发布' }
      var detail = r.ok
        ? ((r.post.seq != null ? '#' + r.post.seq + ' · ' : '') + '已发布' +
           ((r.post.evicted_post_ids || []).length ? '（群资源已满，自动移除了 ' + r.post.evicted_post_ids.length + ' 个最旧资源）' : ''))
        : r.error
      return '<div class="res-row"><span>' + (r.ok ? '✅' : '❌') + '</span>' +
        '<span class="g-name">' + RU.esc(groupName(groupById(x.gid))) + '</span>' +
        '<span class="hint">' + RU.esc(detail || '') + '</span></div>'
    }).join('')

    var skipped = (first && first.skipped) || []
    if (!skipped.length) {
      for (var i = 0; i < all.length; i++) {
        if (all[i].r && !all[i].r.ok && all[i].r.skipped.length) { skipped = all[i].r.skipped; break }
      }
    }
    var box = $('#g-res-skipped')
    box.classList.toggle('hidden', !skipped.length)
    box.textContent = skipped.length
      ? '有 ' + skipped.length + ' 项没有加入资源：' + skipped.slice(0, 6).map(function (s) {
        return s.path + '（' + s.reason + '）'
      }).join('；') + (skipped.length > 6 ? '…' : '')
      : ''

    var retry = $('#g-retry')
    retry.classList.toggle('hidden', allOk)
    retry.disabled = false
    if (okList.length) DriveCat.toast('已发布到 ' + okList.length + ' 个群', allOk ? 'success' : 'warning')
    DriveCat.resize()
  }

  $('#mode-link').addEventListener('click', function () { setMode('link') })
  $('#mode-group').addEventListener('click', function () { setMode('group') })
  $('#group-list').addEventListener('change', updatePublishBtn)
  $('#g-series').addEventListener('change', updateSeriesOpts)
  $('#g-poll').addEventListener('change', updateSeriesOpts)

  $('#g-publish').addEventListener('click', function () {
    var gids = picked()
    if (!gids.length || !state.items.length) return
    var isSeries = !!$('#g-series').checked
    gstate.body = {
      drive_id: state.driveId,
      parent_id: state.parentId,
      items: state.items,
      title: $('#g-title').value.trim(),
      description: $('#g-desc').value,
      tags: parseTags($('#g-tags').value),
      is_series: isSeries,
    }
    if (isSeries) {
      gstate.body.auto_sync = !!(gstate.seriesSupported && $('#g-auto').checked)
      gstate.body.poll_interval = (gstate.pollSupported && $('#g-poll').checked)
        ? Number($('#g-poll-interval').value || 21600) : 0
    }
    gstate.order = []
    gstate.results = {}
    publishTo(gids)
  })

  $('#g-retry').addEventListener('click', function () {
    var failed = gstate.order.filter(function (gid) { return !(gstate.results[gid] && gstate.results[gid].ok) })
    publishTo(failed)
  })

  $('#g-done').addEventListener('click', function () { DriveCat.close() })

  DriveCat.onInit(function (ctx) {
    if (state.started) return
    state.started = true
    state.driveId = Number(ctx.drive_id) || 0
    state.parentId = ctx.parent_id != null ? String(ctx.parent_id) : '0'
    state.items = selection(ctx)
    renderSelection()
    if (ctx.drive_type && ctx.drive_type !== '115') {
      RU.setMsg($('#msg'), '只支持 115 网盘', 'err')
      busy(true)
      gstate.blocked = true
      $('#mode-group').disabled = true
      updatePublishBtn()
      return
    }
    if (!state.items.length) busy(true)
    updatePublishBtn()
    checkRelay()
    DriveCat.resize()
  })
})()
