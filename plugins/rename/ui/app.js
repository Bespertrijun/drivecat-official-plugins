/**
 * 批量重命名插件 — 前端逻辑
 *
 * 入口模式：
 *   1. 独立入口 → 显示 Step 1（选网盘 + 选文件）
 *   2. 右键入口 → 跳过 Step 1，直接进 Step 2
 */
;(function () {
  'use strict'

  var API_BASE = window.location.origin
  var _token = ''

  // 捕获宿主注入的鉴权 token
  window.addEventListener('message', function (e) {
    if (e.data && e.data.protocol === 'drivecat.plugin.v1' && e.data.type === 'host.init') {
      _token = e.data.payload.token || ''
    }
  })

  // ── State ──
  var state = {
    // 模式: 'standalone' | 'contextmenu'
    mode: 'standalone',
    currentStep: 1,
    // Step 1
    driveId: 0,
    parentId: '0',
    selectedFileIds: [],  // 选中的文件 ID
    scopeMode: 'dir',     // 'dir' | 'files'
    breadcrumb: [{ id: '0', name: '根目录' }],
    files: [],
    // Step 2
    rules: [],
    templates: [],
    currentTemplate: null,  // 最后加载/另存的模板名，「更新模板」覆盖的就是它
    // Step 3
    concurrency: 10,
    pauseMs: 1000,
    executing: false,
    retryFileIds: null,  // 上一轮失败的文件 ID（重试模式只跑这些）
  }

  // ── SDK Init ──
  DriveCat.onInit(function (ctx) {
    state.driveId = ctx.drive_id || 0
    state.parentId = ctx.parent_id || '0'

    var selected = ctx.selected_file
    if (selected) {
      // 右键入口
      state.mode = 'contextmenu'
      if (selected.is_dir) {
        state.parentId = selected.id
        state.scopeMode = 'dir'
      } else {
        state.scopeMode = 'files'
        state.selectedFileIds = [selected.id]
      }
      // 跳过 Step 1
      goStep(2)
    } else if (state.driveId) {
      // 有 driveId 但没有 selected_file（可能从插件页面进入但已有上下文）
      state.mode = 'standalone'
      loadDrives()
    } else {
      state.mode = 'standalone'
      loadDrives()
    }

    loadTemplates()
    resizePanel()
  })

  // ══════════════════════════════════
  //  Step Navigation
  // ══════════════════════════════════

  function goStep(n) {
    // 从 Step 1 → 2 时需要校验
    if (n === 2 && state.currentStep === 1) {
      if (!state.driveId) {
        DriveCat.toast('请先选择网盘', 'warning')
        return
      }
      // 右键目录已通过 parentId 指定目标，无需再勾选目录内的文件。
      var hasContextDirectory = state.mode === 'contextmenu' && state.scopeMode === 'dir'
      if (state.selectedFileIds.length === 0 && !hasContextDirectory) {
        DriveCat.toast('请至少选择一个文件或目录', 'warning')
        return
      }
    }

    state.currentStep = n

    // 切面板
    document.querySelectorAll('.step-panel').forEach(function (el) {
      el.classList.toggle('active', el.id === 'step-' + n)
    })

    // 切导航高亮
    document.querySelectorAll('.steps-bar .step').forEach(function (el) {
      var s = parseInt(el.getAttribute('data-step'))
      el.classList.remove('active', 'done')
      if (s === n) el.classList.add('active')
      else if (s < n) el.classList.add('done')
    })

    // 进入 Step 2 时更新 scope 提示 + 触发预览
    if (n === 2) {
      updateScopeHint('step2-scope')
      if (state.rules.length === 0) {
        state.rules.push({ type: 'replace', params: {} })
      }
      renderRules()
      triggerPreview()
    }

    // 进入 Step 3 时更新提示、重置执行区并拉取最终预览
    if (n === 3) {
      updateScopeHint('step3-scope')
      resetRunUI()
      doExecutionPreview()
    }

    resizePanel()
  }

  function updateScopeHint(elementId) {
    var el = document.getElementById(elementId)
    if (!el) return
    if (state.scopeMode === 'files') {
      el.textContent = '目标：' + state.selectedFileIds.length + ' 个选中文件'
    } else {
      el.textContent = '目标：目录内所有文件'
    }
  }

  // ══════════════════════════════════
  //  Step 1: Drive & File Selection
  // ══════════════════════════════════

  function loadDrives() {
    DriveCat.api('GET', '/rename/drives').then(function (res) {
      var drives = res.drives || []
      var sel = document.getElementById('drive-select')
      sel.innerHTML = '<option value="">— 请选择网盘 —</option>'
      drives.forEach(function (d) {
        var opt = document.createElement('option')
        opt.value = d.id
        opt.textContent = d.name + ' (' + d.drive_type + ')'
        if (d.id === state.driveId) opt.selected = true
        sel.appendChild(opt)
      })
      sel.onchange = function () {
        state.driveId = parseInt(this.value) || 0
        state.parentId = '0'
        state.breadcrumb = [{ id: '0', name: '根目录' }]
        state.selectedFileIds = []
        state.scopeMode = 'dir'
        if (state.driveId) browseFiles()
        else renderFileList([])
        updateSelectionInfo()
      }
      if (state.driveId) browseFiles()
    }).catch(function () {
      document.getElementById('drive-select').innerHTML =
        '<option value="">— 网盘列表加载失败 —</option>'
      DriveCat.toast('网盘列表加载失败', 'error')
    })
  }

  function browseFiles() {
    if (!state.driveId) return
    DriveCat.api('GET', '/rename/files?drive_config_id=' + state.driveId +
      '&parent_id=' + encodeURIComponent(state.parentId))
      .then(function (data) {
        state.files = data.files || []
        renderFileList(state.files)
        renderBreadcrumb()
        resizePanel()
      }).catch(function () {
        renderFileList([])
        DriveCat.toast('文件列表加载失败', 'error')
      })
  }

  function renderFileList(files) {
    var container = document.getElementById('file-list')
    if (!files || files.length === 0) {
      container.innerHTML = '<div class="status-msg">空目录</div>'
      return
    }

    // 文件夹排前面
    var sorted = files.slice().sort(function (a, b) {
      if (a.is_dir && !b.is_dir) return -1
      if (!a.is_dir && b.is_dir) return 1
      return a.name.localeCompare(b.name)
    })

    var html = ''
    sorted.forEach(function (f) {
      var icon = f.is_dir ? '📁' : '📄'
      var size = f.is_dir ? '' : formatSize(f.size)
      var checked = state.selectedFileIds.indexOf(f.id) >= 0
      html += '<div class="file-item' + (checked ? ' selected' : '') + '" data-id="' + f.id + '" data-dir="' + f.is_dir + '">'
      html += '<input type="checkbox" class="file-check"' + (checked ? ' checked' : '') + '>'
      html += '<span class="file-icon">' + icon + '</span>'
      html += '<span class="file-name">' + esc(f.name) + '</span>'
      html += '<span class="file-size">' + size + '</span>'
      html += '</div>'
    })
    container.innerHTML = html

    // 绑定事件
    container.querySelectorAll('.file-item').forEach(function (el) {
      el.addEventListener('click', function (e) {
        var id = el.getAttribute('data-id')
        var isDir = el.getAttribute('data-dir') === 'true'

        var clickedCheckbox = (e.target.tagName === 'INPUT' && e.target.type === 'checkbox')

        if (isDir && !clickedCheckbox) {
          // 点击文件夹非选框区域 → 进入目录
          var file = sorted.find(function (f) { return f.id === id })
          state.parentId = id
          state.breadcrumb.push({ id: id, name: file ? file.name : id })
          browseFiles()
        } else {
          // 点击文件整行，或点击了文件夹的复选框 → 勾选/取消
          e.preventDefault()
          var idx = state.selectedFileIds.indexOf(id)
          if (idx >= 0) {
            state.selectedFileIds.splice(idx, 1)
          } else {
            state.selectedFileIds.push(id)
          }
          state.scopeMode = state.selectedFileIds.length > 0 ? 'files' : 'dir'
          renderFileList(state.files)
          updateSelectionInfo()
        }
      })
    })
  }

  function renderBreadcrumb() {
    var container = document.getElementById('breadcrumb')
    var html = ''
    state.breadcrumb.forEach(function (c, i) {
      if (i > 0) html += '<span class="sep">/</span>'
      html += '<span class="crumb" data-id="' + c.id + '">' + esc(c.name) + '</span>'
    })
    container.innerHTML = html

    container.querySelectorAll('.crumb').forEach(function (el, i) {
      el.addEventListener('click', function () {
        state.parentId = el.getAttribute('data-id')
        state.breadcrumb = state.breadcrumb.slice(0, i + 1)
        browseFiles()
      })
    })
  }

  function updateSelectionInfo() {
    var el = document.getElementById('selection-info')
    var text = document.getElementById('selection-text')
    if (state.selectedFileIds.length > 0) {
      el.style.display = 'flex'
      text.textContent = '已选择 ' + state.selectedFileIds.length + ' 个文件'
    } else {
      el.style.display = 'none'
    }
  }

  function clearSelection() {
    state.selectedFileIds = []
    state.scopeMode = 'dir'
    renderFileList(state.files)
    updateSelectionInfo()
  }

  // ══════════════════════════════════
  //  Step 2: Rules & Preview
  // ══════════════════════════════════

  var RULE_CONFIG = {
    replace: {
      label: '查找替换',
      fields: [
        { key: 'pattern', label: '查找', placeholder: '要替换的文本' },
        { key: 'replacement', label: '替换为', placeholder: '新文本' }
      ]
    },
    regex: {
      label: '正则替换',
      fields: [
        { key: 'pattern', label: '正则', placeholder: '例: \\[.*?\\]' },
        { key: 'replacement', label: '替换为', placeholder: '例: EP$1' },
        { key: 'flags', label: '标志', placeholder: 'i/m/s' }
      ]
    },
    insert: {
      label: '插入文本',
      fields: [
        { key: 'text', label: '文本', placeholder: '要插入的文本' },
        { key: 'position', label: '位置', placeholder: '0=开头 -1=末尾', type: 'number' }
      ]
    },
    delete: {
      label: '删除字符',
      fields: [
        { key: 'target', label: '目标', placeholder: '要删除的文本' }
      ]
    },
    sequence: {
      label: '添加序号',
      fields: [
        { key: 'start_num', label: '起始', type: 'number', placeholder: '1' },
        { key: 'step', label: '步长', type: 'number', placeholder: '1' },
        { key: 'padding', label: '补零位数', type: 'number', placeholder: '3' },
        { key: 'position', label: '位置', placeholder: '0=开头 -1=末尾 正数=中间', type: 'number' }
      ]
    },
    pad: {
      label: '数字补零',
      fields: [
        { key: 'target_digits', label: '目标位数', type: 'number', placeholder: '3' },
        { key: 'index', label: '数字位置', type: 'number', placeholder: '留空=全部 0=首段 -1=末段' }
      ]
    },
    case: {
      label: '大小写转换',
      fields: [
        { key: 'case_type', label: '类型', options: ['lower', 'upper', 'title', 'capitalize', 'swap'] }
      ]
    },
    date: {
      label: '添加日期',
      fields: [
        { key: 'format', label: '格式', placeholder: '%Y%m%d' },
        { key: 'position', label: '位置', placeholder: '0=开头 -1=末尾', type: 'number' }
      ]
    }
  }

  function addRule() {
    var type = document.getElementById('new-rule-type').value
    // entering 标记只用于新卡片的入场动画，renderRules 渲染后即清除
    state.rules.push({ type: type, params: {}, entering: true })
    renderRules()
    triggerPreview()
  }

  function removeRule(idx) {
    var list = document.getElementById('rules-list')
    var card = list.querySelectorAll('.rule-card')[idx]
    var rule = state.rules[idx]
    var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches
    if (card && !reduceMotion) {
      // 出场动画：锁定当前高度后归零并淡出，播完再按对象身份移除（防连点错位）
      card.style.height = card.offsetHeight + 'px'
      card.classList.add('leaving')
      requestAnimationFrame(function () { card.style.height = '0px' })
      setTimeout(function () {
        var i = state.rules.indexOf(rule)
        if (i >= 0) state.rules.splice(i, 1)
        renderRules()
        triggerPreview()
      }, 220)
    } else {
      state.rules.splice(idx, 1)
      renderRules()
      triggerPreview()
    }
  }

  function renderRules() {
    var list = document.getElementById('rules-list')
    if (state.rules.length === 0) {
      list.innerHTML = '<div class="status-msg" style="padding:12px">暂无规则</div>'
      resizePanel()
      return
    }

    var html = ''
    state.rules.forEach(function (rule, i) {
      var config = RULE_CONFIG[rule.type]
      // 折叠摘要：第一个非空参数值（通常是正则/查找内容），折叠时与标题同处一行
      var summary = ''
      for (var k in rule.params) {
        if (rule.params[k] !== '') { summary = String(rule.params[k]); break }
      }
      html += '<div class="rule-card' + (rule.collapsed ? ' collapsed' : '') + (rule.entering ? ' entering' : '') + '">'
      html += '<div class="rule-card-header" data-collapse="' + i + '">'
      html += '<span class="rule-card-title">' + config.label + '</span>'
      // 摘要 span 始终渲染（折叠时才显示），折叠切换时就地更新文本、不重渲染
      html += '<span class="rule-summary">' + esc(summary) + '</span>'
      html += '<span class="collapse-icon">▾</span>'
      html += '<button class="btn-remove" data-idx="' + i + '">×</button>'
      html += '</div>'

      // 字段区包一层 grid 容器，折叠/展开时做行高过渡
      html += '<div class="rule-body"><div class="rule-body-inner">'
      config.fields.forEach(function (f) {
        var val = rule.params[f.key]
        if (val === undefined || val === null) val = ''
        html += '<div class="rule-field">'
        html += '<label>' + f.label + '</label>'
        if (f.options) {
          html += '<select data-rule="' + i + '" data-key="' + f.key + '">'
          f.options.forEach(function (o) {
            html += '<option value="' + o + '"' + (val === o ? ' selected' : '') + '>' + o + '</option>'
          })
          html += '</select>'
        } else {
          html += '<input type="' + (f.type || 'text') + '" placeholder="' + (f.placeholder || '') + '" value="' + esc(String(val)) + '" data-rule="' + i + '" data-key="' + f.key + '">'
        }
        html += '</div>'
      })
      html += '</div></div>'
      html += '</div>'
    })
    list.innerHTML = html
    // 入场动画只播一次
    state.rules.forEach(function (r) { delete r.entering })

    // 绑定事件
    list.querySelectorAll('.btn-remove').forEach(function (btn) {
      btn.addEventListener('click', function () { removeRule(parseInt(btn.getAttribute('data-idx'))) })
    })
    // 点击卡片头折叠/展开（× 按钮除外）。
    // 就地切类 + 更新摘要文本，不做整树重渲染——重建 DOM 会让 CSS 过渡无从播放
    list.querySelectorAll('.rule-card-header').forEach(function (hdr) {
      hdr.addEventListener('click', function (e) {
        if (e.target.closest('.btn-remove')) return
        var ri = parseInt(hdr.getAttribute('data-collapse'))
        var rule = state.rules[ri]
        rule.collapsed = !rule.collapsed
        var summaryEl = hdr.querySelector('.rule-summary')
        if (summaryEl) {
          var summary = ''
          for (var k in rule.params) {
            if (rule.params[k] !== '') { summary = String(rule.params[k]); break }
          }
          summaryEl.textContent = summary
        }
        hdr.parentElement.classList.toggle('collapsed', rule.collapsed)
        // 折叠动画结束后再测一次高度，避免上报动画中间态
        setTimeout(resizePanel, 300)
      })
    })
    list.querySelectorAll('input, select').forEach(function (el) {
      el.addEventListener('input', function () {
        var ri = parseInt(el.getAttribute('data-rule'))
        var key = el.getAttribute('data-key')
        if (ri >= 0 && key) {
          state.rules[ri].params[key] = el.value
          triggerPreview()
        }
      })
    })
    enhanceSelects(list)
    resizePanel()
  }

  // 自绘下拉（dropdown.js 未加载时静默跳过，保持原生 select 可用）
  function enhanceSelects(root) {
    if (!window.DriveCatDropdown) return
    root.querySelectorAll('select').forEach(function (s) {
      window.DriveCatDropdown.enhance(s)
    })
  }

  var previewTimer = null
  function triggerPreview() {
    clearTimeout(previewTimer)
    previewTimer = setTimeout(doPreview, 400)
  }

  function doPreview() {
    var area = document.getElementById('preview-area')
    var ruleSpecs = getRuleSpecs()
    if (ruleSpecs.length === 0) {
      area.innerHTML = '<div class="status-msg">添加规则后自动预览</div>'
      return
    }

    area.style.opacity = '0.5'
    DriveCat.api('POST', '/rename/preview', buildRequestBody())
      .then(function (res) {
        var previews = res.previews || []
        if (previews.length === 0) {
          area.innerHTML = '<div class="status-msg">没有匹配的文件</div>'
          return
        }
        var html = ''
        previews.forEach(function (p) {
          var changed = p.changed || p.original_name !== p.new_name
          html += '<div class="preview-row">'
          html += '<span class="preview-old">' + esc(p.original_name) + '</span>'
          html += '<span class="preview-arrow">→</span>'
          html += '<span class="preview-new' + (changed ? ' changed' : '') + '">' + esc(p.new_name) + '</span>'
          html += '</div>'
        })
        area.innerHTML = html
      })
      .catch(function (e) {
        area.innerHTML = '<div class="status-msg" style="color:var(--dc-error)">预览失败: ' + e.message + '</div>'
      })
      .finally(function () {
        area.style.opacity = '1'
        resizePanel()
      })
  }

  function doExecutionPreview() {
    var area = document.getElementById('execution-preview')
    area.innerHTML = '<div class="status-msg">正在加载最终预览...</div>'
    var ruleSpecs = getRuleSpecs()
    if (ruleSpecs.length === 0) {
      area.innerHTML = '<div class="status-msg">没有配置任何规则</div>'
      return
    }

    DriveCat.api('POST', '/rename/preview', buildRequestBody())
      .then(function (res) {
        var previews = res.previews || []
        var changedCount = previews.filter(function(p) { return p.changed || p.original_name !== p.new_name }).length
        var html = '<div class="status-msg" style="padding:12px; border-bottom:1px solid var(--dc-border); font-weight:600;">预计将重命名 ' + changedCount + ' 个文件</div>'
        
        previews.forEach(function (p) {
          var changed = p.changed || p.original_name !== p.new_name
          html += '<div class="preview-row">'
          html += '<span class="preview-old">' + esc(p.original_name) + '</span>'
          html += '<span class="preview-arrow">→</span>'
          html += '<span class="preview-new' + (changed ? ' changed' : '') + '">' + esc(p.new_name) + '</span>'
          html += '</div>'
        })
        area.innerHTML = html
      })
      .catch(function (e) {
        area.innerHTML = '<div class="status-msg" style="color:var(--dc-error)">预览加载失败: ' + e.message + '</div>'
      })
      .finally(function() {
        resizePanel()
      })
  }

  // ── Templates ──

  // 'save'      另存为：输入名称
  // 'overwrite' 另存为撞名：确认覆盖已有模板
  // 'update'    更新模板：确认用当前规则覆盖当前模板
  // 'delete'    删除模板：确认删除
  var modalMode = 'save'
  var modalTemplateName = ''

  // 纯确认类弹窗（无输入框），都是不可撤销操作，确认按钮统一标红
  var CONFIRM_MODALS = {
    delete: {
      title: '删除模板', btn: '删除',
      hint: function (n) { return '确定要删除模板「' + n + '」吗？' },
    },
    update: {
      title: '更新模板', btn: '覆盖',
      hint: function (n) { return '确定用当前规则覆盖模板「' + n + '」吗？' },
    },
    overwrite: {
      title: '模板已存在', btn: '覆盖',
      hint: function (n) { return '模板「' + n + '」已存在，是否覆盖？' },
    },
  }

  function openModal(mode, templateName) {
    modalMode = mode
    modalTemplateName = templateName || ''
    var overlay = document.getElementById('modal-overlay')
    var input = document.getElementById('modal-input')
    var confirmBtn = document.getElementById('modal-confirm-btn')
    var confirm = CONFIRM_MODALS[mode]
    if (confirm) {
      document.getElementById('modal-title').textContent = confirm.title
      document.getElementById('modal-hint').textContent = confirm.hint(modalTemplateName)
      input.style.display = 'none'
      confirmBtn.textContent = confirm.btn
      confirmBtn.classList.add('btn-danger')
    } else {
      document.getElementById('modal-title').textContent = '另存为模板'
      document.getElementById('modal-hint').textContent = '请输入新模板的名称：'
      input.style.display = ''
      input.value = ''
      confirmBtn.textContent = '保存'
      confirmBtn.classList.remove('btn-danger')
    }
    overlay.style.display = 'flex'
    // 确认类：焦点移到弹窗本身而非任何按钮，避免回车连发误触「覆盖/删除」，
    // 也让 Tab 从弹窗内开始
    if (confirm) document.getElementById('modal-content').focus()
    else input.focus()
  }

  // 只采用最后一次发出的拉取：迟到的旧结果可能缺少刚保存的模板，
  // 采用它会让 renderTemplateSelect 误以为当前模板已被删除
  var templatesReq = 0

  function loadTemplates() {
    var req = ++templatesReq
    DriveCat.api('GET', '/rename/templates')
      .then(function (res) {
        if (req !== templatesReq) return
        state.templates = res.templates || []
        renderTemplateSelect()
      })
      .catch(function () { /* ignore */ })
  }

  // 写操作成功后先按后端语义更新本地列表并刷新界面，再拉取同步：
  // 拉取失败或变慢时，撞名检查、当前模板提示、「更新模板」目标仍然正确
  function syncTemplates(templates) {
    state.templates = templates
    renderTemplateSelect()
    loadTemplates()
  }

  function renderTemplateSelect() {
    var sel = document.getElementById('template-select')
    sel.innerHTML = '<option value="">— 选择模板 —</option>'
    var currentIdx = -1
    state.templates.forEach(function (t, i) {
      var opt = document.createElement('option')
      opt.value = i
      opt.textContent = t.name
      sel.appendChild(opt)
      if (t.name === state.currentTemplate) currentIdx = i
    })
    // 当前模板已不在列表里（被删除）→ 清空，「更新模板」随之置灰
    if (currentIdx < 0) state.currentTemplate = null
    // 重建选项会丢失选中项，选回当前模板
    sel.value = currentIdx < 0 ? '' : String(currentIdx)
    renderCurrentTemplate()
  }

  function renderCurrentTemplate() {
    var name = state.currentTemplate
    var label = document.getElementById('template-current')
    label.textContent = name ? '当前模板：' + name : ''
    label.style.display = name ? '' : 'none'
    document.getElementById('btn-update-template').disabled = !name
  }

  function loadTemplate() {
    var sel = document.getElementById('template-select')
    var idx = parseInt(sel.value)
    if (isNaN(idx) || !state.templates[idx]) {
      DriveCat.toast('请先选择一个模板', 'warning')
      return
    }
    state.rules = JSON.parse(JSON.stringify(state.templates[idx].rules))
    state.currentTemplate = state.templates[idx].name
    loadSeq++
    renderCurrentTemplate()
    renderRules()
    triggerPreview()
    DriveCat.toast('已加载模板: ' + state.templates[idx].name, 'success')
  }

  function updateTemplate() {
    if (!state.currentTemplate) {
      DriveCat.toast('请先加载一个模板', 'warning')
      return
    }
    if (getRuleSpecs().length === 0) {
      DriveCat.toast('请先添加规则', 'warning')
      return
    }
    openModal('update', state.currentTemplate)
  }

  function saveTemplate() {
    var ruleSpecs = getRuleSpecs()
    if (ruleSpecs.length === 0) {
      DriveCat.toast('请先添加规则', 'warning')
      return
    }
    openModal('save')
  }

  function deleteTemplate() {
    var sel = document.getElementById('template-select')
    var idx = parseInt(sel.value)
    if (isNaN(idx) || !state.templates[idx]) {
      DriveCat.toast('请先选择一个模板', 'warning')
      return
    }
    openModal('delete', state.templates[idx].name)
  }

  function closeModal() {
    document.getElementById('modal-overlay').style.display = 'none'
  }

  function confirmModal() {
    var tplName = modalTemplateName
    if (modalMode === 'delete') {
      closeModal()
      // 删的若是当前模板，renderTemplateSelect 重建列表时会把它清空
      DriveCat.api('DELETE', '/rename/templates/' + encodeURIComponent(tplName))
        .then(function () {
          DriveCat.toast('模板已删除: ' + tplName, 'success')
          syncTemplates(state.templates.filter(function (t) { return t.name !== tplName }))
        }).catch(function () {
          DriveCat.toast('删除失败', 'error')
        })
      return
    }
    if (modalMode === 'update' || modalMode === 'overwrite') {
      closeModal()
      putTemplate(tplName, modalMode === 'update' ? '模板已更新: ' : '模板已保存: ')
      return
    }

    var name = document.getElementById('modal-input').value.trim()
    if (!name) {
      DriveCat.toast('请输入模板名称', 'warning')
      return
    }
    if (state.templates.some(function (t) { return t.name === name })) {
      // 弹窗不关，原地切成覆盖确认
      openModal('overwrite', name)
      return
    }
    closeModal()
    putTemplate(name, '模板已保存: ')
  }

  // 每次「加载」自增。保存请求在途期间若用户加载过模板（哪怕又加载回同一个），
  // 界面规则已不是这次保存的内容，响应回来时不能再把当前模板切过去
  var loadSeq = 0

  // 后端同名即覆盖；保存成功后该模板成为当前模板（另存为也切过去）
  function putTemplate(name, okPrefix) {
    var seq = loadSeq
    var rules = getRuleSpecs()
    DriveCat.api('POST', '/rename/templates', {
      name: name,
      rules: rules,
    }).then(function () {
      if (seq === loadSeq) state.currentTemplate = name
      DriveCat.toast(okPrefix + name, 'success')
      // 后端语义：同名删旧、追加到末尾
      var list = state.templates.filter(function (t) { return t.name !== name })
      list.push({ name: name, rules: rules })
      syncTemplates(list)
    }).catch(function () {
      DriveCat.toast('保存失败', 'error')
    })
  }

  // ══════════════════════════════════
  //  Step 3: Execute with SSE
  // ══════════════════════════════════

  function doExecute() {
    if (state.executing) return
    var ruleSpecs = getRuleSpecs()
    if (ruleSpecs.length === 0) {
      DriveCat.toast('请先配置规则', 'error')
      return
    }

    state.executing = true
    state.concurrency = parseInt(document.getElementById('concurrency').value) || 10
    state.pauseMs = parseInt(document.getElementById('pause-ms').value)
    if (isNaN(state.pauseMs) || state.pauseMs < 0) state.pauseMs = 1000

    document.getElementById('btn-execute').disabled = true
    document.getElementById('btn-execute').textContent = '执行中...'
    document.getElementById('btn-back-2').disabled = true
    document.getElementById('progress-section').style.display = 'block'
    document.getElementById('progress-log').innerHTML = ''
    document.getElementById('progress-fill').style.width = '0%'
    document.getElementById('progress-stats').textContent = '连接中...'
    document.getElementById('run-summary').style.display = 'none'

    // 实时计时：请求挂起时计时仍在走，用户能感知任务还活着
    var execStartTs = Date.now()
    var statsBase = '连接中...'
    var elapsedTimer = setInterval(function () {
      document.getElementById('progress-stats').textContent =
        statsBase + ' · ' + formatElapsed(Date.now() - execStartTs)
    }, 250)

    var body = buildRequestBody()
    body.concurrency = state.concurrency
    body.pause_ms = state.pauseMs
    // 重试模式：只跑上一轮失败的文件，避免对已改名的文件二次应用规则
    if (state.retryFileIds && state.retryFileIds.length > 0) {
      body.file_ids = state.retryFileIds
    }
    state.retryFileIds = null

    var pluginId = (DriveCat.getContext() || {}).plugin_id || ''
    var url = API_BASE + '/api/plugins/' + pluginId + '/rename/execute'

    fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + _token },
      body: JSON.stringify(body),
    }).then(function (response) {
      if (!response.ok) {
        return response.text().then(function (text) {
          throw new Error('HTTP ' + response.status + ': ' + (text || response.statusText))
        })
      }
      var reader = response.body.getReader()
      var decoder = new TextDecoder()
      var buffer = ''
      var total = 0
      var done_count = 0
      var success = 0
      var failed = 0
      var failedIds = []
      var finished = false

      function finishOnce(s, f, k, elapsedMs, rate) {
        if (finished) return
        finished = true
        clearInterval(elapsedTimer)
        // 服务端没带耗时时（异常断流）用客户端计时兜底
        if (typeof elapsedMs !== 'number') elapsedMs = Date.now() - execStartTs
        finishExecution(s, f, k, failedIds, elapsedMs, rate)
      }

      function pump() {
        return reader.read().then(function (result) {
          if (finished) return
          if (result.done) {
            finishOnce(success, failed, total - success - failed)
            return
          }
          buffer += decoder.decode(result.value, { stream: true })
          var lines = buffer.split('\n')
          buffer = lines.pop() // 留下不完整的行

          lines.forEach(function (line) {
            line = line.trim()
            if (!line.startsWith('data: ')) return
            var payload = line.slice(6)
            if (payload === '[DONE]') return

            try {
              var event = JSON.parse(payload)
              if (event.type === 'start') {
                total = event.total
                statsBase = '0 / ' + total
              } else if (event.type === 'progress') {
                done_count++
                if (event.status === 'success') success++
                if (event.status === 'failed') { failed++; failedIds.push(event.file_id) }
                var pct = Math.round((done_count / total) * 100)
                document.getElementById('progress-fill').style.width = pct + '%'
                statsBase = done_count + ' / ' + total + '  (' + pct + '%)'
                appendLog(event)
              } else if (event.type === 'done') {
                finishOnce(event.success, event.failed, event.skipped, event.elapsed_ms, event.rate)
              }
            } catch (e) { /* ignore parse errors */ }
          })

          if (finished) return
          return pump()
        })
      }

      return pump()
    }).catch(function (e) {
      clearInterval(elapsedTimer)
      DriveCat.toast('执行失败: ' + e.message, 'error')
      resetExecutionUI()
    })
  }

  function resetExecutionUI() {
    state.executing = false
    var btn = document.getElementById('btn-execute')
    btn.disabled = false
    btn.textContent = '🚀 开始重命名'
    btn.classList.remove('btn-finished')
    document.getElementById('btn-back-2').disabled = false
  }

  /** 每次进入 Step 3 重置执行区：新预览等于新一轮，清掉上一轮的完成/重试态 */
  function resetRunUI() {
    resetExecutionUI()
    state.retryFileIds = null
    document.getElementById('run-summary').style.display = 'none'
    document.getElementById('progress-section').style.display = 'none'
    document.getElementById('progress-log').innerHTML = ''
    document.getElementById('progress-fill').style.width = '0%'
    document.getElementById('progress-stats').textContent = '0 / 0'
  }

  function appendLog(event) {
    var log = document.getElementById('progress-log')
    var div = document.createElement('div')
    div.className = 'log-item'
    div.innerHTML = '<span>' + esc(event.original) + ' → ' + esc(event.new) + '</span>'
      + '<span class="log-status ' + event.status + '">' + event.status + '</span>'
    log.appendChild(div)
    log.scrollTop = log.scrollHeight
  }

  function finishExecution(success, failed, skipped, failedIds, elapsedMs, rate) {
    state.executing = false
    document.getElementById('btn-back-2').disabled = false
    var btn = document.getElementById('btn-execute')
    var summaryEl = document.getElementById('run-summary')

    var timing = ''
    if (typeof elapsedMs === 'number') timing += ' · 耗时 ' + formatElapsed(elapsedMs)
    if (typeof rate === 'number' && rate > 0) timing += ' · ' + rate.toFixed(1) + ' 个/秒'

    if (failed > 0) {
      // 部分失败：按钮换成重试入口，只重跑失败的文件
      state.retryFileIds = failedIds || []
      btn.disabled = false
      btn.textContent = '↺ 重试失败项 (' + failed + ')'
      summaryEl.className = 'run-summary warn'
      summaryEl.textContent = '⚠ 完成：成功 ' + success + '，失败 ' + failed +
        (skipped > 0 ? '，跳过 ' + skipped : '') + timing
    } else {
      // 全部完成：完成态禁用，防止重复点击对已改名文件二次应用规则
      btn.disabled = true
      btn.textContent = '✓ 已完成'
      btn.classList.add('btn-finished')
      summaryEl.className = 'run-summary ok'
      summaryEl.textContent = '✓ 全部完成：成功 ' + success +
        (skipped > 0 ? '，跳过 ' + skipped : '') + timing
    }
    summaryEl.style.display = 'block'

    var msg = '完成！成功 ' + success
    if (failed > 0) msg += '，失败 ' + failed
    if (skipped > 0) msg += '，跳过 ' + skipped
    DriveCat.toast(msg, failed > 0 ? 'warning' : 'success')
  }

  // ══════════════════════════════════
  //  Helpers
  // ══════════════════════════════════

  /**
   * 通知宿主调整 iframe 高度。右键弹窗受宿主 modal max-height（常见 70-85vh）
   * 限制，上报保守高度保证 iframe 不超出弹窗；超出的内容由面板内部滚动接管。
   */
  function resizePanel() {
    var max = 700
    if (state.mode === 'contextmenu') max = window.innerWidth <= 600 ? 480 : 560
    DriveCat.resize(max)
  }

  function getRuleSpecs() {
    return state.rules.map(function (r) {
      var params = {}
      // 只转换声明为 number 的字段（序号/补零/位置等）。
      // 纯数字文本（如 tmdbid 替换值）若被转成 int，后端 re.sub 会 TypeError → 500。
      var numericKeys = {}
      var fields = (RULE_CONFIG[r.type] || {}).fields || []
      fields.forEach(function (f) { if (f.type === 'number') numericKeys[f.key] = true })
      for (var k in r.params) {
        var v = r.params[k]
        if (numericKeys[k]) {
          if (typeof v === 'string' && /^-?\d+$/.test(v)) v = parseInt(v, 10)
        } else if (typeof v === 'number') {
          v = String(v)  // 兼容旧模板里已被存成数字的文本字段
        }
        params[k] = v
      }
      if ((r.type === 'replace' || r.type === 'regex') &&
          (params.replacement === undefined || params.replacement === null)) {
        params.replacement = ''
      }
      return { type: r.type, params: params }
    }).filter(function (r) {
      if (r.type === 'insert' && !r.params.text) return false
      if ((r.type === 'replace' || r.type === 'regex') && !r.params.pattern) return false
      var hasVal = false
      for (var k in r.params) if (r.params[k] !== '') hasVal = true
      return hasVal || r.type === 'case' || r.type === 'sequence'
    })
  }

  function buildRequestBody() {
    var body = {
      drive_config_id: state.driveId,
      parent_id: state.parentId,
      rules: getRuleSpecs(),
    }
    if (state.scopeMode === 'files' && state.selectedFileIds.length > 0) {
      body.file_ids = state.selectedFileIds
    }
    return body
  }

  function formatSize(bytes) {
    if (!bytes) return ''
    var units = ['B', 'KB', 'MB', 'GB']
    var i = 0
    var b = bytes
    while (b >= 1024 && i < units.length - 1) { b /= 1024; i++ }
    return b.toFixed(i > 0 ? 1 : 0) + ' ' + units[i]
  }

  function formatElapsed(ms) {
    var s = ms / 1000
    if (s < 60) return s.toFixed(1) + ' 秒'
    return Math.floor(s / 60) + ' 分 ' + Math.round(s % 60) + ' 秒'
  }

  function esc(s) {
    if (!s) return ''
    var d = document.createElement('div')
    d.textContent = s
    return d.innerHTML
  }

  // ── Expose to HTML onclick handlers ──
  window.App = {
    goStep: goStep,
    addRule: addRule,
    clearSelection: clearSelection,
    loadTemplate: loadTemplate,
    updateTemplate: updateTemplate,
    saveTemplate: saveTemplate,
    deleteTemplate: deleteTemplate,
    closeModal: closeModal,
    confirmModal: confirmModal,
    doExecute: doExecute,
  }

  // 弹窗键盘：挂在 document 上，输入框隐藏、焦点不在其中时 Esc 也能关闭。
  // Enter 只在输入名称阶段、且焦点在输入框时提交：焦点在按钮上时由按钮自身的
  // 回车激活处理，这里再提交会重复。确认类弹窗打开时焦点移到弹窗本身（见 openModal），
  // 回车（含按住连发）不会落到「覆盖/删除」按钮上
  document.addEventListener('keydown', function (e) {
    if (document.getElementById('modal-overlay').style.display !== 'flex') return
    // 输入法组词中：回车是把拼音/字母上屏、Esc 是取消组词，都不是给弹窗的。
    // Safari 上屏那一下 isComposing 已为 false，只能靠 keyCode 229 识别
    if (e.isComposing || e.keyCode === 229) return
    if (e.key === 'Escape') {
      closeModal()
    } else if (e.key === 'Enter' && modalMode === 'save' && !e.repeat &&
               e.target === document.getElementById('modal-input')) {
      e.preventDefault()
      confirmModal()
    }
  })

  // 包装静态 select（网盘/模板/规则类型）；动态选项变化由组件内 MutationObserver 同步
  enhanceSelects(document)
})()
