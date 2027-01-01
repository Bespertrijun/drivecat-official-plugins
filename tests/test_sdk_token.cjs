// 插件 SDK 令牌续期：host.token 更新令牌、401 时向宿主要新令牌重试一次、旧宿主不回复时超时。
// node --test tests/test_sdk_token.cjs
const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

const SDK = readFileSync(join(__dirname, '../plugins/_shared/sdk.js'), 'utf8')

function loadSdk({ timeoutMs } = {}) {
  const listeners = []
  const parentMessages = []
  const fetchCalls = []
  let respond = () => new Response('{}', { status: 200 })
  const parent = { postMessage: (msg) => parentMessages.push(msg) }
  const timers = []
  const win = {
    location: { origin: 'http://host' },
    parent,
    addEventListener: (type, fn) => { if (type === 'message') listeners.push(fn) },
  }
  const sandbox = {
    window: win,
    document: { documentElement: { style: { setProperty() {} }, setAttribute() {} } },
    fetch: (url, init) => {
      fetchCalls.push({ url, auth: init.headers.get('Authorization'), method: init.method, body: init.body })
      return Promise.resolve(respond(url, init))
    },
    Headers,
    Response,
    Promise,
    setTimeout: (fn, ms) => {
      const t = { fn, ms, cleared: false }
      timers.push(t)
      if (timeoutMs !== undefined) setTimeout(() => { if (!t.cleared) fn() }, timeoutMs)
      return t
    },
    clearTimeout: (t) => { if (t) t.cleared = true },
  }
  vm.runInNewContext(SDK, sandbox)
  const DriveCat = win.DriveCat
  const deliver = (data, source = parent) => listeners.forEach((fn) => fn({ data, source }))
  const host = (type, payload, source) => deliver({ protocol: 'drivecat.plugin.v1', type, payload }, source)
  return {
    DriveCat, host, parentMessages, fetchCalls, timers,
    setRespond: (fn) => { respond = fn },
    init: (token) => host('host.init', { token, context: { plugin_id: 'p1' } }),
  }
}

const tick = () => new Promise((r) => setImmediate(r))

test('host.token 替换令牌，后续请求用新令牌', async () => {
  const s = loadSdk()
  s.init('T0')
  assert.equal(s.DriveCat.getToken(), 'T0')
  s.host('host.token', { token: 'T1', expires_in: 1800 })
  assert.equal(s.DriveCat.getToken(), 'T1')
  await s.DriveCat.api('GET', '/x')
  assert.equal(s.fetchCalls[0].auth, 'Bearer T1')
  assert.equal(s.fetchCalls[0].url, 'http://host/api/plugins/p1/x')
})

test('不是父窗口发来的 host.token / host.init 不认', () => {
  const s = loadSdk()
  s.init('T0')
  s.host('host.token', { token: 'EVIL' }, { postMessage() {} })
  s.host('host.init', { token: 'EVIL2', context: {} }, { postMessage() {} })
  assert.equal(s.DriveCat.getToken(), 'T0')
})

test('api 遇到 401：向宿主要新令牌，拿到后重试一次成功', async () => {
  const s = loadSdk()
  s.init('T0')
  s.setRespond((url, init) => new Response('{"ok":1}', { status: init.headers.get('Authorization') === 'Bearer T1' ? 200 : 401 }))
  const pending = s.DriveCat.api('POST', '/do', { a: 1 })
  await tick()
  assert.deepEqual(s.parentMessages.map((m) => m.type), ['plugin.token.request'])
  s.host('host.token', { token: 'T1', expires_in: 1800 })
  assert.deepEqual(await pending, { ok: 1 })
  assert.deepEqual(s.fetchCalls.map((c) => c.auth), ['Bearer T0', 'Bearer T1'])
  assert.equal(s.fetchCalls[1].method, 'POST')
  assert.equal(s.fetchCalls[1].body, '{"a":1}')
})

test('并发多个 401 只向宿主要一次令牌', async () => {
  const s = loadSdk()
  s.init('T0')
  s.setRespond((url, init) => new Response('{}', { status: init.headers.get('Authorization') === 'Bearer T1' ? 200 : 401 }))
  const all = Promise.all([s.DriveCat.api('GET', '/a'), s.DriveCat.api('GET', '/b'), s.DriveCat.api('GET', '/c')])
  await tick()
  assert.equal(s.parentMessages.filter((m) => m.type === 'plugin.token.request').length, 1)
  s.host('host.token', { token: 'T1' })
  await all
  assert.equal(s.fetchCalls.filter((c) => c.auth === 'Bearer T1').length, 3)
})

test('宿主回复拿不到令牌：api 以 401 报错，不再重试', async () => {
  const s = loadSdk()
  s.init('T0')
  s.setRespond(() => new Response('{}', { status: 401 }))
  const pending = s.DriveCat.api('GET', '/x')
  await tick()
  s.host('host.token', { token: null, error: 'unauthorized' })
  await assert.rejects(pending, /API 401/)
  assert.equal(s.fetchCalls.length, 1)
})

test('旧版宿主不回复：超时后 401 原样返回', async () => {
  const s = loadSdk({ timeoutMs: 5 })
  s.init('T0')
  s.setRespond(() => new Response('{}', { status: 401 }))
  const resp = await s.DriveCat.fetch('/x')
  assert.equal(resp.status, 401)
  await assert.rejects(s.DriveCat.refreshToken(), /登录已过期/)
})

test('DriveCat.fetch 保留调用方的请求头和参数', async () => {
  const s = loadSdk()
  s.init('T0')
  let seen
  s.setRespond((url, init) => { seen = init; return new Response('ok', { status: 200 }) })
  const resp = await s.DriveCat.fetch('/stream', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-A': '1' }, body: '{}' })
  assert.equal(await resp.text(), 'ok')
  assert.equal(seen.method, 'POST')
  assert.equal(seen.headers.get('X-A'), '1')
  assert.equal(seen.headers.get('Content-Type'), 'application/json')
  assert.equal(seen.headers.get('Authorization'), 'Bearer T0')
})

test('宿主主动推送的 host.token 在没有挂起请求时也生效', () => {
  const s = loadSdk()
  s.init('T0')
  s.host('host.token', { token: null, error: 'unauthorized' })  // 没有挂起请求：忽略
  assert.equal(s.DriveCat.getToken(), 'T0')
  s.host('host.token', { token: 'T2' })
  assert.equal(s.DriveCat.getToken(), 'T2')
})

test('host.theme 与同源父窗口 data-theme 切换实时同步 CSS 变量', () => {
  const listeners = []
  const childProps = {}
  const childAttrs = {}
  let parentTheme = 'dark'
  const parentStyles = {
    dark: {
      '--dc-bg-base': '#0f0f1a',
      '--dc-bg-card': '#1a1a2e',
      '--dc-bg-elevated': '#232340',
      '--dc-bg-input': '#16162b',
      '--dc-text-primary': '#f1f1f4',
    },
    light: {
      '--dc-bg-base': '#f5f5f9',
      '--dc-bg-card': '#ffffff',
      '--dc-bg-elevated': '#f0f0f5',
      '--dc-bg-input': '#f8f8fb',
      '--dc-text-primary': '#1a1a2e',
    },
  }
  let observerCb = null
  let observerCount = 0
  class FakeMutationObserver {
    constructor(cb) { observerCb = cb; observerCount++ }
    observe() {}
    disconnect() { observerCb = null }
  }
  const winListeners = {}
  const parentRoot = { getAttribute: (k) => (k === 'data-theme' ? parentTheme : null) }
  const parent = {
    postMessage() {},
    document: { documentElement: parentRoot },
    getComputedStyle: () => ({ getPropertyValue: (k) => parentStyles[parentTheme][k] || '' }),
  }
  const win = {
    location: { origin: 'http://host' },
    parent,
    MutationObserver: FakeMutationObserver,
    addEventListener: (type, fn) => {
      if (type === 'message') listeners.push(fn)
      ;(winListeners[type] = winListeners[type] || []).push(fn)
    },
  }
  vm.runInNewContext(SDK, {
    window: win,
    document: {
      documentElement: {
        getAttribute: (k) => childAttrs[k] || null,
        style: {
          getPropertyValue: (k) => childProps[k] || '',
          setProperty: (k, v) => { childProps[k] = v },
        },
        setAttribute: (k, v) => { childAttrs[k] = v },
      },
    },
    fetch: () => Promise.resolve(new Response('{}')),
    Headers, Response, Promise,
    setTimeout: () => ({}), clearTimeout: () => {},
  })

  // 加载时立即同步父窗口深色主题（含 --dc-bg-surface 回退到 --dc-bg-base）
  assert.equal(childAttrs['data-theme'], 'dark')
  assert.equal(childProps['--dc-bg-card'], '#1a1a2e')
  assert.equal(childProps['--dc-bg-input'], '#16162b')
  assert.equal(childProps['--dc-bg-surface'], '#0f0f1a')

  // 即使旧版宿主 host.init 错传 theme: 'light'，仍以父窗口真实 data-theme 为准；非 --dc-* 属性会被忽略
  listeners.forEach((fn) => fn({
    source: parent,
    data: { protocol: 'drivecat.plugin.v1', type: 'host.init', payload: { token: 'T0', theme: 'light', cssVars: { '--dc-bg-card': '#1a1a2e', display: 'none' }, context: {} } },
  }))
  assert.equal(childAttrs['data-theme'], 'dark')
  assert.equal(childProps.display, undefined)

  // 父窗口切换为浅色时，MutationObserver 实时同步到 iframe
  parentTheme = 'light'
  observerCb()
  assert.equal(childAttrs['data-theme'], 'light')
  assert.equal(childProps['--dc-bg-card'], '#ffffff')
  assert.equal(childProps['--dc-bg-input'], '#f8f8fb')
  assert.equal(childProps['--dc-bg-surface'], '#f5f5f9')
  assert.equal(childProps['--dc-text-primary'], '#1a1a2e')

  // 也支持宿主主动推送 host.theme
  parentTheme = 'dark'
  listeners.forEach((fn) => fn({
    source: parent,
    data: { protocol: 'drivecat.plugin.v1', type: 'host.theme', payload: { theme: 'dark', cssVars: { '--dc-primary': '#6366f1' } } },
  }))
  assert.equal(childAttrs['data-theme'], 'dark')
  assert.equal(childProps['--dc-primary'], '#6366f1')
  assert.equal(childProps['--dc-bg-card'], '#1a1a2e')

  // pagehide 断开监听后，pageshow（BFCache 恢复）重新同步并恢复监听
  winListeners.pagehide.forEach((fn) => fn())
  assert.equal(observerCb, null)
  parentTheme = 'light'
  winListeners.pageshow.forEach((fn) => fn())
  assert.equal(childAttrs['data-theme'], 'light')
  assert.ok(observerCb)
  assert.equal(observerCount, 2)
})
