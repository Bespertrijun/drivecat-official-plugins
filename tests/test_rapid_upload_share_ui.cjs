const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

function makeElement(id) {
  const listeners = {}
  const classes = new Set()
  return {
    id,
    value: '',
    textContent: '',
    innerHTML: '',
    disabled: false,
    checked: false,
    classList: {
      toggle(name, on) {
        if (on === undefined) classes.has(name) ? classes.delete(name) : classes.add(name)
        else on ? classes.add(name) : classes.delete(name)
      },
      add(name) { classes.add(name) },
      remove(name) { classes.delete(name) },
      contains(name) { return classes.has(name) },
    },
    addEventListener(type, fn) {
      listeners[type] = listeners[type] || []
      listeners[type].push(fn)
    },
    click(event) {
      for (const fn of listeners.click || []) fn(event || { target: this })
    },
  }
}

function openShareUi(ctx, apiImpl) {
  const els = new Map()
  const $ = sel => {
    const id = sel.startsWith('#') ? sel.slice(1) : sel
    if (!els.has(id)) els.set(id, makeElement(id))
    return els.get(id)
  }
  const calls = []
  let onInitCb = null
  const sandbox = {
    document: { querySelectorAll() { return [] } },
    RU: {
      $,
      api(method, path, body) {
        calls.push({ method, path, body })
        return Promise.resolve(apiImpl(method, path, body))
      },
      setMsg(node, text) { if (node) node.textContent = text || '' },
      fmtSize(n) { return `${n} B` },
      fmtExpire() { return '7 天后过期' },
      esc(s) { return String(s == null ? '' : s) },
      randomPassword() { return 'abc123' },
      copyText() {},
    },
    DriveCat: {
      onInit(cb) { onInitCb = cb },
      toast() {},
      resize() {},
      close() {},
    },
  }
  vm.runInNewContext(readFileSync(join(__dirname, '../plugins/rapid-upload/ui/share.js'), 'utf8'), sandbox)
  onInitCb(ctx)
  return { $, calls }
}

const flush = () => new Promise(r => setImmediate(r))

test('share.js preserves numeric 0 and string "0" parent_id while normalizing empty/null to null', async () => {
  const ui = openShareUi(
    {
      drive_id: 1,
      drive_type: '115',
      parent_id: '999',
      selected_files: [
        { id: 'f0', name: 'root-num.mkv', is_dir: false, parent_id: 0 },
        { id: 'f1', name: 'root-str.mkv', is_dir: false, parent_id: '0' },
        { id: 'f2', name: 'sub.mkv', is_dir: false, parent_id: '200' },
        { id: 'f3', name: 'legacy-empty.mkv', is_dir: false, parent_id: '' },
        { id: 'f4', name: 'legacy-missing.mkv', is_dir: false },
      ],
    },
    (method, path) => {
      if (method === 'GET' && path === '/settings') return { settings: { relay_url: 'https://relay.example.com' } }
      if (method === 'POST' && path === '/codes/export') {
        return { text: '115://ok', count: 5, total_size: 100, skipped: [] }
      }
      return {}
    },
  )
  await flush()
  ui.$('#export-codes').click()
  await flush()
  const req = ui.calls.find(c => c.path === '/codes/export')
  assert.ok(req)
  assert.deepEqual(
    JSON.parse(JSON.stringify(req.body.items.map(i => [i.id, i.parent_id]))),
    [
      ['f0', '0'],
      ['f1', '0'],
      ['f2', '200'],
      ['f3', null],
      ['f4', null],
    ],
  )
})

test('share.js export-codes shows actual skip reasons instead of hardcoded missing-SHA1 wording', async () => {
  const ui = openShareUi(
    {
      drive_id: 1,
      drive_type: '115',
      parent_id: '0',
      selected_files: [{ id: 'd1', name: 'Movies', is_dir: true, parent_id: '0' }],
    },
    (method, path) => {
      if (method === 'GET' && path === '/settings') return { settings: { relay_url: 'https://relay.example.com' } }
      if (method === 'POST' && path === '/codes/export') {
        return {
          text: '115://ok.mkv|10|' + 'a'.repeat(40),
          count: 1,
          total_size: 10,
          skipped: [
            { path: 'a|b.mkv', reason: '文件名含 |' },
            { path: 'ghost.mkv', reason: '在所在目录中找不到，请刷新后重试' },
            { path: 'dup.mkv', reason: '同名冲突，已跳过' },
            { path: 'deep.mkv', reason: '目录超过 32 层，已跳过' },
          ],
        }
      }
      return {}
    },
  )
  await flush()
  ui.$('#export-codes').click()
  await flush()
  const info = ui.$('#codes-info').textContent
  assert.match(info, /1 条 · 10 B · 已跳过 4 项（a\|b\.mkv：文件名含 \|；ghost\.mkv：在所在目录中找不到，请刷新后重试；dup\.mkv：同名冲突，已跳过…）/)
  assert.doesNotMatch(info, /没有 SHA1/)
})

test('app.js standalone export-codes shows actual skip reasons instead of hardcoded missing-SHA1 wording', async () => {
  const els = new Map()
  const $ = sel => {
    const id = sel.startsWith('#') ? sel.slice(1) : sel
    if (!els.has(id)) els.set(id, makeElement(id))
    return els.get(id)
  }
  const sandbox = {
    window: {},
    document: { querySelectorAll() { return [] } },
    setTimeout() { return 0 },
    clearTimeout() {},
    RU: {
      $,
      $all() { return [] },
      api(method, path) {
        if (method === 'POST' && path === '/codes/export') {
          return Promise.resolve({
            text: '115://ok.mkv|20|' + 'b'.repeat(40),
            count: 1,
            total_size: 20,
            skipped: [{ path: 'a|b.mkv', reason: '文件名含 |' }],
          })
        }
        return Promise.resolve({ shares: [], settings: {} })
      },
      setMsg(node, text) { if (node) node.textContent = text || '' },
      fmtSize(n) { return `${n} B` },
      fmtExpire() { return '' },
      fmtTime() { return '' },
      esc(s) { return String(s == null ? '' : s) },
      copyText() {},
      DirPicker() {
        return {
          get() { return { drive_id: 1, parent_id: '0' } },
          picked() { return [{ id: 'd1', name: 'Movies', is_dir: true }] },
        }
      },
      ReceiveForm() {},
      TaskList() { return { refresh() {} } },
    },
    DriveCat: {
      onInit() {},
      toast() {},
      resize() {},
      close() {},
    },
  }
  vm.runInNewContext(readFileSync(join(__dirname, '../plugins/rapid-upload/ui/app.js'), 'utf8'), sandbox)
  $('#tabs').click({ target: { getAttribute(name) { return name === 'data-tab' ? 'codes' : null } } })
  $('#codes-export-btn').click()
  await flush()
  const info = $('#codes-export-info').textContent
  assert.equal(info, '1 条 · 20 B · 已跳过 1 项（a|b.mkv：文件名含 |）')
  assert.doesNotMatch(info, /没有 SHA1/)
})
