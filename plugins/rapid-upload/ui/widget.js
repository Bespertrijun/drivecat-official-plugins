/**
 * 仪表盘卡片（dashboard.widget）：115 秒传快速接收。
 * 由 ui/index.html 在 ctx.position === 'dashboard.widget' 时挂载，视觉对齐 DriveCat 主仓风格：
 * - 粘贴分享链接 / 分享码 → 一键秒存；
 * - 内嵌自绘目录选择面板（支持选网盘与任意子目录、仅本次使用或一键设为默认目录），不使用原生 select 弹窗；
 * - 紧凑展示最近 3 条接收任务进度与取消 / 重试操作。
 */
;(function () {
  'use strict'

  var esc = RU.esc
  var FOLDER_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>'
  var CHEVRON_SVG = '<svg class="w-chevron" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"/></svg>'

  var TASK_TEXT = {
    queued: ['排队中', 'info'], running: ['进行中', 'info'], done: ['已完成', 'ok'],
    cancelled: ['已取消', ''], interrupted: ['已中断', 'warn'],
    auth_expired: ['登录失效', 'err'], failed: ['失败', 'err'],
  }

  function isActive(t) { return t.status === 'queued' || t.status === 'running' }

  function mount(container) {
    container.innerHTML =
      '<div class="w-form">' +
      '<textarea class="w-text" rows="2" placeholder="粘贴 115 秒传链接（可含提取码）或 115:// 分享码"></textarea>' +
      '<div class="inline w-pwd-row hidden"><input type="text" class="w-pwd" autocomplete="off" placeholder="此分享需要提取码"></div>' +
      '<div class="w-bar">' +
      '<button type="button" class="w-dir-btn" title="点击选择保存目录">' +
      '<span class="w-dir-ico">' + FOLDER_SVG + '</span>' +
      '<span class="w-dir-text">加载保存目录…</span>' +
      CHEVRON_SVG +
      '</button>' +
      '<button class="btn primary w-submit" type="button">一键秒存</button>' +
      '</div>' +
      '<div class="w-picker-panel hidden">' +
      '<div class="w-picker-head"><span class="w-picker-title">选择保存目录</span><button type="button" class="w-picker-close" aria-label="关闭">✕</button></div>' +
      '<div class="w-picker-body"></div>' +
      '<div class="w-picker-foot">' +
      '<button type="button" class="btn small w-pick-cancel">取消</button>' +
      '<button type="button" class="btn small w-pick-once">仅本次</button>' +
      '<button type="button" class="btn small primary w-pick-default">设为默认</button>' +
      '</div>' +
      '</div>' +
      '<div class="msg w-msg"></div>' +
      '</div>' +
      '<div class="w-tasks"></div>'

    var $ = function (sel) { return container.querySelector(sel) }
    var textEl = $('.w-text')
    var pwdRow = $('.w-pwd-row')
    var pwdEl = $('.w-pwd')
    var dirBtn = $('.w-dir-btn')
    var dirText = $('.w-dir-text')
    var submitBtn = $('.w-submit')
    var pickerPanel = $('.w-picker-panel')
    var pickerBody = $('.w-picker-body')
    var msgEl = $('.w-msg')
    var tasksEl = $('.w-tasks')

    var timer = null
    var picker = null
    var state = { driveId: 0, driveName: '', parentId: '0', label: '/', isDefault: false, drives: [] }

    function findDrive(id) {
      return state.drives.find(function (d) { return d.id === Number(id) }) || null
    }

    function renderTarget() {
      var drv = findDrive(state.driveId)
      if (drv) {
        state.driveName = drv.name
        dirBtn.classList.remove('warn')
        dirText.textContent = drv.name + ' ' + (state.label || '/')
      } else if (state.drives.length) {
        var first = state.drives[0]
        state.driveId = first.id
        state.driveName = first.name
        state.parentId = '0'
        state.label = '/'
        dirBtn.classList.remove('warn')
        dirText.textContent = first.name + ' /'
      } else {
        state.driveId = 0
        state.driveName = ''
        dirBtn.classList.add('warn')
        dirText.textContent = '没有可用的 115 网盘'
      }
    }

    function openPicker(open) {
      pickerPanel.classList.toggle('hidden', !open)
      dirBtn.classList.toggle('open', open)
      if (open) {
        if (!picker) {
          picker = RU.DirPicker(pickerBody, state.driveId ? {
            initial: { drive_id: state.driveId, parent_id: state.parentId, label: state.label },
          } : {})
        } else if (state.driveId) {
          picker.setTarget(state.driveId, state.parentId, state.label)
        }
      }
      DriveCat.resize()
    }

    function loadConfig() {
      return Promise.all([
        RU.api('GET', '/settings'),
        RU.api('GET', '/drives'),
      ]).then(function (res) {
        var s = (res[0] && res[0].settings) || {}
        state.drives = ((res[1] && res[1].drives) || []).filter(function (d) { return d.is_active })
        var savedId = Number(s.default_receive_drive_id) || 0
        if (savedId > 0 && findDrive(savedId)) {
          state.driveId = savedId
          state.parentId = String(s.default_receive_parent_id || '0')
          state.label = String(s.default_receive_target_label || '/')
          state.isDefault = true
        } else {
          state.driveId = state.drives.length ? state.drives[0].id : 0
          state.parentId = '0'
          state.label = '/'
          state.isDefault = false
        }
        renderTarget()
      }).catch(function (err) {
        RU.setMsg(msgEl, err.message, 'err')
      })
    }

    function renderTasks(tasks) {
      var shown = (tasks || []).slice(0, 3)
      if (!shown.length) {
        tasksEl.innerHTML = ''
        DriveCat.resize()
        return
      }
      tasksEl.innerHTML = shown.map(function (t) {
        var c = t.counts || {}
        var total = t.total || 0
        var done = total - (c.pending || 0)
        var pct = total ? Math.round(done * 100 / total) : 100
        var st = TASK_TEXT[t.status] || [esc(t.status), '']
        var retryable = (c.failed || 0) + (c.share_offline || 0) + (c.auth_expired || 0) + (c.pending || 0)
        var summary = []
        if (c.success) summary.push('成功 ' + c.success)
        if (c.skipped) summary.push('跳过 ' + c.skipped)
        if (c.share_offline) summary.push('离线 ' + c.share_offline)
        if (c.failed) summary.push('失败 ' + c.failed)
        if (c.unavailable) summary.push('无文件 ' + c.unavailable)
        return '<div class="w-task" data-task="' + esc(t.id) + '">' +
          '<div class="w-task-head">' +
          '<span class="w-task-title" title="' + esc(t.title || '') + '">' + esc(t.title || '秒传任务') + '</span>' +
          '<span class="badge ' + st[1] + '">' + st[0] + '</span>' +
          (isActive(t) ? '<button class="btn small danger" data-act="cancel">取消</button>' : '') +
          (!isActive(t) && retryable ? '<button class="btn small" data-act="retry">重试</button>' : '') +
          '</div>' +
          '<div class="w-task-meta"><span>' + esc(summary.join(' · ') || (total + ' 个文件 · ' + RU.fmtSize(t.total_size))) + '</span></div>' +
          (isActive(t) ? '<div class="bar"><div style="width:' + pct + '%"></div></div>' : '') +
          '</div>'
      }).join('')
      DriveCat.resize()
    }

    function refreshTasks() {
      clearTimeout(timer)
      return RU.api('GET', '/receive/tasks')
        .then(function (res) {
          var list = (res && res.tasks) || []
          renderTasks(list)
          timer = setTimeout(refreshTasks, list.some(isActive) ? 2000 : 12000)
        })
        .catch(function () {
          timer = setTimeout(refreshTasks, 10000)
        })
    }

    function applyPicked(saveDefault) {
      if (!picker) return
      var picked = picker.get()
      if (!picked.drive_id) {
        RU.setMsg(msgEl, '请先选择可用的 115 网盘', 'err')
        return
      }
      state.driveId = picked.drive_id
      state.parentId = picked.parent_id || '0'
      state.label = picked.label || '/'
      renderTarget()
      if (!saveDefault) {
        openPicker(false)
        RU.setMsg(msgEl, '')
        return
      }
      var btn = $('.w-pick-default')
      btn.disabled = true
      RU.api('PUT', '/settings', {
        default_receive_drive_id: state.driveId,
        default_receive_parent_id: state.parentId,
        default_receive_target_label: state.label,
      }).then(function () {
        state.isDefault = true
        openPicker(false)
        RU.setMsg(msgEl, '已设为默认目录：' + state.driveName + ' ' + state.label, 'ok')
        DriveCat.toast('已设为默认接收目录', 'success')
      }).catch(function (err) {
        RU.setMsg(msgEl, err.message, 'err')
      }).then(function () {
        btn.disabled = false
        DriveCat.resize()
      })
    }

    function submit() {
      var text = textEl.value.trim()
      if (!text) {
        RU.setMsg(msgEl, '请先粘贴分享链接或 115:// 分享码', 'err')
        return
      }
      if (!state.driveId) {
        RU.setMsg(msgEl, '没有可用的 115 网盘，请先在 DriveCat 添加 115', 'err')
        return
      }
      var body = {
        text: text,
        password: pwdEl.value,
        drive_id: state.driveId,
        parent_id: state.parentId,
        target_label: state.label || '/',
      }
      submitBtn.disabled = true
      RU.setMsg(msgEl, '正在解析并加入队列…')
      RU.api('POST', '/receive/quick', body)
        .then(function (task) {
          textEl.value = ''
          pwdEl.value = ''
          pwdRow.classList.add('hidden')
          openPicker(false)
          RU.setMsg(msgEl, '已开始秒存：' + (task.title || '未命名分享'), 'ok')
          refreshTasks()
        })
        .catch(function (err) {
          if (err.data && err.data.need_password) {
            pwdRow.classList.remove('hidden')
            pwdEl.focus()
          }
          RU.setMsg(msgEl, err.message, 'err')
        })
        .then(function () {
          submitBtn.disabled = false
          DriveCat.resize()
        })
    }

    dirBtn.addEventListener('click', function () {
      if (!state.drives.length) return
      openPicker(pickerPanel.classList.contains('hidden'))
    })
    $('.w-picker-close').addEventListener('click', function () { openPicker(false) })
    $('.w-pick-cancel').addEventListener('click', function () { openPicker(false) })
    $('.w-pick-once').addEventListener('click', function () { applyPicked(false) })
    $('.w-pick-default').addEventListener('click', function () { applyPicked(true) })

    submitBtn.addEventListener('click', submit)
    pwdEl.addEventListener('keydown', function (e) { if (e.key === 'Enter') submit() })
    textEl.addEventListener('keydown', function (e) {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') submit()
    })

    tasksEl.addEventListener('click', function (e) {
      var btn = e.target.closest && e.target.closest('[data-act]')
      if (!btn) return
      var id = btn.closest('[data-task]').getAttribute('data-task')
      var act = btn.getAttribute('data-act')
      btn.disabled = true
      RU.api('POST', '/receive/tasks/' + id + '/' + act)
        .then(refreshTasks)
        .catch(function (err) { DriveCat.toast(err.message, 'error'); btn.disabled = false })
    })

    loadConfig().then(function () { DriveCat.resize() })
    refreshTasks()
  }

  window.RUWidget = { mount: mount }
})()
