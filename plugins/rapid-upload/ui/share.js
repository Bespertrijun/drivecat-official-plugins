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
      return { id: String(f.id), name: f.name || '', is_dir: !!f.is_dir, parent_id: f.parent_id ? String(f.parent_id) : null }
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
      $('#res-meta').innerHTML = '<span>' + share.file_count + ' 个文件 · ' + RU.fmtSize(share.total_size) + '</span>' +
        '<span>' + RU.fmtExpire(share.expire_at) + '</span><span>Relay：' + RU.esc(share.relay_url) + '</span>'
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
        $('#codes-info').textContent = res.count + ' 条 · ' + RU.fmtSize(res.total_size) +
          (res.skipped.length ? ' · ' + res.skipped.length + ' 个没有 SHA1 已跳过' : '')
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
      return
    }
    if (!state.items.length) busy(true)
    checkRelay()
    DriveCat.resize()
  })
})()
