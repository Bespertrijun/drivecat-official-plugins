// 115 秒传插件 UI 冒烟测试：真实 Chromium（CDP，仅用 Node 内置模块）+ 假插件 API。
// CHROME_BIN=/path/to/chrome node tests/rapid_upload_ui_smoke.cjs
//
// 覆盖：主页四个 Tab（分享列表 / 暂停 / XSS 转义、接收：提取码 → 预览树勾选 → 选目录 → 建任务 → 进度、
// 设置读写）、右键分享页（多选上下文、未配 Relay 时就地配置、创建、导出旧分享码、完成关闭）、
// 右键导入页（目标目录来自右键、建任务、进度、完成关闭）、移动端宽度不溢出。
const assert = require('node:assert/strict')
const { spawn } = require('node:child_process')
const { createServer } = require('node:http')
const { readFileSync, mkdtempSync, rmSync, existsSync } = require('node:fs')
const { tmpdir, homedir } = require('node:os')
const { join, resolve } = require('node:path')

const root = resolve(__dirname, '..')
const chromePath = process.env.CHROME_BIN || join(homedir(), '.cache/ms-playwright/chromium-1228/chrome-linux64/chrome')
assert(existsSync(chromePath), 'Set CHROME_BIN to an installed Chromium executable')
const profile = mkdtempSync(join(tmpdir(), 'rapid-ui-'))
const PID = 'ru-test'
const XSS = '<img src=x onerror="window.__xss=1">'
let chrome, socket, seq = 0
const pending = new Map(), calls = [], errors = []

const state = {
  settings: { relay_url: 'https://relay.example.com', provider_max_pending: 20, min_range_bytes: 4096,
    item_ranges_per_hour: 8, receiver_concurrency: 1, receiver_interval_ms: 500 },
  shares: [{ share_id: 'aB3k9Xm2Qp7Z', title: 'Show ' + XSS, relay_url: 'https://relay.example.com',
    link: 'https://relay.example.com/s/aB3k9Xm2Qp7Z#k=AAECAwQFBgcICQoLDA0ODw',
    compact_code: 'dc115://aB3k9Xm2Qp7Z?r=https%3A%2F%2Frelay.example.com#AAECAwQFBgcICQoLDA0ODw',
    password: 'pw', has_pwd: true, drive_name: '115-A', file_count: 3, total_size: 450000, created_at: 1733500000,
    expire_at: null, state: 'active', online: true, max_challenges: 0, used_challenges: 4 }],
  tasks: [],
  taskPolls: 0,
}
const previewItems = [
  { id: '1', path: 'Show/Season 1/E01.mkv', size: 1000, has_preid: false },
  { id: '2', path: 'Show/Season 1/' + XSS, size: 2000, has_preid: false },
  { id: '3', path: 'movie.mkv', size: 3000, has_preid: false },
]

function route (method, path, body) {
  if (path === '/status') return { relay_url: state.settings.relay_url, connections: [{ connected: true }], active_shares: 1 }
  if (path === '/settings' && method === 'GET') return { settings: state.settings }
  if (path === '/settings' && method === 'PUT') { Object.assign(state.settings, body); return { settings: state.settings } }
  if (path === '/shares' && method === 'GET') return { shares: state.shares }
  if (/^\/shares\/\w+\/pause$/.test(path)) { state.shares[0].state = 'paused'; return state.shares[0] }
  if (path === '/shares' && method === 'POST') {
    return { ...state.shares[0], title: body.title || 'Show 等 2 项', password: body.password, skipped: [{ path: 'Show/x.mkv', reason: '缺少 SHA1' }] }
  }
  if (path === '/codes/export') return { text: '115://movie.mkv|3000|' + 'A'.repeat(40), count: 1, total_size: 3000, skipped: [] }
  if (path === '/drives') return { drives: [{ id: 2, name: '我的115', is_active: true }] }
  if (path.startsWith('/drives/2/browse')) {
    const parent = new URL('http://x' + path).searchParams.get('parent_id')
    return { items: parent === '0' ? [{ id: '50', name: 'Inbox', is_dir: true, size: 0 }] : [] }
  }
  if (path === '/receive/preview') {
    if (!body.password) return { kind: 'dc115', need_password: true, relay_host: 'relay.example.com', has_pwd: true }
    return { kind: 'dc115', title: '分享 ' + XSS, items: previewItems, empty_dirs: ['Show/Extras'], file_count: 3,
      total_size: 6000, need_password: false, share_id: 'aB3k9Xm2Qp7Z', relay_host: 'relay.example.com',
      has_pwd: true, online: true, expire_at: null }
  }
  if (path === '/receive/tasks' && method === 'POST') {
    const task = { id: 't1', kind: 'dc115', title: '分享', status: 'running', total: 2, total_size: 4000,
      counts: { pending: 2 }, target: { drive_name: '我的115', label: body.target_label }, relay_host: 'relay.example.com',
      created_at: 1733500000, current: [] }
    state.tasks = [task]
    return task
  }
  if (path === '/receive/tasks') return { tasks: state.tasks }
  if (path.startsWith('/receive/tasks/')) {
    state.taskPolls++
    const t = state.tasks[0]
    if (state.taskPolls > 1) { t.status = 'done'; t.counts = { success: 1, skipped: 1 } }
    return { ...t, items: [{ id: '1', path: 'Show/Season 1/E01.mkv', size: 1000, status: 'skipped', message: '已存在' }] }
  }
  return null
}

const server = createServer(async (req, res) => {
  try {
    const url = new URL(req.url, 'http://local')
    const path = url.pathname
    if (path.startsWith('/ui/') || path === '/_shared/sdk.js') {
      const file = path === '/_shared/sdk.js' ? 'plugins/_shared/sdk.js' : 'plugins/rapid-upload' + path
      const type = path.endsWith('.js') ? 'text/javascript' : path.endsWith('.css') ? 'text/css' : 'text/html'
      res.setHeader('Content-Type', type + '; charset=utf-8')
      res.end(readFileSync(join(root, file)))
      return
    }
    if (path === '/favicon.ico') { res.writeHead(204); res.end(); return }
    let raw = ''
    for await (const part of req) raw += part
    const body = raw ? JSON.parse(raw) : null
    const prefix = '/api/plugins/' + PID + '/rapid'
    assert(path.startsWith(prefix), 'unexpected path ' + path)
    assert.equal(req.headers.authorization, 'Bearer host-session')
    const sub = path.slice(prefix.length) + url.search
    calls.push({ method: req.method, path: sub, body })
    const result = route(req.method, sub, body)
    if (result === null) { res.writeHead(404); res.end('{}'); return }
    res.setHeader('Content-Type', 'application/json')
    res.end(JSON.stringify(result))
  } catch (error) { errors.push(String(error)); res.writeHead(500); res.end('{}') }
})

function command (method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('CDP timeout: ' + method)) }, 10000)
    pending.set(id, { resolve, reject, timer })
    socket.send(JSON.stringify({ id, method, params }))
  })
}
async function evaluate (expression) {
  const data = await command('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })
  if (data.exceptionDetails) throw new Error(JSON.stringify(data.exceptionDetails))
  return data.result.value
}
async function until (expression, what) {
  try {
    return await evaluate(`(async () => { const end = Date.now() + 6000; while (!(${expression})) { if (Date.now() > end) throw Error('wait'); await new Promise(r => setTimeout(r, 30)); } return true; })()`)
  } catch (e) { throw new Error('UI wait timed out: ' + (what || expression)) }
}
const click = sel => evaluate(`document.querySelector(${JSON.stringify(sel)}).click()`)
const setValue = (sel, value) => evaluate(`(() => { const el = document.querySelector(${JSON.stringify(sel)}); el.value = ${JSON.stringify(value)}; el.dispatchEvent(new Event('input', { bubbles: true })) })()`)
const text = sel => evaluate(`document.querySelector(${JSON.stringify(sel)}).textContent`)
async function shot (name) {
  if (!process.env.SHOTS) return
  const data = await command('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true })
  require('node:fs').writeFileSync(join(process.env.SHOTS, name + '.png'), Buffer.from(data.data, 'base64'))
}
const lastCall = (method, path) => calls.filter(c => c.method === method && c.path.startsWith(path)).pop()

const CONTEXTS = {
  '/ui/index.html': { plugin_id: PID },
  '/ui/share.html': { plugin_id: PID, drive_id: 1, drive_type: '115', parent_id: '0',
    selected_file: { id: '10', name: 'Show', is_dir: true },
    selected_files: [{ id: '10', name: 'Show', is_dir: true, parent_id: '0' }, { id: '11', name: 'a.mkv', is_dir: false, parent_id: '0' }] },
  '/ui/import.html': { plugin_id: PID, drive_id: 2, drive_type: '115', parent_id: '0', selected_file: { id: '99', name: 'Inbox', is_dir: true },
    selected_files: [{ id: '99', name: 'Inbox', is_dir: true }] },
}

async function open (page) {
  await command('Page.navigate', { url: 'http://127.0.0.1:' + server.address().port + page })
  await until(`window.__inited === true`, 'host.init on ' + page)
}

;(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  chrome = spawn(chromePath, ['--headless', '--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-port=0',
    '--user-data-dir=' + profile, 'about:blank'], { stdio: ['ignore', 'ignore', 'pipe'] })
  const endpoint = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Chromium startup timed out')), 10000)
    chrome.once('error', reject)
    chrome.stderr.on('data', chunk => {
      const match = chunk.toString().match(/DevTools listening on (ws:\/\/[^\s]+)/)
      if (match) { clearTimeout(timer); resolve(match[1]) }
    })
  })
  const origin = endpoint.replace(/^ws:/, 'http:').split('/devtools')[0]
  const pages = await (await fetch(origin + '/json/list')).json()
  socket = new WebSocket(pages.find(p => p.type === 'page').webSocketDebuggerUrl)
  await new Promise(resolve => socket.addEventListener('open', resolve, { once: true }))
  socket.addEventListener('message', ({ data }) => {
    const event = JSON.parse(data)
    if (event.id && pending.has(event.id)) {
      const request = pending.get(event.id); clearTimeout(request.timer); pending.delete(event.id)
      event.error ? request.reject(new Error(event.error.message)) : request.resolve(event.result)
    } else if (event.method === 'Runtime.exceptionThrown') errors.push(JSON.stringify(event.params))
  })
  await command('Runtime.enable')
  await command('Page.enable')
  await command('Emulation.setDeviceMetricsOverride', { width: 1000, height: 1400, deviceScaleFactor: 1, mobile: false })
  await command('Page.addScriptToEvaluateOnNewDocument', { source: `
    window.__msgs = []
    window.addEventListener('message', e => { if (e.data && e.data.type && e.data.type.startsWith('plugin.')) window.__msgs.push(e.data) })
    window.confirm = () => true
    const CONTEXTS = ${JSON.stringify(CONTEXTS)}
    window.addEventListener('DOMContentLoaded', () => {
      window.postMessage({ protocol: 'drivecat.plugin.v1', type: 'host.init', payload: { token: 'host-session',
        context: CONTEXTS[location.pathname], theme: 'light', cssVars: { '--dc-primary': '#123456' } } }, '*')
      setTimeout(() => { window.__inited = true }, 50)
    })` })

  // ── 主页 ──
  await open('/ui/index.html')
  await until(`document.querySelectorAll('#share-list [data-share]').length === 1`, 'share list')
  assert.equal(await evaluate(`document.querySelectorAll('#share-list img').length`), 0)
  assert.match(await text('#share-list .card-title'), /<img src=x/)
  assert.match(await text('#relay-status'), /已连接 Relay/)
  assert.equal(await evaluate(`getComputedStyle(document.documentElement).getPropertyValue('--dc-primary').trim()`), '#123456')
  await evaluate(`document.querySelector('#share-list [data-act=pause]').click()`)
  await until(`document.querySelector('#share-list [data-act=resume]')`, 'paused state')
  assert(lastCall('POST', '/shares/aB3k9Xm2Qp7Z/pause'))
  await shot('shares')

  await click('.tab[data-tab=receive]')
  await setValue('#receive-form .rf-text', 'https://relay.example.com/s/aB3k9Xm2Qp7Z#k=AAECAwQFBgcICQoLDA0ODw')
  await click('#receive-form .rf-parse')
  await until(`!document.querySelector('#receive-form .rf-pwd-row').classList.contains('hidden')`, 'password prompt')
  assert.match(await text('#receive-form .rf-msg'), /需要提取码/)
  await setValue('#receive-form .rf-pwd', 'pw')
  await click('#receive-form .rf-parse')
  await until(`!document.querySelector('#receive-form .rf-preview').classList.contains('hidden')`, 'preview')
  assert.equal(await evaluate(`document.querySelectorAll('#receive-form img').length`), 0)
  assert.match(await text('#receive-form .rf-meta'), /relay\.example\.com/)
  assert.match(await text('#receive-form .rf-count'), /已选 3 \/ 3/)
  await evaluate(`document.querySelector('#receive-form input[data-id="2"]').click()`)
  assert.match(await text('#receive-form .rf-count'), /已选 2 \/ 3/)
  assert.equal(await evaluate(`document.querySelector('#receive-form input[data-dir="Show"]').indeterminate`), true)
  await shot('preview')
  await until(`document.querySelector('#receive-form .dp-list .entry')`, 'dir picker')
  await evaluate(`document.querySelector('#receive-form .dp-list .entry').click()`)
  await until(`document.querySelector('#receive-form .dp-crumbs').textContent.includes('Inbox')`, 'enter dir')
  await click('#receive-form .rf-start')
  await until(`document.querySelector('#task-list [data-task="t1"]')`, 'task card')
  await shot('receive')
  const created = lastCall('POST', '/receive/tasks')
  assert.equal(created.body.password, 'pw')
  assert.equal(created.body.drive_id, 2)
  assert.equal(created.body.parent_id, '50')
  assert.equal(created.body.target_label, '/Inbox')
  assert.deepEqual(created.body.selected_item_ids, ['1', '3'])
  assert.deepEqual(created.body.selected_empty_dirs, ['Show/Extras'])

  // 清单里的目录名 / 文件 ID 来自不可信的分享方：__proto__、constructor 等不能弄坏目录树与勾选
  const proto = await evaluate(`(() => {
    const box = document.createElement('div'); document.body.appendChild(box)
    const t = RU.TreeSelect(box, [
      { id: '__proto__', path: '__proto__/constructor/a.mkv', size: 1 },
      { id: 'constructor', path: 'toString/hasOwnProperty', size: 2 },
      { id: 'valueOf', path: 'constructor', size: 4 },
    ], ['__proto__/empty', 'toString/x'])
    const out = { all: t.allSelected(), ids: t.selectedIds(), dirs: t.selectedEmptyDirs(), size: t.selectedSize(),
      dirBoxes: box.querySelectorAll('input[data-dir]').length, fileBoxes: box.querySelectorAll('input[data-id]').length,
      names: [...box.querySelectorAll('.name')].map(n => n.textContent) }
    box.querySelector('input[data-dir="__proto__"]').click()
    out.after = { ids: t.selectedIds(), dirs: t.selectedEmptyDirs(), size: t.selectedSize(),
      checked: box.querySelector('input[data-dir="__proto__"]').checked,
      file: box.querySelector('input[data-id="__proto__"]').checked }
    box.remove()
    return out
  })()`)
  assert.deepEqual(proto, {
    all: true, ids: ['__proto__', 'constructor', 'valueOf'], dirs: ['__proto__/empty', 'toString/x'], size: 7,
    dirBoxes: 5, fileBoxes: 3,
    names: ['__proto__', 'constructor', 'a.mkv', 'empty', 'toString', 'x', 'hasOwnProperty', 'constructor'],
    after: { ids: ['constructor', 'valueOf'], dirs: ['toString/x'], size: 6, checked: false, file: false },
  })

  await click('.tab[data-tab=settings]')
  await until(`document.querySelector('#set-relay').value === 'https://relay.example.com'`, 'settings load')
  await shot('settings')
  await setValue('#set-interval', '800')
  await click('#set-save')
  await until(`document.querySelector('#set-msg').textContent === '设置已保存'`, 'settings saved')
  assert.equal(lastCall('PUT', '/settings').body.receiver_interval_ms, 800)

  await click('.tab[data-tab=codes]')
  await until(`document.querySelector('#codes-export-picker .dp-list .entry')`, 'export picker')
  await evaluate(`document.querySelector('#codes-export-picker input[data-pick]').click()`)
  await click('#codes-export-btn')
  await until(`document.querySelector('#codes-export-text').value.startsWith('115://movie.mkv')`, 'export result')
  assert.deepEqual(lastCall('POST', '/codes/export').body.items, [{ id: '50', name: 'Inbox', is_dir: true }])

  await command('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true })
  assert.equal(await evaluate('document.documentElement.scrollWidth <= window.innerWidth'), true)
  await command('Emulation.setDeviceMetricsOverride', { width: 800, height: 900, deviceScaleFactor: 1, mobile: false })

  // ── 右键：创建分享 ──
  state.settings.relay_url = ''
  await open('/ui/share.html')
  await until(`document.querySelector('#sel-list').textContent.includes('已选 2 项')`, 'selection')
  await until(`!document.querySelector('#relay-setup').classList.contains('hidden')`, 'relay setup notice')
  await setValue('#relay-input', 'https://relay.example.com')
  await click('#relay-save')
  await until(`document.querySelector('#relay-setup').classList.contains('hidden')`, 'relay saved')
  await setValue('#password', 'secret1')
  await click('#export-codes')
  await until(`document.querySelector('#codes-text').value.includes('115://')`, 'codes export')
  await click('#create')
  await until(`!document.querySelector('#result').classList.contains('hidden')`, 'share result')
  const share = lastCall('POST', '/shares').body
  assert.deepEqual(share.items.map(i => [i.id, i.is_dir, i.parent_id]), [['10', true, '0'], ['11', false, '0']])
  assert.equal(share.password, 'secret1')
  assert.equal(share.ttl_seconds, 604800)
  assert.equal(share.drive_id, 1)
  assert.match(await evaluate(`document.querySelector('#res-link').value`), /\/s\/aB3k9Xm2Qp7Z#k=/)
  assert.match(await text('#res-skipped'), /缺少 SHA1/)
  await shot('share-result')
  assert.equal(await evaluate(`document.querySelectorAll('#app img').length`), 0)
  await click('#done')
  await until(`window.__msgs.some(m => m.type === 'plugin.close')`, 'share close')

  // ── 右键：导入到此目录 ──
  state.taskPolls = 0
  await open('/ui/import.html')
  await until(`document.querySelector('#target').textContent.includes('Inbox')`, 'import target')
  await setValue('#form .rf-text', 'dc115://aB3k9Xm2Qp7Z#AAECAwQFBgcICQoLDA0ODw')
  await setValue('#form .rf-pwd', 'pw')
  await click('#form .rf-parse')
  await until(`!document.querySelector('#form .rf-preview').classList.contains('hidden')`, 'import preview')
  await click('#form .rf-start')
  await until(`!document.querySelector('#progress').classList.contains('hidden')`, 'progress view')
  const imported = lastCall('POST', '/receive/tasks').body
  assert.equal(imported.parent_id, '99')
  assert.equal(imported.drive_id, 2)
  assert.equal(imported.selected_item_ids, undefined)   // 全选时不传子集
  await until(`document.querySelector('#close').textContent === '完成'`, 'task done')
  await shot('import-progress')
  assert.match(await text('#task'), /已完成/)
  await click('#close')
  await until(`window.__msgs.some(m => m.type === 'plugin.close')`, 'import close')

  assert.equal(await evaluate('window.__xss === undefined'), true)
  assert.deepEqual(errors, [])
  console.log('PASS: index tabs (shares/pause/XSS, receive password+tree+picker+task, settings, export), share page (multi-select, relay setup, create, codes, close), import page (fixed target, progress, close), mobile width')
})().catch(async error => {
  console.error(error)
  if (socket && socket.readyState === 1) {
    try { console.error(await evaluate(`({url: location.href, body: document.body.innerText.slice(0, 1500)})`)) } catch (_) {}
  }
  console.error({ calls: calls.slice(-10), errors })
  process.exitCode = 1
}).finally(async () => {
  if (socket) socket.close()
  if (chrome) {
    const exited = new Promise(resolve => chrome.once('exit', resolve))
    chrome.kill(); await exited
  }
  await new Promise(resolve => server.close(resolve))
  // Chromium 的子进程可能还在写 profile：清理失败不影响测试结论
  await new Promise(resolve => setTimeout(resolve, 300))
  try { rmSync(profile, { recursive: true, force: true, maxRetries: 10, retryDelay: 200 }) } catch (_) {}
})
