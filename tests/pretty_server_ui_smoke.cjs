// PrettyServer UI smoke test in real Chromium over CDP (Node built-ins only).
//
// 1. Start a fake media server and DevRT (see tests/test_pretty_server.py FakeMedia):
//      python tests/pretty_server_fake_media.py 9138 &
//      python devrt/server.py plugins/pretty-server --port 9137 &
// 2. CHROME_BIN=/path/to/chrome DEVRT=http://127.0.0.1:9137 MEDIA=http://127.0.0.1:9138 node tests/pretty_server_ui_smoke.cjs
//    (PYTHON: an interpreter with the plugin's dependencies, used to seed the 实时刷新 queue; default python3)
//
// Screenshots go to $SHOTS (default: a temp dir). The test uses the DevRT plugin data dir, so start
// DevRT with a clean devrt_data/<plugin_id> for repeatable results.
const assert = require('node:assert/strict')
const { spawn, execFileSync } = require('node:child_process')
const { mkdtempSync, writeFileSync, existsSync, rmSync } = require('node:fs')
const { tmpdir, homedir } = require('node:os')
const { join } = require('node:path')

const chromePath = process.env.CHROME_BIN || join(homedir(), '.cache/ms-playwright/chromium-1228/chrome-linux64/chrome')
const devrt = process.env.DEVRT || 'http://127.0.0.1:9137'
const media = process.env.MEDIA || 'http://127.0.0.1:9138'
const shots = process.env.SHOTS || mkdtempSync(join(tmpdir(), 'ps-shots-'))
assert(existsSync(chromePath), 'Set CHROME_BIN to an installed Chromium executable')

const profile = mkdtempSync(join(tmpdir(), 'ps-ui-'))
let chrome, socket, seq = 0
const pending = new Map()
const errors = []

function send (method, params = {}) {
  const id = ++seq
  socket.send(JSON.stringify({ id, method, params }))
  return new Promise((resolve, reject) => pending.set(id, { resolve, reject }))
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function evaluate (expression) {
  const result = await send('Runtime.evaluate', { expression: `(async () => { const d = document.querySelector('iframe').contentDocument; const w = document.querySelector('iframe').contentWindow; ${expression} })()`, awaitPromise: true, returnByValue: true })
  if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception ? result.exceptionDetails.exception.description : result.exceptionDetails.text)
  return result.result.value
}

async function waitFor (expression, label, timeout = 8000) {
  const end = Date.now() + timeout
  while (Date.now() < end) {
    try { if (await evaluate(`return !!(${expression})`)) return } catch (_) {}
    await sleep(100)
  }
  throw new Error('timeout waiting for ' + label)
}

async function shot (name, width = 1400, height = 1300) {
  await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: width < 600 })
  await sleep(300)
  const { data } = await send('Page.captureScreenshot', { format: 'png' })
  writeFileSync(join(shots, name + '.png'), Buffer.from(data, 'base64'))
}

// helpers evaluated inside the iframe
const H = `
  const $ = (s) => d.querySelector(s);
  const all = (s) => Array.from(d.querySelectorAll(s));
  const byText = (sel, text) => all(sel).find((e) => e.textContent.trim() === text);
  const setValue = (el, value) => { el.value = value; el.dispatchEvent(new w.Event('input', { bubbles: true })); el.dispatchEvent(new w.Event('change', { bubbles: true })) };
`

async function main () {
  chrome = spawn(chromePath, ['--headless=new', '--no-sandbox', '--disable-gpu', '--remote-debugging-port=0',
    '--user-data-dir=' + profile, 'about:blank'], { stdio: ['ignore', 'ignore', 'pipe'] })
  const wsUrl = await new Promise((resolve, reject) => {
    let buffer = ''
    chrome.stderr.on('data', (chunk) => {
      buffer += chunk
      const match = buffer.match(/DevTools listening on (ws:\/\/\S+)/)
      if (match) resolve(match[1])
    })
    setTimeout(() => reject(new Error('chrome did not start')), 10000)
  })
  const port = new URL(wsUrl).port
  const targets = await (await fetch(`http://127.0.0.1:${port}/json`)).json()
  socket = new WebSocket(targets.find((t) => t.type === 'page').webSocketDebuggerUrl)
  await new Promise((resolve) => socket.addEventListener('open', resolve))
  socket.addEventListener('message', (event) => {
    const msg = JSON.parse(event.data)
    if (msg.id && pending.has(msg.id)) {
      const p = pending.get(msg.id)
      pending.delete(msg.id)
      msg.error ? p.reject(new Error(msg.error.message)) : p.resolve(msg.result)
    } else if (msg.method === 'Runtime.exceptionThrown') {
      errors.push(msg.params.exceptionDetails.exception ? msg.params.exceptionDetails.exception.description : msg.params.exceptionDetails.text)
    } else if (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error') {
      errors.push(msg.params.args.map((a) => a.value || a.description).join(' '))
    }
  })
  await send('Runtime.enable')
  await send('Page.enable')
  await send('Page.navigate', { url: devrt + '/' })
  await waitFor(`d && d.querySelector('#overview .chip')`, 'overview')

  // ── plugin token renewal: requests go through DriveCat.fetch, so a pushed host.token is used at once
  // and a 401 asks DevRT for a new token and retries (DevRT itself never checks tokens) ──
  await evaluate(`
    w.__auth = [];
    w.__realFetch = w.fetch;
    w.fetch = function (url, init) {
      w.__auth.push(new w.Headers((init && init.headers) || {}).get('Authorization'));
      return w.__realFetch.apply(this, arguments);
    };
    w.postMessage({ protocol: 'drivecat.plugin.v1', type: 'host.token', payload: { token: 'renewed-1', expires_in: 1800 } }, '*');`)
  await evaluate(H + `$('#btn-refresh').click()`)
  await waitFor(`w.__auth.length >= 2`, 'refresh requests')
  await sleep(300)
  assert.deepEqual([...new Set(await evaluate(`return w.__auth`))], ['Bearer renewed-1'])
  await evaluate(`
    w.__auth = [];
    let expired = true;
    w.fetch = function (url, init) {
      w.__auth.push(new w.Headers((init && init.headers) || {}).get('Authorization'));
      if (expired) { expired = false; return Promise.resolve(new w.Response('{"detail":"expired"}', { status: 401 })) }
      return w.__realFetch.apply(this, arguments);
    };`)
  await evaluate(H + `$('#btn-refresh').click()`)
  await waitFor(`w.__auth.includes('Bearer devrt-token')`, 'retry with a renewed token')
  await sleep(500)
  const tokenLog = await evaluate(`return document.getElementById('devtools-log').textContent`)
  assert.match(tokenLog, /plugin\.token\.request → host\.token/)
  assert.doesNotMatch(tokenLog, /\[error\]/)  // no error toast: the 401 request was retried, not reported
  await evaluate(`w.fetch = w.__realFetch`)

  // ── servers: add, test, libraries, validation ──
  await evaluate(H + `$('#btn-add-server').click()`)
  await waitFor(`d.querySelector('#server-form-slot form')`, 'server form')
  await evaluate(H + `
    const form = $('#server-form-slot form');
    const inputs = form.querySelectorAll('input');
    setValue(inputs[0], 'UI Emby');
    setValue(form.querySelector('input[type=url]'), '${media}');
    const text = Array.from(form.querySelectorAll('input[type=text]'));
    setValue(text[1], 'admin');
    setValue(form.querySelectorAll('input[type=password]')[1], 'pw');
    byText('#server-form-slot button', '测试连接').click();`)
  await waitFor(`d.querySelector('#server-form-slot .status.ok')`, 'draft test ok')
  await shot('01-server-form')
  await evaluate(H + `byText('#server-form-slot button', '保存').click()`)
  await waitFor(`Array.from(d.querySelectorAll('#server-list h2')).some((e) => e.textContent === 'UI Emby')`, 'saved server card')
  await evaluate(H + `
    const card = all('#server-list .card').find((c) => c.querySelector('h2').textContent === 'UI Emby');
    Array.from(card.querySelectorAll('button')).find((b) => b.textContent === '媒体库').click();`)
  await waitFor(`d.querySelectorAll('.lib-list li').length === 3`, 'library list')
  // a validation error surfaces the server message, not "API 422"
  await evaluate(H + `$('#btn-add-server').click()`)
  await waitFor(`d.querySelector('#server-form-slot form')`, 'second form')
  await evaluate(H + `
    const form = $('#server-form-slot form');
    setValue(form.querySelector('input[type=text]'), 'bad');
    setValue(form.querySelector('input[type=url]'), 'ftp://nope');
    byText('#server-form-slot button', '保存').click();`)
  await waitFor(`d.querySelector('#server-form-slot .status.err')`, 'validation message')
  const message = await evaluate(`return d.querySelector('#server-form-slot .status.err').textContent`)
  assert.match(message, /http/)
  await evaluate(H + `byText('#server-form-slot button', '取消').click()`)
  await shot('02-servers')

  // ── env: phrases preview and save ──
  await evaluate(H + `byText('.tab', '环境与迁移').click()`)
  await waitFor(`d.querySelectorAll('#phrase-list .phrase-row').length >= 2`, 'phrases')
  await evaluate(H + `setValue($('#preview-title'), '九重天之神藏'); setValue($('#preview-tmdbid'), '42'); $('#btn-preview').click()`)
  await waitFor(`d.querySelector('#preview-result').textContent.includes('jctzsz')`, 'pinyin preview')
  await evaluate(H + `setValue($('#env-concurrent'), '8'); $('#btn-env-save').click()`)
  await waitFor(`d.querySelector('#env-status.ok')`, 'env saved')
  await evaluate(H + `setValue($('#env-concurrent'), '500'); $('#btn-env-save').click()`)
  await waitFor(`d.querySelector('#env-status.err')`, 'env validation')
  assert.match(await evaluate(`return d.querySelector('#env-status').textContent`), /并发数/)

  // ── import preview + apply ──
  const yaml = `Server:\\n  - {name: imported, type: plex, url: '${media}', token: plex-token, scantask: {run: true, library: [{新番: '0 3 * * *'}]}}\\nSynctask:\\n  - {name: s1, run: true, which: [imported, UI Emby]}\\nEnv: {tmdb_api: k, concurrent_num: 1000, users: []}`
  await evaluate(H + `setValue($('#import-yaml'), "${yaml}"); $('#btn-import-preview').click()`)
  await waitFor(`d.querySelector('#import-preview table')`, 'import preview')
  await shot('03-import-preview')
  await evaluate(H + `byText('#import-preview button', '确认导入').click()`)
  await waitFor(`d.querySelector('#import-status.ok')`, 'import applied')
  await shot('04-env')

  // ── tasks against the stateful fake (/w/): env, server, sort task run, scan library ──
  await evaluate(H + `setValue($('#env-tmdb-base'), '${media}/w/tmdb'); setValue($('#env-tmdb-api'), 'tmdb-key');
    setValue($('#env-log-level'), 'INFO'); setValue($('#env-concurrent'), '4'); $('#btn-env-save').click()`)
  await waitFor(`d.querySelector('#env-status.ok')`, 'task env saved')
  await evaluate(H + `byText('.tab', '服务器与任务').click()`)
  await waitFor(`d.querySelector('#server-list .card')`, 'server list')
  await evaluate(H + `$('#btn-add-server').click()`)
  await waitFor(`d.querySelector('#server-form-slot form')`, 'world form')
  await evaluate(H + `
    const form = $('#server-form-slot form');
    setValue(form.querySelector('input[type=text]'), 'World Emby');
    setValue(form.querySelector('input[type=url]'), '${media}/w/emby');
    setValue(form.querySelectorAll('input[type=text]')[1], 'admin');
    setValue(form.querySelectorAll('input[type=password]')[1], 'pw');
    form.dataset.mark = 'held';
    form.querySelector('input[type=text]').focus();
    $('#btn-refresh').click();`)
  // a background refresh re-attaches the open form: values and focus survive
  await sleep(800)
  assert.deepEqual(await evaluate(H + `const form = $('#server-form-slot form');
    return [form.dataset.mark, form.querySelector('input[type=text]').value, d.activeElement === form.querySelector('input[type=text]')]`),
  ['held', 'World Emby', true])
  await evaluate(H + `byText('#server-form-slot button', '保存').click()`)
  const card = `all('#server-list .card').find((c) => c.querySelector('h2') && c.querySelector('h2').textContent === 'World Emby')`
  const row = (label) => `Array.from(${card}.querySelectorAll('.task-row')).find((r) => r.querySelector('.task-head .check').textContent.includes('${label}'))`
  await waitFor(`(() => { ${H} return ${card} })()`, 'world card')
  await evaluate(H + `Array.from(${card}.querySelectorAll('button')).find((b) => b.textContent === '展开设置').click()`)
  await waitFor(`(() => { ${H} return ${row('拼音排序')} })()`, 'task rows')
  await evaluate(H + `const r = ${row('拼音排序')}; r.querySelector('.task-head input').click()`)
  await evaluate(H + `Array.from(${card}.querySelectorAll('button')).find((b) => b.textContent === '保存任务设置').click()`)
  await waitFor(`(() => { ${H} const r = ${row('拼音排序')}; return r && r.querySelector('.task-head input').checked && !${card}.querySelector('h3').textContent.includes('未保存') })()`, 'tasks saved')
  await evaluate(H + `${row('拼音排序')}.querySelector('[data-run-key]').click()`)
  await waitFor(`(() => { ${H} return ${row('拼音排序')}.querySelector('.task-status').textContent.includes('成功') })()`, 'sort run finished', 20000)
  // scan: pick a library, save, scan now
  await evaluate(H + `Array.from(${row('定时扫库')}.querySelectorAll('button')).find((b) => b.textContent === '添加媒体库').click()`)
  await waitFor(`(() => { ${H} return ${row('定时扫库')}.querySelector('.lib-picker select') })()`, 'library picker')
  await evaluate(H + `const r = ${row('定时扫库')}; Array.from(r.querySelectorAll('.lib-picker button')).find((b) => b.textContent === '添加').click()`)
  await evaluate(H + `const r = ${row('定时扫库')}; r.querySelector('.task-head input').click()`)
  await evaluate(H + `Array.from(${card}.querySelectorAll('button')).find((b) => b.textContent === '保存任务设置').click()`)
  await waitFor(`(() => { ${H} return Array.from(${row('定时扫库')}.querySelectorAll('button')).some((b) => b.textContent === '立即扫描') })()`, 'scan saved')
  await evaluate(H + `Array.from(${row('定时扫库')}.querySelectorAll('button')).find((b) => b.textContent === '立即扫描').click()`)
  await waitFor(`(() => { ${H} return ${row('定时扫库')}.querySelector('.task-status').textContent.includes('成功') })()`, 'scan finished', 20000)
  // an invalid cron is reported inline and refused on save
  await evaluate(H + `setValue(${row('合并多版本')}.querySelector('.task-controls input'), '0 0 31 2 *')`)
  await waitFor(`(() => { ${H} return ${row('合并多版本')}.querySelector('.task-controls .lvl-ERROR') })()`, 'cron preview error')
  await evaluate(H + `Array.from(${card}.querySelectorAll('button')).find((b) => b.textContent === '放弃修改').click()`)
  await evaluate(H + `${card}.scrollIntoView()`)
  await shot('05-tasks', 1400, 1300)
  // task settings saved elsewhere: an untouched draft follows them, an edited one is kept and flagged
  const saveElsewhere = (field, cron) => evaluate(H + `
    const base = w.location.origin + '/api/plugins/' + w.DriveCat.getContext().plugin_id + '/pretty-server';
    const s = (await (await fetch(base + '/servers')).json()).servers.find((x) => x.name === 'World Emby');
    const tasks = JSON.parse(JSON.stringify(s.tasks)); tasks.${field}.crontab = '${cron}';
    const r = await fetch(base + '/servers/' + s.id + '/tasks', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ tasks }) });
    if (!r.ok) throw new Error(await r.text());
    $('#btn-refresh').click();`)
  const mergeCron = `${row('合并多版本')}.querySelector('.task-controls input')`
  await saveElsewhere('mergetask', '7 7 * * *')
  await waitFor(`(() => { ${H} return ${mergeCron}.value === '7 7 * * *' && !${card}.querySelector('h3').textContent.includes('未保存') })()`, 'untouched draft follows')
  await evaluate(H + `setValue(${mergeCron}, '8 8 * * *'); ${mergeCron}.focus()`)
  assert.match(await evaluate(H + `return ${card}.querySelector('h3').textContent`), /未保存/)
  await saveElsewhere('titletask', '9 9 * * *')
  await waitFor(`(() => { ${H} return ${card}.querySelector('.status.warn') })()`, 'stale draft flagged')
  assert.deepEqual(await evaluate(H + `return [${mergeCron}.value, d.activeElement === ${mergeCron}]`), ['8 8 * * *', true])
  await evaluate(H + `Array.from(${card}.querySelectorAll('button')).find((b) => b.textContent === '放弃修改').click()`)
  await waitFor(`(() => { ${H} return ${mergeCron}.value === '7 7 * * *' && !${card}.querySelector('.status.warn') })()`, 'draft discarded')

  // ── watch sync against the stateful sync fake (/s/): Plex + Emby, a Jellyfin that must be greyed out ──
  const addServer = async (name, type, url, login) => {
    await evaluate(H + `$('#btn-add-server').click()`)
    await waitFor(`d.querySelector('#server-form-slot form')`, name + ' form')
    await evaluate(H + `
      const form = $('#server-form-slot form');
      setValue(form.querySelector('select'), '${type}');
      setValue(form.querySelector('input[type=text]'), '${name}');
      setValue(form.querySelector('input[type=url]'), '${url}');
      ${login ? "setValue(form.querySelectorAll('input[type=text]')[1], 'admin'); setValue(form.querySelectorAll('input[type=password]')[1], 'pw');"
    : "setValue(form.querySelectorAll('input[type=password]')[0], 'plex-tok');"}
      byText('#server-form-slot button', '保存').click();`)
    await waitFor(`Array.from(d.querySelectorAll('#server-list h2')).some((e) => e.textContent === '${name}')`, name + ' saved')
  }
  await addServer('Sync Plex', 'plex', `${media}/s/plexA`, false)
  await addServer('Sync Emby', 'emby', `${media}/s/embyA`, true)
  await addServer('Some Jellyfin', 'jellyfin', media, true)
  await evaluate(H + `byText('.tab', '观看同步').click()`)
  await waitFor(`d.querySelector('#sync-list .card')`, 'imported sync task card')
  await evaluate(H + `$('#btn-add-sync').click()`)
  await waitFor(`d.querySelector('#sync-form-slot form')`, 'sync form')
  const jellyfin = await evaluate(H + `const o = all('#sync-form-slot select option').find((o) => o.textContent.startsWith('Some Jellyfin')); return [o.disabled, o.textContent]`)
  assert.equal(jellyfin[0], true)
  assert.match(jellyfin[1], /暂不支持/)
  await evaluate(H + `
    const form = $('#sync-form-slot form');
    const selects = form.querySelectorAll('select');
    const pick = (select, prefix) => setValue(select, Array.from(select.options).find((o) => o.textContent.startsWith(prefix)).value);
    pick(selects[0], 'Sync Plex'); pick(selects[1], 'Sync Emby');
    setValue(form.querySelector('input[type=text]'), '客厅同步');
    form.querySelectorAll('input[type=checkbox]')[0].click();  // keep the 1-minute timer off during the smoke
    byText('#sync-form-slot button', '保存').click();`)
  const syncCard = `all('#sync-list .card').find((c) => c.querySelector('h2') && c.querySelector('h2').textContent === '客厅同步')`
  await waitFor(`(() => { ${H} return ${syncCard} })()`, 'sync card')
  await evaluate(H + `w.confirm = () => true; Array.from(${syncCard}.querySelectorAll('button')).find((b) => b.textContent === '全量同步').click()`)
  await waitFor(`(() => { ${H} return ${syncCard}.querySelector('[data-sync-status]').textContent.includes('成功') })()`, 'full sync finished', 20000)
  const syncText = await evaluate(H + `return ${syncCard}.textContent`)
  assert.match(syncText, /修改 3/)
  assert.doesNotMatch(syncText, /待全量/)
  await evaluate(H + `${syncCard}.scrollIntoView()`)
  await shot('09-sync')

  // ── 实时刷新: library folders in the form, validation, held form, rule card, queue actions ──
  await evaluate(H + `byText('.tab', '实时刷新').click()`)
  await waitFor(`d.querySelector('#rule-list .empty')`, 'empty rule list')
  await evaluate(H + `$('#btn-add-rule').click()`)
  await waitFor(`d.querySelector('#rule-form-slot form')`, 'rule form')
  await evaluate(H + `
    const form = $('#rule-form-slot form');
    const selects = form.querySelectorAll('select');
    setValue(selects[0], Array.from(selects[0].options).find((o) => o.textContent.startsWith('我的 115')).value);
    setValue(selects[1], Array.from(selects[1].options).find((o) => o.textContent.startsWith('World Emby')).value);
    setValue(form.querySelectorAll('input[type=text]')[0], '/影视/剧集');
    setValue(form.querySelector('input[type=number]'), '2');`)
  await waitFor(`d.querySelectorAll('#rule-form-slot .location-list button').length === 3`, 'library folders')
  await evaluate(H + `const form = $('#rule-form-slot form'); setValue(form.querySelectorAll('input[type=text]')[1], '/srv/other');
    byText('#rule-form-slot button', '保存').click()`)
  await waitFor(`d.querySelector('#rule-form-slot .status.err')`, 'rule validation')
  assert.match(await evaluate(`return d.querySelector('#rule-form-slot .status.err').textContent`), /\/mnt\/media\/movies/)
  await evaluate(H + `all('#rule-form-slot .location-list button').find((b) => b.textContent.includes('/mnt/media/tv')).click(); $('#btn-refresh').click()`)
  await sleep(800)
  assert.deepEqual(await evaluate(H + `const t = $('#rule-form-slot form').querySelectorAll('input[type=text]');
    return [t[0].value, t[1].value, d.activeElement === t[1]]`), ['/影视/剧集', '/mnt/media/tv', true])
  await shot('10-refresh-form')
  await evaluate(H + `byText('#rule-form-slot button', '保存').click()`)
  await waitFor(`d.querySelector('#rule-list .card h2') && d.querySelector('#rule-list .card h2').textContent.includes('我的 115')`, 'rule card')
  assert.match(await evaluate(`return d.querySelector('#rule-list .card').textContent`), /\/影视\/剧集→\/mnt\/media\/tv/)
  await evaluate(H + `w.prompt = (message, value) => value; byText('#rule-list button', '测试刷新').click()`)
  await waitFor(`!Array.from(d.querySelectorAll('#rule-list button')).find((b) => b.textContent === '测试刷新').disabled`, 'test refresh done')
  // DevRT never calls hooks or the tick: put a failed and a waiting window straight into the queue
  const pluginId = await evaluate(`return w.DriveCat.getContext().plugin_id`)
  execFileSync(process.env.PYTHON || 'python3', ['-c', `
import sqlite3, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[2])
import ps_config, ps_refresh
directory = Path(sys.argv[1])
config, _ = ps_config.load_config(directory)
rule = config.refresh_rules[0]
key = ps_refresh.rule_key(rule, config.server(rule.server_id))  # a stale key would be dropped by the retry
db = sqlite3.connect(directory / "state.sqlite3"); now = time.time()
sql = ("INSERT INTO refresh_windows(server_id, rule_id, rule_key, path, delay, files, last_name, first_at, due, phase, "
       "status, attempts, error, updated_at) VALUES(?, ?, ?, ?, 120, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
with db:
    db.execute(sql, (rule.server_id, rule.id, key, "/mnt/media/tv/某剧/S01", 3, "03.mkv", now - 900, now - 600, "first",
                     "failed", 4, "POST /emby/Library/Media/Updated：HTTP 500", now))
    db.execute(sql, (rule.server_id, rule.id, key, "/mnt/media/tv/某剧/S02", 1, "01.mkv", now - 60, now + 60, "first",
                     "waiting", 0, "", now))
`, join(__dirname, '..', 'devrt_data', pluginId), join(__dirname, '..', 'plugins', 'pretty-server')])
  await evaluate(H + `$('#btn-refresh').click()`)
  await waitFor(`d.querySelectorAll('#refresh-queue tbody tr').length === 2`, 'queue rows')
  assert.match(await evaluate(`return d.querySelector('#refresh-queue').textContent`), /失败：POST .*HTTP 500/)
  await shot('11-refresh')
  await evaluate(H + `byText('#refresh-queue button', '重试').click()`)
  // the retry kicks a refresh pass at once: the row leaves "failed" (scheduled, or already sent and waiting for 补刷)
  await waitFor(`(() => { const t = d.querySelector('#refresh-queue').textContent; return !t.includes('HTTP 500') && (t.includes('已安排重试') || t.includes('补刷')) })()`, 'retry scheduled')
  await evaluate(H + `w.confirm = () => true; all('#refresh-queue tr').find((r) => r.textContent.includes('S02')).querySelector('.btn-danger').click()`)
  await waitFor(`d.querySelectorAll('#refresh-queue tbody tr').length === 1`, 'window cancelled')

  // ── logs ──
  await evaluate(H + `byText('.tab', '运行日志').click()`)
  await waitFor(`d.querySelectorAll('#log-list tbody tr').length >= 3`, 'run history')
  await shot('06-runs')
  await evaluate(H + `setValue($('#log-view'), 'logs')`)
  await waitFor(`Array.from(d.querySelectorAll('#log-list .log-item')).some((e) => e.textContent.includes('已触发扫描'))`, 'item logs')
  assert.ok(await evaluate(H + `return all('#log-list .log-item').some((e) => e.textContent.includes('已标记为已看') && e.textContent.includes('观看同步'))`))
  assert.ok(await evaluate(H + `return all('#log-owner option').some((o) => o.textContent === '同步：客厅同步')`))
  assert.ok(await evaluate(H + `return all('#log-type option').some((o) => o.textContent === '实时刷新')`))
  await shot('07-logs')

  // ── mobile + light theme ──
  await evaluate(H + `byText('.tab', '服务器与任务').click()`)
  await sleep(500)
  await shot('08-mobile', 390, 1600)

  assert.deepEqual(errors, [])
  console.log('UI smoke OK — screenshots in', shots)
}

main().catch((error) => { console.error(error); process.exitCode = 1 }).finally(() => {
  try { socket && socket.close() } catch (_) {}
  if (chrome) chrome.kill()
  setTimeout(() => rmSync(profile, { recursive: true, force: true }), 500)
})
