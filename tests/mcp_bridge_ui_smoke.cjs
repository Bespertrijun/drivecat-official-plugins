// Real Chromium smoke test for the MCP 桥接 admin page, using Node's built-in CDP WebSocket; no added dependencies.
// CHROME_BIN=/path/to/chrome node tests/mcp_bridge_ui_smoke.cjs
const assert = require('node:assert/strict')
const { spawn } = require('node:child_process')
const { createServer } = require('node:http')
const { readFileSync, writeFileSync, mkdtempSync, rmSync, existsSync } = require('node:fs')
const { tmpdir, homedir } = require('node:os')
const { join, resolve } = require('node:path')

const root = resolve(__dirname, '..')
const chromePath = process.env.CHROME_BIN || join(homedir(), '.cache/ms-playwright/chromium-1228/chrome-linux64/chrome')
assert(existsSync(chromePath), 'Set CHROME_BIN to an installed Chromium executable')
const profile = mkdtempSync(join(tmpdir(), 'mcp-bridge-ui-'))
const PID = 'mcp-test'
const XSS = '<img src=x onerror=window.__xss=1>'
let chrome, socket, seq = 0
const pending = new Map(), calls = [], errors = []
const SECRET = 'dcb_' + 'S'.repeat(43)
const state = {
  plugin_id: PID, plugin_version: '0.1.0', bridge_path: `/api/plugins/${PID}/v1`, public_routes: true, public_error: null,
  host_api_version: 3, missing_capabilities: ['scheduler.jobs'], events_available: true, events_error: null,
  keys: [{ id: 'k1', name: XSS, prefix: 'dcb_abcdef',
    tiers: { read: true, organize: false, control: false, delete: false, plugin_read: false, plugin_control: false },
    events: true, enabled: true, created_at: '2026-12-12T08:00:00+00:00', last_used_at: null }],
  tiers: ['read', 'organize', 'control', 'delete', 'plugin_read', 'plugin_control'],
  settings: { events: { on_error: true, after_sync: true, after_folder_transfer: true, on_startup: true, after_upload: false,
    after_transfer: false, on_shutdown: false } },
  event_options: [['on_error', '错误'], ['after_sync', '同步完成'], ['after_folder_transfer', '文件夹转存完成'], ['on_startup', 'DriveCat 启动（只记录）'],
    ['after_upload', '上传完成'], ['after_transfer', '转存完成'], ['on_shutdown', '关闭'], ['plugin_event', '其他插件上报的事件']]
    .map(([name, label]) => ({ name, label, default: true, supported: name !== 'plugin_event' })),
  subscribed: ['after_folder_transfer', 'after_sync', 'on_error', 'on_startup'],
  tools: [
    { name: 'list_dir', title: '列目录', tier: 'read', description: 'd', supported: true, destructive: false },
    { name: 'job_action', title: '控制定时任务', tier: 'control', description: 'd', supported: false, destructive: false },
    { name: 'delete_items', title: '删除文件', tier: 'delete', description: 'd', supported: true, destructive: false },
    { name: 'call_plugin_api', title: '调用插件写接口', tier: 'plugin_control', description: 'd', supported: true, destructive: true },
    { name: 'confirm_action', title: '确认高风险操作', tier: 'confirm', description: 'd', supported: true, destructive: true },
  ],
}
const events = [{ id: 7, name: 'on_error', ts: '2026-12-12T08:00:00+00:00', kind: 'sync_run', wake: true, ai_related: true,
  ai_note: 'AI 触发了同步', summary: '同步「' + XSS + '」本轮结束：1 个文件失败', data: {} },
{ id: 8, name: 'plugin_event', ts: '2026-12-12T08:02:00+00:00', kind: 'plugin:a1b2c3d4e5f60718:no_resource', wake: true,
  ai_related: false, ai_note: null, summary: '[下载器] 没有资源', data: {} }]
const audit = [{ ts: '2026-12-12T08:00:00+00:00', key_name: 'Paseo', key_prefix: 'dcb_abcdef', tool: 'delete_items',
  args: '{"file_ids":["f1"]}', ok: true, error: null, note: 'needs_confirmation', ms: 12 },
{ ts: '2026-12-12T08:01:00+00:00', key_name: 'Paseo', key_prefix: 'dcb_abcdef', tool: 'call_plugin_api',
  args: '{"method":"PUT","path":"/config","body_fields":["url"]}', ok: true, error: null, note: 'HTTP 200', ms: 30 }]

const server = createServer(async (req, res) => {
  try {
    const url = new URL(req.url, 'http://local')
    const path = url.pathname
    const files = { '/ui/index.html': 'plugins/mcp-bridge/ui/index.html', '/ui/app.js': 'plugins/mcp-bridge/ui/app.js',
      '/ui/style.css': 'plugins/mcp-bridge/ui/style.css', '/_shared/sdk.js': 'plugins/_shared/sdk.js' }
    if (files[path]) {
      res.setHeader('Content-Type', path.endsWith('.js') ? 'text/javascript' : path.endsWith('.css') ? 'text/css' : 'text/html')
      res.end(readFileSync(join(root, files[path]))); return
    }
    if (path === '/favicon.ico') { res.writeHead(204); res.end(); return }
    let body = ''
    for await (const part of req) body += part
    body = body ? JSON.parse(body) : null
    calls.push({ path, method: req.method, query: url.search, body })
    assert.equal(req.headers.authorization, 'Bearer host-session')
    const route = path.replace(`/api/plugins/${PID}/admin`, '')
    let result
    if (route === '/state') result = state
    else if (route === '/keys' && req.method === 'POST') {
      const key = { id: 'k2', name: body.name || '未命名', prefix: SECRET.slice(0, 10),
        tiers: { read: false, organize: false, control: false, delete: false, plugin_read: false, plugin_control: false, ...body.tiers },
        events: body.events,
        enabled: true, created_at: '2026-12-12T09:00:00+00:00', last_used_at: null }
      state.keys.push(key)
      result = { key, secret: SECRET }
    } else if (route.startsWith('/keys/') && req.method === 'PUT') {
      const key = state.keys.find(k => k.id === route.slice(6))
      if (body.tiers) Object.assign(key.tiers, body.tiers)
      for (const f of ['name', 'events', 'enabled']) if (body[f] !== undefined) key[f] = body[f]
      result = { key }
    } else if (route.startsWith('/keys/') && req.method === 'DELETE') {
      state.keys = state.keys.filter(k => k.id !== route.slice(6)); result = { ok: true }
    } else if (route === '/settings') {
      Object.assign(state.settings.events, body.events)
      state.subscribed = Object.keys(state.settings.events).filter(k => state.settings.events[k]).sort()
      result = { ...state, problems: [] }
    } else if (route === '/events') result = { events }
    else if (route === '/audit') result = { entries: audit }
    else { res.writeHead(404); res.end(); return }
    res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify(result))
  } catch (error) { errors.push(String(error)); res.writeHead(500); res.end() }
})

function command(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq
    const timer = setTimeout(() => { pending.delete(id); reject(new Error('CDP timeout: ' + method)) }, 10000)
    pending.set(id, { resolve, reject, timer }); socket.send(JSON.stringify({ id, method, params }))
  })
}
async function evaluate(expression) {
  const data = await command('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })
  if (data.exceptionDetails) throw new Error(JSON.stringify(data.exceptionDetails))
  return data.result.value
}
async function until(expression) {
  return evaluate(`(async () => { const end = Date.now() + 5000; while (!(${expression})) { if (Date.now() > end) throw Error('UI wait timed out: ' + ${JSON.stringify(expression)}); await new Promise(r => setTimeout(r, 30)); } return true; })()`)
}

;(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  chrome = spawn(chromePath, ['--headless', '--no-sandbox', '--disable-dev-shm-usage', '--remote-debugging-port=0',
    '--user-data-dir=' + profile, 'about:blank'], { stdio: ['ignore', 'ignore', 'pipe'], detached: true })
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
  await command('Emulation.setDeviceMetricsOverride', { width: 1040, height: 1500, deviceScaleFactor: 1, mobile: false })
  await command('Page.addScriptToEvaluateOnNewDocument', { source: `window.__confirms = []; window.__answer = true; window.confirm = text => { window.__confirms.push(text); return window.__answer }; window.__toasts = []; window.addEventListener('message', e => { if (e.data && e.data.type === 'plugin.toast') window.__toasts.push(e.data.payload) }); window.addEventListener('DOMContentLoaded', () => window.postMessage({ protocol: 'drivecat.plugin.v1', type: 'host.init', payload: { token: 'host-session', context: { plugin_id: '${PID}' }, theme: 'light', cssVars: { '--dc-primary': '#123456' } } }, '*'));` })
  const base = 'http://127.0.0.1:' + server.address().port
  await command('Page.navigate', { url: base + '/ui/index.html' })
  await until(`document.querySelectorAll('#key-list .key-item').length === 1 && document.querySelectorAll('#audit-list .log-row').length === 2`)

  // 连接地址、能力警告、XSS 文本渲染
  assert.equal(await evaluate(`document.getElementById('mcp-url').value`), base + `/api/plugins/${PID}/v1/mcp`)
  assert.match(await evaluate(`document.getElementById('warnings').textContent`), /scheduler\.jobs/)
  assert.equal(await evaluate(`document.querySelectorAll('img').length`), 0)
  assert.equal(await evaluate(`window.__xss === undefined`), true)
  assert.match(await evaluate(`document.querySelector('#key-list .key-name').textContent`), /<img/)
  assert.match(await evaluate(`document.getElementById('recent-events').textContent`), /唤醒[\s\S]*AI 发起/)
  assert.match(await evaluate(`document.getElementById('audit-list').textContent`), /待确认[\s\S]*成功HTTP 200/)
  assert.equal(calls.find(c => c.path.endsWith('/admin/audit')).query, '?limit=300')  // 页面上写的是最近 300 次
  assert.match(await evaluate(`document.getElementById('ex-paseo-install').textContent`), /paseo plugin add git:Bespertrijun\/paseo-drivecat/)
  assert.match(await evaluate(`document.getElementById('ex-claude').textContent`), /<你的密钥>/)
  assert.match(await evaluate(`document.getElementById('tool-list').textContent`), /高风险，立即执行[\s\S]*需人工批准/)
  assert.match(await evaluate(`document.getElementById('tool-list').textContent`), /当前 DriveCat 不支持/)
  // 新建密钥默认只勾只读；高风险档红色
  const newTiers = () => evaluate(`Array.from(document.querySelectorAll('#new-key-tiers input')).map(i => i.checked)`)
  const onlyRead = [true, false, false, false, false, false]
  assert.deepEqual(await newTiers(), onlyRead)
  assert.deepEqual(await evaluate(`Array.from(document.querySelectorAll('#new-key-tiers .danger input')).map(i => i.dataset.tier)`), ['delete', 'plugin_control'])
  // 「控制插件」：勾选时确认一次并带上「查看插件」，拒绝则都不勾；取消「查看插件」时一起取消
  const clickNewTier = tier => evaluate(`document.querySelector('#new-key-tiers input[data-tier=${tier}]').click()`)
  await evaluate(`window.__answer = false`)
  await clickNewTier('plugin_control')
  assert.deepEqual(await newTiers(), onlyRead)
  await evaluate(`window.__answer = true`)
  await clickNewTier('plugin_control')
  assert.deepEqual(await newTiers(), [true, false, false, false, true, true])
  assert.equal(await evaluate(`window.__confirms.length === 2 && window.__confirms.every(t => t.includes('没有二次确认'))`), true)
  await clickNewTier('plugin_read')
  assert.deepEqual(await newTiers(), onlyRead)
  await clickNewTier('plugin_read')
  assert.deepEqual(await newTiers(), [true, false, false, false, true, false])
  assert.equal(await evaluate(`window.__confirms.length`), 2)
  await evaluate(`document.getElementById('new-key-name').value = 'Paseo 常驻'; document.querySelector('#new-key-tiers input[data-tier=control]').checked = true; document.querySelector('#new-key-tiers input[data-tier=delete]').checked = true; document.getElementById('btn-create-key').click()`)
  await until(`!document.getElementById('secret-box').hidden`)
  const created = calls.find(c => c.path.endsWith('/admin/keys') && c.method === 'POST').body
  assert.deepEqual(created, { name: 'Paseo 常驻', events: true,
    tiers: { read: true, organize: false, control: true, delete: true, plugin_read: true, plugin_control: false } })
  assert.equal(await evaluate(`document.getElementById('secret-value').value`), SECRET)
  for (const id of ['ex-paseo', 'ex-claude', 'ex-json', 'ex-curl']) {
    assert.ok((await evaluate(`document.getElementById('${id}').textContent`)).includes(SECRET), id)
  }
  assert.ok((await evaluate(`document.getElementById('ex-json').textContent`)).includes('"type": "http"'))
  assert.equal(await evaluate(`document.querySelectorAll('#key-list .key-item').length`), 2)
  assert.deepEqual(await newTiers(), onlyRead)
  await evaluate(`document.getElementById('btn-hide-secret').click()`)
  await until(`document.getElementById('secret-box').hidden && document.getElementById('ex-curl').textContent.includes('<你的密钥>')`)
  assert.equal(await evaluate(`document.getElementById('secret-value').value`), '')
  // 改已有密钥的权限：先本地草稿，不立即发请求，点「保存」后统一提交
  const puts = () => calls.filter(c => c.path.endsWith('/keys/k1') && c.method === 'PUT').map(c => c.body)
  const k1Selector = '#key-list .key-item[data-key-id="k1"]'
  const k1Save = `${k1Selector} button[data-action="save"]`
  const k1Reset = `${k1Selector} button[data-action="reset"]`
  const k1Tiers = `Array.from(document.querySelectorAll('${k1Selector} input[data-tier^=plugin]')).map(i => i.checked).join()`

  assert.equal(await evaluate(`document.querySelector('${k1Save}').disabled`), true)
  assert.equal(await evaluate(`document.querySelector('${k1Reset}').hidden`), true)

  // 勾选「整理文件」不会立刻 PUT，而是高亮未保存并启用保存按钮
  await evaluate(`{ const i = document.querySelector('${k1Selector} input[data-tier=organize]'); i.focus(); i.click() }`)
  assert.equal(puts().length, 0)
  assert.equal(await evaluate(`document.activeElement.matches('${k1Selector} input[data-tier=organize]')`), true)
  assert.equal(await evaluate(`document.querySelector('${k1Selector}').classList.contains('dirty')`), true)
  assert.equal(await evaluate(`document.querySelector('${k1Save}').disabled`), false)
  assert.equal(await evaluate(`document.querySelector('${k1Reset}').hidden`), false)

  // 「控制插件」本地联动「查看插件」；取消「查看插件」同步取消「控制插件」；点击「还原」恢复初始状态
  await evaluate(`document.querySelector('${k1Selector} input[data-tier=plugin_control]').click()`)
  assert.equal(await evaluate(k1Tiers), 'true,true')
  assert.equal(puts().length, 0)
  await evaluate(`document.querySelector('${k1Reset}').click()`)
  assert.equal(await evaluate(k1Tiers), 'false,false')
  assert.equal(await evaluate(`document.querySelector('${k1Selector} input[data-tier=organize]').checked`), false)
  assert.equal(await evaluate(`document.querySelector('${k1Save}').disabled`), true)

  // 多项一起修改（整理 + 控制插件 + 关闭事件流），点「保存」触发高风险确认；拒绝时不发请求
  await evaluate(`document.querySelector('${k1Selector} input[data-tier=organize]').click(); document.querySelector('${k1Selector} input[data-tier=plugin_control]').click(); document.querySelector('${k1Selector} input[data-field=events]').click()`)
  assert.equal(await evaluate(k1Tiers), 'true,true')
  await evaluate(`window.__answer = false; document.querySelector('${k1Save}').click()`)
  assert.equal(puts().length, 0)
  assert.equal(await evaluate(`document.querySelector('${k1Selector}').classList.contains('dirty')`), true)

  // 确认后一次 PUT 只提交发生变化的最小 diff，不发送未修改字段
  await evaluate(`window.__answer = true; document.querySelector('${k1Save}').click()`)
  await until(`window.__toasts.some(t => t.type === 'success') && !document.querySelector('${k1Selector}').classList.contains('dirty')`)
  assert.deepEqual(puts(), [{
    tiers: { organize: true, plugin_read: true, plugin_control: true },
    events: false,
  }])
  assert.equal(await evaluate(`document.querySelector('${k1Selector}').classList.contains('dirty')`), false)

  // 取消「查看插件」联动取消「控制插件」并保存（仅提交变更的两个插件档）
  await evaluate(`document.querySelector('${k1Selector} input[data-tier=plugin_read]').click()`)
  assert.equal(await evaluate(k1Tiers), 'false,false')
  await evaluate(`document.querySelector('${k1Save}').click()`)
  await until(`!document.querySelector('${k1Selector}').classList.contains('dirty')`)
  assert.deepEqual(puts()[1], {
    tiers: { plugin_read: false, plugin_control: false },
  })

  // 并发撤销回归：服务端已被另一标签页撤销 organize，本页只勾 control 点保存，绝不能把 organize 重新写回 true
  state.keys[0].tiers.organize = false
  await evaluate(`document.querySelector('${k1Selector} input[data-tier=control]').click()`)
  await evaluate(`document.querySelector('${k1Save}').click()`)
  await until(`!document.querySelector('${k1Selector}').classList.contains('dirty')`)
  assert.deepEqual(puts()[2], { tiers: { control: true } })
  assert.equal(state.keys[0].tiers.organize, false)
  assert.equal(state.keys[0].tiers.control, true)
  assert.equal(await evaluate(`document.querySelector('${k1Selector} input[data-tier=organize]').checked`), false)

  // 未保存草稿在点击「停用」后依然保留
  await evaluate(`document.querySelector('${k1Selector} input[data-tier=organize]').click()`)
  assert.equal(await evaluate(`document.querySelector('${k1Save}').disabled`), false)
  await evaluate(`document.querySelector('${k1Selector} button[data-action="toggle"]').click()`)
  await until(`document.querySelector('${k1Selector}').classList.contains('disabled')`)
  assert.equal(await evaluate(`document.querySelector('${k1Selector} input[data-tier=organize]').checked`), true)
  assert.equal(await evaluate(`document.querySelector('${k1Save}').disabled`), false)
  await evaluate(`document.querySelector('${k1Reset}').click()`)

  // 事件开关；当前宿主没有的事件不能勾
  assert.equal(await evaluate(`document.querySelector('#event-toggles input[data-event=plugin_event]').disabled`), true)
  assert.match(await evaluate(`document.querySelector('#event-toggles input[data-event=plugin_event]').closest('label').textContent`), /不支持/)
  state.keys.push({ ...state.keys[1], id: 'k3', name: '另一个页面新建的' })
  await evaluate(`document.querySelector('#event-toggles input[data-event=on_error]').checked = false; document.querySelector('#event-toggles input[data-event=after_upload]').checked = true; document.getElementById('btn-save-events').click()`)
  await until(`document.getElementById('event-status').textContent === '已保存'`)
  const saved = calls.find(c => c.path.endsWith('/admin/settings')).body.events
  assert.equal(saved.on_error, false)
  assert.equal(saved.after_upload, true)
  assert.equal(await evaluate(`document.querySelectorAll('#key-list .key-item').length`), 3)  // 取回的是最新状态，密钥列表也跟着更新
  // 保存开关之后再修改已有密钥并保存，显示的仍是服务器上的状态
  await evaluate(`document.querySelector('${k1Selector} input[data-tier=plugin_control]').click()`)
  await evaluate(`document.querySelector('${k1Save}').click()`)
  await until(`!document.querySelector('${k1Selector}').classList.contains('dirty')`)
  assert.equal(state.keys[0].tiers.plugin_control, true)

  // 日间 / 黑夜模式 CSS 变量切换校验（无残留白底）
  const readThemeColors = () => evaluate(`(() => {
    const pick = sel => {
      const n = document.querySelector(sel)
      const s = getComputedStyle(n)
      return { bg: s.backgroundColor, color: s.color }
    }
    return {
      theme: document.documentElement.getAttribute('data-theme'),
      card: pick('.card'),
      head: pick('.card-head'),
      keyItem: pick('.key-item'),
      input: pick('#new-key-name'),
      readonlyInput: pick('#mcp-url'),
      pre: pick('#ex-curl'),
    }
  })()`)
  await evaluate(`window.postMessage({ protocol: 'drivecat.plugin.v1', type: 'host.theme', payload: {
    theme: 'light',
    cssVars: {
      '--dc-bg-base': '#f5f5f9', '--dc-bg-card': '#ffffff', '--dc-bg-elevated': '#f0f0f5',
      '--dc-bg-input': '#f8f8fb', '--dc-text-primary': '#1a1a2e', '--dc-border': 'rgba(0, 0, 0, 0.08)'
    }
  } }, '*')`)
  await until(`document.documentElement.getAttribute('data-theme') === 'light' && getComputedStyle(document.querySelector('.card')).backgroundColor === 'rgb(255, 255, 255)'`)
  const lightColors = await readThemeColors()
  // 浅色模式下输入框 focus 边框应显示 --dc-primary，不被浅色规则覆盖（等待 150ms transition 完成）
  await command('Emulation.setFocusEmulationEnabled', { enabled: true })
  await evaluate(`document.getElementById('new-key-name').focus()`)
  await until(`getComputedStyle(document.getElementById('new-key-name')).borderTopColor === 'rgb(18, 52, 86)'`)
  await evaluate(`document.getElementById('new-key-name').blur()`)
  await evaluate(`window.postMessage({ protocol: 'drivecat.plugin.v1', type: 'host.theme', payload: {
    theme: 'dark',
    cssVars: {
      '--dc-bg-base': '#0f0f1a', '--dc-bg-card': '#1a1a2e', '--dc-bg-elevated': '#232340',
      '--dc-bg-input': '#16162b', '--dc-text-primary': '#f1f1f4', '--dc-border': 'rgba(255, 255, 255, 0.08)'
    }
  } }, '*')`)
  await until(`document.documentElement.getAttribute('data-theme') === 'dark' && getComputedStyle(document.querySelector('.card')).backgroundColor === 'rgb(26, 26, 46)'`)
  const darkColors = await readThemeColors()
  assert.notEqual(lightColors.card.bg, darkColors.card.bg)
  assert.notEqual(lightColors.head.bg, darkColors.head.bg)
  assert.notEqual(lightColors.keyItem.bg, darkColors.keyItem.bg)
  assert.notEqual(lightColors.input.bg, darkColors.input.bg)
  assert.notEqual(lightColors.readonlyInput.bg, darkColors.readonlyInput.bg)
  assert.notEqual(lightColors.pre.bg, darkColors.pre.bg)
  assert.equal(darkColors.keyItem.bg, 'rgb(22, 22, 43)')
  assert.equal(darkColors.input.bg, 'rgb(22, 22, 43)')
  assert.equal(darkColors.card.color, 'rgb(241, 241, 244)')

  // 删除密钥
  await evaluate(`Array.from(document.querySelectorAll('#key-list .key-item')[1].querySelectorAll('button')).find(b => b.textContent === '删除').click()`)
  await until(`document.querySelectorAll('#key-list .key-item').length === 2`)
  if (process.env.MCP_BRIDGE_SCREENSHOT) {
    const shot = await command('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true })
    writeFileSync(process.env.MCP_BRIDGE_SCREENSHOT, Buffer.from(shot.data, 'base64'))
  }
  await command('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true })
  await evaluate(`document.documentElement.setAttribute('data-theme', 'dark'); document.documentElement.style.setProperty('--dc-bg-card','#15191f'); document.documentElement.style.setProperty('--dc-text-primary','#e6e6e6')`)
  assert.equal(await evaluate('document.documentElement.scrollWidth <= window.innerWidth'), true)
  assert.equal(await evaluate(`Array.from(document.querySelectorAll('.log-list')).every(l => l.scrollWidth <= l.clientWidth)`), true)
  assert.equal(await evaluate(`Array.from(document.querySelectorAll('.log-head .badge')).every(b => b.offsetHeight < 24)`), true)  // 没被挤成竖排
  assert.deepEqual(errors, [])
  console.log('PASS: Chromium SDK init, connection URL, capability warning, XSS-safe rendering, key create (one-time secret + examples), tier/enable/delete, plugin tier linking and risk confirmation, event toggles, mobile layout')
})().catch(async error => {
  console.error(error)
  if (socket && socket.readyState === 1) {
    console.error(await evaluate(`({url:location.href,ready:document.readyState,sdk:typeof DriveCat,keys:document.getElementById('key-list')?.textContent})`))
    console.error({ calls, errors })
  }
  process.exitCode = 1
}).finally(async () => {
  if (socket) socket.close()
  if (chrome) {
    // 整个进程组一起结束：只杀主进程时，渲染 / 崩溃上报等子进程还会往配置目录里写，删目录会偶发 ENOTEMPTY
    const exited = chrome.exitCode !== null ? Promise.resolve() : new Promise(resolve => chrome.once('exit', resolve))
    try { process.kill(-chrome.pid, 'SIGTERM') } catch { chrome.kill() }
    await exited
    try { process.kill(-chrome.pid, 'SIGKILL') } catch {}
  }
  await new Promise(resolve => server.close(resolve))
  for (let attempt = 0; ; attempt++) {
    try {
      rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
      break
    } catch (error) {
      if (attempt >= 10) { console.warn(`warning: could not remove ${profile}: ${error.message}`); break }
      await new Promise(resolve => setTimeout(resolve, 300))
    }
  }
})
