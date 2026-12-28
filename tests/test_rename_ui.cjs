const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

function parseRuleInputs(html) {
  const inputs = []
  for (const match of html.matchAll(/<input\b[^>]*>/g)) {
    const attrs = {}
    const listeners = {}
    for (const attr of match[0].matchAll(/([\w-]+)="([^"]*)"/g)) attrs[attr[1]] = attr[2]
    inputs.push({
      value: attrs.value || '',
      getAttribute(name) { return attrs[name] },
      addEventListener(event, callback) { listeners[event] = callback },
      setValue(value) {
        this.value = String(value)
        if (listeners.input) listeners.input()
      },
    })
  }
  return inputs
}

function openPlugin(context, opts = {}) {
  const elements = new Map()
  const docKeydown = []
  let focusedId = null
  function element(id) {
    if (!elements.has(id)) {
      const classes = new Set(id === 'step-1' ? ['active'] : [])
      let html = ''
      elements.set(id, {
        id, style: {}, textContent: '',
        // 和真实 select 一致：重写选项会丢掉原选中值，否则“选回当前模板”的断言形同虚设
        get innerHTML() { return html },
        set innerHTML(value) { html = String(value); this.value = '' },
        classList: {
          toggle(name, enabled) { enabled ? classes.add(name) : classes.delete(name) },
          contains(name) { return classes.has(name) },
          add(name) { classes.add(name) },
          remove(name) { classes.delete(name) },
        },
        addEventListener() {},
        focus() { focusedId = id },
        querySelectorAll(selector) {
          if (id === 'rules-list' && selector === 'input, select') {
            if (this._inputsHtml !== this.innerHTML) {
              this._inputsHtml = this.innerHTML
              this._inputs = parseRuleInputs(this.innerHTML)
            }
            return this._inputs
          }
          return []
        },
        appendChild() {},
      })
    }
    return elements.get(id)
  }
  const requests = []
  const warnings = []
  // 模板存储模拟后端语义：POST 同名覆盖（删旧追加到末尾），DELETE 按名删除
  const templateStore = (opts.templates || []).map(t => ({ ...t }))
  const heldWrites = []
  const heldReads = []
  const ctl = { failReads: false }
  let init, preview
  const sandbox = {
    window: { location: { origin: 'http://localhost' }, addEventListener() {} },
    document: {
      getElementById: element,
      addEventListener(type, callback) { if (type === 'keydown') docKeydown.push(callback) },
      createElement() {
        let text = ''
        let html = ''
        return {
          value: '',
          get textContent() { return text },
          set textContent(value) {
            text = String(value)
            html = text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
          },
          get innerHTML() { return html },
          set innerHTML(value) { html = String(value) },
        }
      },
      querySelectorAll(selector) {
        return selector === '.step-panel' ? [1, 2, 3].map(n => element('step-' + n)) : []
      },
    },
    DriveCat: {
      onInit(callback) { init = callback }, resize() {},
      toast(message) { warnings.push(message) },
      getContext() { return {} },
      // 真 SDK 的 DriveCat.fetch 会补 /api/plugins/{id} 前缀和令牌；这里直接交给下面的 fetch 桩
      fetch(path, init) { return sandbox.fetch(path, init) },
      api(method, path, body) {
        if (method === 'GET' && path === '/rename/templates') {
          if (ctl.failReads) return Promise.reject(new Error('network'))
          // 快照取发出时刻的后端状态；holdTemplateReads 时由测试按任意顺序 releaseRead(i)
          const snapshot = templateStore.slice()
          if (opts.holdTemplateReads) {
            return new Promise(r => heldReads.push(() => r({ templates: snapshot })))
          }
          return Promise.resolve({ templates: snapshot })
        }
        requests.push({ method, path, body })
        if (method === 'POST' && path === '/rename/templates') {
          const commit = () => {
            const saved = JSON.parse(JSON.stringify(body))
            const i = templateStore.findIndex(t => t.name === saved.name)
            if (i >= 0) templateStore.splice(i, 1)
            templateStore.push(saved)
            return { ok: true }
          }
          // holdTemplateWrites：模拟慢请求，由测试调用 releaseWrites() 才返回
          if (opts.holdTemplateWrites) return new Promise(r => heldWrites.push(() => r(commit())))
          return Promise.resolve(commit())
        }
        if (method === 'DELETE' && path.startsWith('/rename/templates/')) {
          const name = decodeURIComponent(path.slice('/rename/templates/'.length))
          const i = templateStore.findIndex(t => t.name === name)
          if (i >= 0) templateStore.splice(i, 1)
          return Promise.resolve({ ok: true })
        }
        return new Promise(() => {})
      },
    },
    fetch: opts.sse
      ? function () {
        const chunks = opts.sse.slice()
        return Promise.resolve({
          ok: true,
          body: {
            getReader() {
              return {
                read() {
                  const next = chunks.shift()
                  return Promise.resolve(next === undefined
                    ? { done: true }
                    : { done: false, value: Buffer.from(next) })
                },
              }
            },
          },
        })
      }
      : function () { return new Promise(() => {}) },
    setTimeout(callback) { preview = callback }, clearTimeout() {},
    setInterval() { return 0 }, clearInterval() {},
    TextDecoder: require('node:util').TextDecoder,
  }
  vm.runInNewContext(readFileSync(join(__dirname, '../plugins/rename/ui/app.js'), 'utf8'), sandbox)
  init(context)
  return {
    element, warnings, requests, templateStore,
    releaseWrites() { heldWrites.splice(0).forEach(release => release()) },
    releaseRead(i) { heldReads[i]() },
    ctl,
    focusedId() { return focusedId },
    // 模拟一次键盘事件冒泡到 document；target 默认是当前焦点元素
    keydown(key, { repeat = false, targetId = focusedId, isComposing = false, keyCode } = {}) {
      const event = { key, repeat, isComposing, keyCode, target: element(targetId), preventDefault() {} }
      docKeydown.forEach(listener => listener(event))
    },
    app: sandbox.window.App,
    runPreview() { preview() },
    previewBody() {
      element('new-rule-type').value = 'case'
      sandbox.window.App.addRule()
      preview()
      return JSON.parse(JSON.stringify(requests.find(r => r.path === '/rename/preview').body))
    },
  }
}

test('directory context opens rules and previews the selected directory contents', () => {
  const ui = openPlugin({ drive_id: 7, parent_id: 'root', selected_file: { id: 'folder', is_dir: true } })
  assert.equal(ui.element('step-2').classList.contains('active'), true)
  assert.deepEqual(ui.warnings, [])
  const body = ui.previewBody()
  assert.equal(body.drive_config_id, 7)
  assert.equal(body.parent_id, 'folder')
  assert.equal(Object.hasOwn(body, 'file_ids'), false)
})

test('file context opens rules and limits the preview to the selected file', () => {
  const ui = openPlugin({ drive_id: 7, parent_id: 'folder', selected_file: { id: 'file', is_dir: false } })
  assert.equal(ui.element('step-2').classList.contains('active'), true)
  assert.deepEqual(ui.warnings, [])
  const body = ui.previewBody()
  assert.equal(body.parent_id, 'folder')
  assert.deepEqual(body.file_ids, ['file'])
})

test('file context prefers selected_file.parent_id over stale ctx.parent_id (e.g. search results)', () => {
  const inSubdir = openPlugin({
    drive_id: 7,
    parent_id: '0',
    selected_file: { id: 'file', is_dir: false, parent_id: 'sub_folder' },
  })
  assert.equal(inSubdir.previewBody().parent_id, 'sub_folder')

  const inRootStr = openPlugin({
    drive_id: 7,
    parent_id: 'other_folder',
    selected_file: { id: 'root_file', is_dir: false, parent_id: '0' },
  })
  assert.equal(inRootStr.previewBody().parent_id, '0')

  const inRootNum = openPlugin({
    drive_id: 7,
    parent_id: 'other_folder',
    selected_file: { id: 'root_file', is_dir: false, parent_id: 0 },
  })
  assert.equal(inRootNum.previewBody().parent_id, '0')

  // 目录右键仍针对目录自身内容，不改成目录的 parent_id
  const dirCtx = openPlugin({
    drive_id: 7,
    parent_id: '0',
    selected_file: { id: 'target_dir', is_dir: true, parent_id: 'upper_dir' },
  })
  assert.equal(dirCtx.previewBody().parent_id, 'target_dir')
})

test('standalone entry still requires a selection', () => {
  const ui = openPlugin({ drive_id: 7, parent_id: 'root', selected_file: null })
  ui.app.goStep(2)
  assert.equal(ui.element('step-1').classList.contains('active'), true)
  assert.deepEqual(ui.warnings, ['请至少选择一个文件或目录'])
})

test('context entry still requires a drive', () => {
  const ui = openPlugin({ selected_file: { id: 'folder', is_dir: true } })
  assert.equal(ui.element('step-1').classList.contains('active'), true)
  assert.deepEqual(ui.warnings, ['请先选择网盘'])
})

test('digit-only regex replacement stays a string (backend re.sub would 500 on int)', async () => {
  const ui = openPlugin(
    { drive_id: 7, parent_id: 'root', selected_file: { id: 'folder', is_dir: true } },
    // 旧模板可能已把 replacement 存成数字，两种情况都必须发字符串
    { templates: [
      { name: 'legacy-int', rules: [{ type: 'regex', params: { pattern: 'x', replacement: 123456 } }] },
      { name: 'typed-str', rules: [{ type: 'regex', params: { pattern: 'x', replacement: '123456' } }] },
    ] },
  )
  await new Promise(r => setImmediate(r))  // flush loadTemplates
  for (const idx of ['0', '1']) {
    ui.requests.length = 0
    ui.element('template-select').value = idx
    ui.app.loadTemplate()
    ui.runPreview()
    const body = JSON.parse(JSON.stringify(ui.requests.find(r => r.path === '/rename/preview').body))
    assert.equal(body.rules[0].params.replacement, '123456')
  }
})

test('incomplete template rules are normalized before preview', async () => {
  const ui = openPlugin(
    { drive_id: 7, parent_id: 'root', selected_file: { id: 'folder', is_dir: true } },
    { templates: [{ name: 'incomplete', rules: [
      { type: 'insert', params: { position: 0 } },
      { type: 'replace', params: { pattern: 'x' } },
      { type: 'regex', params: { pattern: 'y' } },
    ] }] },
  )
  await new Promise(r => setImmediate(r))
  ui.element('template-select').value = '0'
  ui.app.loadTemplate()
  ui.runPreview()
  const body = JSON.parse(JSON.stringify(ui.requests.find(r => r.path === '/rename/preview').body))
  assert.deepEqual(body.rules, [
    { type: 'replace', params: { pattern: 'x', replacement: '' } },
    { type: 'regex', params: { pattern: 'y', replacement: '' } },
  ])
})


test('sequence position entered in the UI reaches the preview request', () => {
  const ui = openPlugin(
    { drive_id: 7, parent_id: 'root', selected_file: { id: 'folder', is_dir: true } },
  )
  ui.element('new-rule-type').value = 'sequence'
  ui.app.addRule()
  const fields = ui.element('rules-list').querySelectorAll('input, select')
  for (const [key, value] of [['start_num', '1'], ['step', '1'], ['padding', '2'], ['position', '4']]) {
    fields.find(field => field.getAttribute('data-key') === key).setValue(value)
  }
  ui.runPreview()
  const body = JSON.parse(JSON.stringify(ui.requests.find(r => r.path === '/rename/preview').body))
  assert.deepEqual(body.rules, [
    { type: 'sequence', params: { start_num: 1, step: 1, padding: 2, position: 4 } },
  ])
})


test('sequence rule exposes position and submits it as a number', async () => {
  const ui = openPlugin(
    { drive_id: 7, parent_id: 'root', selected_file: { id: 'folder', is_dir: true } },
    { templates: [{ name: 'middle', rules: [
      { type: 'sequence', params: { start_num: '1', step: '1', padding: '3', position: '3' } },
    ] }] },
  )
  await new Promise(r => setImmediate(r))
  ui.element('template-select').value = '0'
  ui.app.loadTemplate()
  assert.match(ui.element('rules-list').innerHTML, /data-key="position"/)
  ui.runPreview()
  const body = JSON.parse(JSON.stringify(ui.requests.find(r => r.path === '/rename/preview').body))
  assert.deepEqual(body.rules, [
    { type: 'sequence', params: { start_num: 1, step: 1, padding: 3, position: 3 } },
  ])
})


test('pad rule exposes number index and submits it as a number', async () => {
  const ui = openPlugin(
    { drive_id: 7, parent_id: 'root', selected_file: { id: 'folder', is_dir: true } },
    { templates: [{ name: 'episode', rules: [
      { type: 'pad', params: { target_digits: '3', index: 0 } },
    ] }] },
  )
  await new Promise(r => setImmediate(r))
  ui.element('template-select').value = '0'
  ui.app.loadTemplate()
  assert.match(ui.element('rules-list').innerHTML, /value="0"[^>]*data-key="index"/)
  ui.runPreview()
  const body = JSON.parse(JSON.stringify(ui.requests.find(r => r.path === '/rename/preview').body))
  assert.deepEqual(body.rules, [
    { type: 'pad', params: { target_digits: 3, index: 0 } },
  ])
})


test('execute shows elapsed time and rate from the done event', async () => {
  const ui = openPlugin(
    { drive_id: 7, parent_id: 'root', selected_file: { id: 'folder', is_dir: true } },
    { sse: [
      'data: {"type":"start","total":2}\n\n',
      'data: {"type":"progress","index":0,"file_id":"a","original":"a.mkv","new":"b.mkv","status":"success"}\n\n',
      'data: {"type":"progress","index":1,"file_id":"b","original":"c.mkv","new":"d.mkv","status":"success"}\n\n',
      'data: {"type":"done","total":2,"success":2,"failed":0,"skipped":0,"elapsed_ms":42300,"rate":3.71}\n\n',
      'data: [DONE]\n\n',
    ] },
  )
  ui.element('new-rule-type').value = 'case'
  ui.app.addRule()
  ui.app.doExecute()
  for (let i = 0; i < 10 && !ui.element('run-summary').textContent; i++) {
    await new Promise(r => setImmediate(r))
  }
  const summary = ui.element('run-summary')
  assert.match(summary.textContent, /成功 2/)
  assert.match(summary.textContent, /耗时 42\.3 秒/)
  assert.match(summary.textContent, /3\.7 个\/秒/)
  assert.equal(ui.element('btn-execute').textContent, '✓ 已完成')
  assert.equal(ui.element('btn-execute').disabled, true)
})


// ── 模板：更新 / 另存为 / 删除 与“当前模板” ──

const DIR_CTX = { drive_id: 7, parent_id: 'root', selected_file: { id: 'folder', is_dir: true } }
const flush = () => new Promise(r => setImmediate(r))
const templateWrites = ui => ui.requests.filter(r => r.path.startsWith('/rename/templates'))
const lowerRule = () => ({ type: 'case', params: { case_type: 'lower' } })

function loadAt(ui, idx) {
  ui.element('template-select').value = String(idx)
  ui.app.loadTemplate()
}

test('update template overwrites the loaded template, not the one merely selected', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [
    { name: 'alpha', rules: [lowerRule()] },
    { name: 'beta', rules: [lowerRule()] },
  ] })
  await flush()
  assert.equal(ui.element('btn-update-template').disabled, true)

  loadAt(ui, 0)
  assert.equal(ui.element('btn-update-template').disabled, false)
  assert.equal(ui.element('template-current').textContent, '当前模板：alpha')

  ui.element('new-rule-type').value = 'case'
  ui.app.addRule()
  ui.element('template-select').value = '1'  // 切到 beta 但没点加载
  ui.app.updateTemplate()
  assert.equal(ui.element('modal-hint').textContent, '确定用当前规则覆盖模板「alpha」吗？')
  assert.equal(templateWrites(ui).length, 0)  // 确认前不写

  ui.app.confirmModal()
  await flush()
  const writes = templateWrites(ui)
  assert.equal(writes.length, 1)
  assert.equal(writes[0].method, 'POST')
  assert.equal(writes[0].body.name, 'alpha')
  assert.equal(writes[0].body.rules.length, 2)
  // 后端同名覆盖会把 alpha 挪到末尾；列表重建后仍选中它
  assert.deepEqual(ui.templateStore.map(t => t.name), ['beta', 'alpha'])
  assert.equal(ui.element('template-select').value, '1')
  assert.equal(ui.element('template-current').textContent, '当前模板：alpha')
})

test('update template without a loaded template only warns', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [{ name: 'alpha', rules: [lowerRule()] }] })
  await flush()
  ui.element('new-rule-type').value = 'case'
  ui.app.addRule()
  ui.app.updateTemplate()
  assert.ok(ui.warnings.includes('请先加载一个模板'))
  assert.notEqual(ui.element('modal-overlay').style.display, 'flex')
  assert.equal(templateWrites(ui).length, 0)
})

test('save as a new name switches the current template to it', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [{ name: 'alpha', rules: [lowerRule()] }] })
  await flush()
  loadAt(ui, 0)
  ui.app.saveTemplate()
  ui.element('modal-input').value = '  gamma  '
  ui.app.confirmModal()
  await flush()
  assert.equal(templateWrites(ui)[0].body.name, 'gamma')
  assert.equal(ui.element('template-current').textContent, '当前模板：gamma')
  assert.equal(ui.element('template-select').value, '1')
})

test('save as an existing name asks before overwriting', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [{ name: 'alpha', rules: [lowerRule()] }] })
  await flush()
  ui.element('new-rule-type').value = 'case'
  ui.app.addRule()
  ui.app.saveTemplate()
  ui.element('modal-input').value = 'alpha'
  ui.app.confirmModal()
  assert.equal(templateWrites(ui).length, 0)
  assert.equal(ui.element('modal-overlay').style.display, 'flex')
  assert.equal(ui.element('modal-hint').textContent, '模板「alpha」已存在，是否覆盖？')

  ui.app.confirmModal()
  await flush()
  assert.equal(templateWrites(ui).length, 1)
  assert.equal(templateWrites(ui)[0].body.name, 'alpha')
  assert.equal(ui.element('template-current').textContent, '当前模板：alpha')
})

test('deleting another template keeps the current one; deleting the current clears it', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [
    { name: 'alpha', rules: [lowerRule()] },
    { name: 'beta', rules: [lowerRule()] },
  ] })
  await flush()
  loadAt(ui, 0)

  ui.element('template-select').value = '1'
  ui.app.deleteTemplate()
  ui.app.confirmModal()
  await flush()
  assert.equal(ui.element('template-current').textContent, '当前模板：alpha')
  assert.equal(ui.element('template-select').value, '0')
  assert.equal(ui.element('btn-update-template').disabled, false)

  ui.app.deleteTemplate()
  ui.app.confirmModal()
  await flush()
  assert.equal(ui.element('template-current').style.display, 'none')
  assert.equal(ui.element('template-select').value, '')
  assert.equal(ui.element('btn-update-template').disabled, true)
})

test('a late save response does not override templates loaded meanwhile', async () => {
  const ui = openPlugin(DIR_CTX, { holdTemplateWrites: true, templates: [
    { name: 'alpha', rules: [lowerRule()] },
    { name: 'beta', rules: [lowerRule()] },
  ] })
  await flush()
  loadAt(ui, 0)
  ui.app.saveTemplate()
  ui.element('modal-input').value = 'gamma'
  ui.app.confirmModal()
  // 请求未返回时先加载 beta 再加载回 alpha：只比较模板名会误以为“没变”
  loadAt(ui, 1)
  loadAt(ui, 0)
  ui.releaseWrites()
  await flush()
  assert.deepEqual(ui.templateStore.map(t => t.name), ['alpha', 'beta', 'gamma'])
  assert.equal(ui.element('template-current').textContent, '当前模板：alpha')
  assert.equal(ui.element('template-select').value, '0')
  ui.app.updateTemplate()
  assert.equal(ui.element('modal-hint').textContent, '确定用当前规则覆盖模板「alpha」吗？')
})

test('a stale template list arriving late is ignored', async () => {
  const ui = openPlugin(DIR_CTX, { holdTemplateReads: true, templates: [{ name: 'alpha', rules: [lowerRule()] }] })
  ui.releaseRead(0)  // 初始化拉取
  await flush()
  for (const name of ['gamma', 'delta']) {
    ui.app.saveTemplate()
    ui.element('modal-input').value = name
    ui.app.confirmModal()
    await flush()
  }
  // 保存 gamma 后的拉取（快照里没有 delta）晚于保存 delta 后的拉取返回
  ui.releaseRead(2)
  await flush()
  ui.releaseRead(1)
  await flush()
  assert.equal(ui.element('template-current').textContent, '当前模板：delta')
  assert.equal(ui.element('btn-update-template').disabled, false)
  assert.equal(ui.element('template-select').value, '2')
})

test('template state stays consistent when the list refresh fails', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [{ name: 'alpha', rules: [lowerRule()] }] })
  await flush()
  loadAt(ui, 0)
  ui.ctl.failReads = true

  ui.app.saveTemplate()
  ui.element('modal-input').value = 'gamma'
  ui.app.confirmModal()
  await flush()
  assert.equal(ui.element('template-current').textContent, '当前模板：gamma')
  assert.equal(ui.element('template-select').value, '1')

  // 刷新失败也能识别刚存的同名模板
  ui.app.saveTemplate()
  ui.element('modal-input').value = 'gamma'
  ui.app.confirmModal()
  assert.equal(ui.element('modal-hint').textContent, '模板「gamma」已存在，是否覆盖？')
  ui.app.closeModal()

  // 删除当前模板后刷新失败：仍应清空，不能留着可点的「更新模板」把它建回来
  ui.app.deleteTemplate()
  ui.app.confirmModal()
  await flush()
  assert.equal(ui.element('template-current').style.display, 'none')
  assert.equal(ui.element('btn-update-template').disabled, true)
  assert.equal(ui.element('template-select').value, '')
})

test('Enter on an existing name moves focus off the buttons; held Enter cannot confirm the overwrite', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [{ name: 'alpha', rules: [lowerRule()] }] })
  await flush()
  ui.element('new-rule-type').value = 'case'
  ui.app.addRule()
  ui.app.saveTemplate()
  assert.equal(ui.focusedId(), 'modal-input')
  ui.element('modal-input').value = 'alpha'
  ui.keydown('Enter')
  assert.equal(ui.element('modal-hint').textContent, '模板「alpha」已存在，是否覆盖？')
  assert.equal(ui.focusedId(), 'modal-content')

  ui.keydown('Enter', { repeat: true })
  ui.keydown('Enter')
  await flush()
  assert.equal(templateWrites(ui).length, 0)
  assert.equal(ui.element('modal-overlay').style.display, 'flex')

  ui.keydown('Escape')
  assert.equal(ui.element('modal-overlay').style.display, 'none')
  assert.equal(templateWrites(ui).length, 0)
})

test('Enter is left to a focused button so it does not submit twice', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [] })
  await flush()
  ui.element('new-rule-type').value = 'case'
  ui.app.addRule()
  ui.app.saveTemplate()
  ui.element('modal-input').value = 'zeta'
  ui.keydown('Enter', { targetId: 'modal-confirm-btn' })  // 真实浏览器里由按钮自己的点击处理
  await flush()
  assert.equal(templateWrites(ui).length, 0)
  assert.equal(ui.element('modal-overlay').style.display, 'flex')
})

test('Escape closes the update and delete confirmations', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [{ name: 'alpha', rules: [lowerRule()] }] })
  await flush()
  loadAt(ui, 0)
  for (const open of [() => ui.app.updateTemplate(), () => ui.app.deleteTemplate()]) {
    open()
    assert.equal(ui.element('modal-overlay').style.display, 'flex')
    assert.equal(ui.focusedId(), 'modal-content')
    ui.keydown('Enter')
    assert.equal(ui.element('modal-overlay').style.display, 'flex')
    ui.keydown('Escape')
    assert.equal(ui.element('modal-overlay').style.display, 'none')
  }
  await flush()
  assert.equal(templateWrites(ui).length, 0)
})

test('Enter or Escape that belongs to an IME composition does not touch the modal', async () => {
  const ui = openPlugin(DIR_CTX, { templates: [] })
  await flush()
  ui.element('new-rule-type').value = 'case'
  ui.app.addRule()
  ui.app.saveTemplate()
  ui.element('modal-input').value = 'SP'
  ui.keydown('Enter', { isComposing: true })      // Chrome/Firefox：组词中上屏
  ui.keydown('Enter', { keyCode: 229 })           // Safari：上屏那一下 isComposing 已是 false
  ui.keydown('Escape', { isComposing: true })     // 取消组词
  await flush()
  assert.equal(templateWrites(ui).length, 0)
  assert.equal(ui.element('modal-overlay').style.display, 'flex')

  ui.keydown('Enter')  // 组词结束后的真正回车照常提交
  await flush()
  assert.equal(templateWrites(ui).length, 1)
  assert.equal(templateWrites(ui)[0].body.name, 'SP')
})
