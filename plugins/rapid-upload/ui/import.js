/**
 * 右键「115 秒传导入到此目录」：链接 / 旧分享码 → 预览勾选 → 后台秒存到右键的目录，弹窗内显示进度。
 */
;(function () {
  'use strict'

  var $ = RU.$
  var started = false

  $('#close').addEventListener('click', function () { DriveCat.close() })

  DriveCat.onInit(function (ctx) {
    if (started) return
    started = true
    var dir = ctx.selected_file
    if (!dir || !dir.is_dir) {
      $('#target').textContent = '请在 115 网盘里右键一个目录再使用'
      return
    }
    if (ctx.drive_type && ctx.drive_type !== '115') {
      $('#target').textContent = '只支持 115 网盘'
      return
    }
    var target = { drive_id: Number(ctx.drive_id) || 0, parent_id: String(dir.id), label: dir.name }
    $('#target').textContent = '保存到：📁 ' + dir.name
    RU.ReceiveForm($('#form'), {
      fixedTarget: target,
      onTask: function (task) {
        $('#form').classList.add('hidden')
        $('#progress').classList.remove('hidden')
        RU.TaskList($('#task'), {
          only: task.id,
          onUpdate: function (tasks) {
            var t = tasks[0]
            if (t && t.status === 'done') $('#close').textContent = '完成'
            DriveCat.resize()
          },
        })
      },
    })
    DriveCat.resize()
  })
})()
