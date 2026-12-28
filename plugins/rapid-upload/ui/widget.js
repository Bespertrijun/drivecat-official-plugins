/**
 * 仪表盘卡片（dashboard.widget）：115 秒传快速接收。
 * 由 ui/index.html 在 ctx.position === 'dashboard.widget' 时挂载，紧凑布局：
 * 粘贴分享链接/分享码 → 一键秒存到默认目录 + 展示最近 3 条接收任务进度。
 */
;(function () {
  'use strict'

  var esc = RU.esc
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
      '<span class="w-target hint">加载默认目录…</span>' +
      '<select class="w-drive hidden" aria-label="选择 115 网盘"></select>' +
      '<button class="btn primary small w-submit" type="button">一键秒存</button>' +
      '</div>' +
      '<div class="msg w-msg"></div>' +
      '</div>' +
      '<div class="w-tasks"></div>'

    var $ = function (sel) { return container.querySelector(sel) }
    var textEl = $('.w-text')
    var pwdRow = $('.w-pwd-row')
    var pwdEl = $('.w-pwd')
    var targetEl = $('.w-target')
    var driveSel = $('.w-drive')
    var submitBtn = $('.w-submit')
    var msgEl = $('.w-msg')
    var tasksEl = $('.w-tasks')

    var timer = null
    var state = { driveId: 0, parentId: '0', label: '', drives: [] }

    function renderTarget() {
      if (state.driveId > 0) {
        var drv = state.drives.find(function (d) { return d.id === state.driveId })
        if (drv) {
          driveSel.classList.add('hidden')
          targetEl.textContent = '默认目录：' + drv.name + ' ' + (state.label || '/')
          targetEl.classList.remove('warn')
          return
        }
      }
      if (state.drives.length) {
        driveSel.innerHTML = state.drives.map(function (d) {
          return '<option value="' + d.id + '">' + esc(d.name) + ' /</option>'
        }).join('')
        driveSel.classList.remove('hidden')
        targetEl.textContent = '保存到：'
        targetEl.classList.remove('warn')
      } else {
        driveSel.classList.add('hidden')
        targetEl.textContent = '没有可用的 115 网盘'
        targetEl.classList.add('warn')
      }
    }

    function loadConfig() {
      return Promise.all([
        RU.api('GET', '/settings'),
        RU.api('GET', '/drives'),
      ]).then(function (res) {
        var s = (res[0] && res[0].settings) || {}
        state.driveId = Number(s.default_receive_drive_id) || 0
        state.parentId = String(s.default_receive_parent_id || '0')
        state.label = String(s.default_receive_target_label || '')
        state.drives = ((res[1] && res[1].drives) || []).filter(function (d) { return d.is_active })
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

    function submit() {
      var text = textEl.value.trim()
      if (!text) {
        RU.setMsg(msgEl, '请先粘贴分享链接或 115:// 分享码', 'err')
        return
      }
      var body = { text: text, password: pwdEl.value }
      if (state.driveId > 0 && state.drives.some(function (d) { return d.id === state.driveId })) {
        body.drive_id = state.driveId
        body.parent_id = state.parentId
        body.target_label = state.label || '/'
      } else {
        var chosen = Number(driveSel.value) || 0
        if (!chosen) {
          RU.setMsg(msgEl, '没有可用的 115 网盘，请先在 DriveCat 添加 115', 'err')
          return
        }
        body.drive_id = chosen
        body.parent_id = '0'
        body.target_label = '/'
      }

      submitBtn.disabled = true
      RU.setMsg(msgEl, '正在解析并加入队列…')
      RU.api('POST', '/receive/quick', body)
        .then(function (task) {
          textEl.value = ''
          pwdEl.value = ''
          pwdRow.classList.add('hidden')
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
