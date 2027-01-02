// 115 秒传插件 UI 冒烟测试：真实 Chromium（CDP，仅用 Node 内置模块）+ 假插件 API。
// CHROME_BIN=/path/to/chrome node tests/rapid_upload_ui_smoke.cjs
//
// 覆盖：主页四个 Tab（分享列表 / 暂停 / XSS 转义、接收：提取码 → 预览树勾选 → 选目录 → 建任务 → 进度、
// 设置读写）、右键分享页（多选上下文、未配 Relay 时就地配置、创建、导出旧分享码、完成关闭）、
// 主页群组 Tab（告警转义与清空、认领保种、连载同步更新、旧宿主自动同步拦截、我的保种暂停 / 停止）、
// 右键发布到群组（多选群、连载置灰提示、逐个顺序发布、只重试失败的群、完成关闭）、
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
  groups: [
    { group_id: 'gA1', member_id: 'mMe', profile: { name: '影视群 ' + XSS, description: '群简介', announcement: '公告 ' + XSS },
      role: 'owner', status: 'active', status_text: '', online: true, post_count: 3, unread_count: 2, pending_count: 1, has_update: true },
    { group_id: 'gB2', profile: { name: '备份群' }, role: 'member', status: 'active', status_text: '', online: false, post_count: 0, unread_count: XSS },
    { group_id: 'gC3', profile: { name: '待审核群' }, role: 'member', status: 'pending', status_text: '等待群主审核', online: false, post_count: 0 },
  ],
  // GET /groups/{gid} 才有的策略（P0-02：群主已开启入群审批）
  groupInfo: { require_approval: true, allow_member_invite: false, max_posts: 100, max_posts_limit: 500 },
  patches: [],
  publishFails: { gB2: 1 },
  gposts: [
    { post_id: 'p1', seq: 1, revision: 1, author_member_id: 'mOther', online_seeders: 2, invalid_reports: XSS, updated_at: 1733500000,
      card: { title: '纪录片 ' + XSS, file_count: 3, total_size: 6000, tags: ['4K'], description: '简介 ' + XSS }, saved: {} },
    { post_id: 'p2', seq: 2, revision: 3, author_member_id: 'mMe', online_seeders: 0, invalid_reports: 0, updated_at: 1733500100,
      card: { title: '连载剧', file_count: 5, total_size: 9000, tags: [], is_series: true, description: '' },
      saved: { status: 'partial', saved: true, saved_count: XSS, total: 5, count_exact: false, has_update: false, auto_follow: false } },
  ],
  // 本地缓存的清单文件名索引（后端 q 搜索会命中它并回 matched_files）
  fileNames: { p1: ['Disc1/nature ' + XSS + '.mkv', 'Disc1/ocean.mkv'] },
  alerts: [
    { type: 'series_sync', post_id: 'p2', message: '源目录不见了 ' + XSS, at: 1733500200 },
    { type: 'provider_misbehaving', member_id: 'mOther', member_nickname: '坏种子 ' + XSS, count: XSS, message: '应答异常 ' + XSS, at: 1733500300 },
  ],
  invites: [{ invite_id: 'inv1', used_count: XSS, max_uses: XSS, expire_at: null }],
  members: [
    { member_id: 'mMe', nickname: '我', role: 'owner', status: 'active', client_type: 'plugin', online: true },
    { member_id: 'mOther', nickname: '路人 ' + XSS, role: 'member', status: 'active', client_type: 'plugin', online: XSS, created_at: 1733500000 },
    { member_id: 'mPend', nickname: '申请者', role: 'member', status: 'pending', client_type: 'web', join_note: '备注 ' + XSS },
  ],
  bot: { telegram: { enabled: false, token_set: true, chat_id: '', api_base: 'https://tg.example.com/?key=***' },
    onebot: { enabled: false, access_token_set: false }, webhook: { enabled: false, url: '' },
    bindings: XSS, alert: '同一个 Token 已配置了其他 API 反代 ' + XSS },
  seeds: [{ group_id: 'gA1', post_id: 'p1', revision: 1, files: 3, item_count: 3, paused: false, size: 6000 }],   // 第一次发到 gB2 失败，用来测「重试失败的群」
  recentTargets: [
    { drive_id: 3, drive_name: '备用115', parent_id: '1234567890123456789', label: '/影视/电影', used_at: 1733500200 },
    { drive_id: 2, drive_name: '我的115', parent_id: '50', label: '/Inbox ' + XSS, used_at: 1733500100 },
  ],
}
const previewItems = [
  { id: '1', path: 'Show/Season 1/E01.mkv', size: 1000, has_preid: false },
  { id: '2', path: 'Show/Season 1/' + XSS, size: 2000, has_preid: false },
  { id: '3', path: 'movie.mkv', size: 3000, has_preid: false },
]
const groupTask = n => ({ id: 'tg', kind: 'group', title: '群资源', status: 'running', total: n, total_size: 0, counts: { pending: n },
  target: { drive_name: '我的115', label: '/Inbox' }, created_at: 1733500000, current: [] })

function route (method, path, body) {
  // ── 群详情 / 策略（与 rapid_group_routes 真实响应结构一致） ──
  if (path === '/groups/gA1' && method === 'GET') return { ...state.groups[0], info: state.groupInfo }
  if (path === '/groups/gA1' && method === 'PATCH') {
    state.patches.push(body)
    for (const k of ['require_approval', 'allow_member_invite', 'max_posts']) if (k in body) state.groupInfo[k] = body[k]
    for (const k of ['name', 'description', 'announcement']) if (k in body) state.groups[0].profile[k] = body[k]
    return state.groups[0]
  }
  if (path === '/groups/gA1/mark-read' && method === 'POST') {
    Object.assign(state.groups[0], { unread_count: 0, has_update: false, last_read_ver: 9 })
    return state.groups[0]
  }
  if (path === '/groups/gA1/local-settings' && method === 'PUT') {
    const g = state.groups[0]
    if ('remote_save_enabled' in body) g.remote_save_enabled = !!body.remote_save_enabled
    if ('remote_save_auto_follow' in body) g.remote_save_auto_follow = !!body.remote_save_auto_follow
    if ('auto_seed' in body) g.auto_seed = !!body.auto_seed
    if ('default_drive_id' in body) {
      if (body.default_drive_id == null) {
        Object.assign(g, { default_drive_id: null, default_drive_name: '', default_drive_available: false,
          default_parent_id: '0', default_target_label: '' })
      } else {
        const names = { 2: '我的115', 3: '备用115' }
        g.default_drive_id = body.default_drive_id
        g.default_drive_name = names[body.default_drive_id] || ''
        g.default_drive_available = body.default_drive_id in names
        g.default_parent_id = body.default_parent_id || '0'
        g.default_target_label = body.default_target_label || ''
      }
    }
    return g
  }
  const pl = path.match(/^\/groups\/gA1\/posts(\?.*)?$/)
  if (pl && method === 'GET') {
    const qs = new URLSearchParams((pl[1] || '').slice(1))
    let posts = state.gposts
    if (qs.get('author')) posts = posts.filter(p => p.author_member_id === qs.get('author'))
    if (qs.get('online_only') === 'true') posts = posts.filter(p => typeof p.online_seeders === 'number' && p.online_seeders > 0)
    const q = (qs.get('q') || '').toLowerCase()
    if (q) {
      posts = posts.flatMap(p => {
        const matched = (state.fileNames[p.post_id] || []).filter(n => n.toLowerCase().includes(q)).slice(0, 3)
        const hay = [p.card.title, p.card.description || ''].concat(p.card.tags || []).join(' ').toLowerCase()
        return matched.length || hay.includes(q) ? [{ ...p, matched_files: matched }] : []
      })
    }
    return { posts, posts_ver: 1, warning: '' }
  }
  if (path === '/groups/gA1/alerts') {
    if (method === 'DELETE') state.alerts = []
    return { alerts: state.alerts }
  }
  if (path === '/group-seeds') return { seeds: state.seeds }
  const sp = path.match(/^\/groups\/gA1\/posts\/(\w+)\/seed\/paused\?paused=(true|false)$/)
  if (sp && method === 'PUT') { const x = state.seeds.find(e => e.post_id === sp[1]); x.paused = sp[2] === 'true'; return { paused: x.paused } }
  const sd = path.match(/^\/groups\/gA1\/posts\/(\w+)\/seed$/)
  if (sd && method === 'DELETE') { state.seeds = state.seeds.filter(e => e.post_id !== sd[1]); return {} }
  // rapid_group_seed.claim → {matched, total, seeding: 整型条目数, paused: 布尔}（2.1：与后端真实结构一致）
  const cm = path.match(/^\/groups\/gA1\/posts\/(\w+)\/seed\/claim$/)
  if (cm) {
    const x = state.seeds.find(e => e.post_id === cm[1])
    return { matched: 2, total: 3, seeding: x ? x.files : 2, paused: !!(x && x.paused), revision: 1 }
  }
  if (/^\/groups\/gA1\/posts\/\w+\/sync$/.test(path)) {
    return method === 'GET' ? Object.assign(
      { supported: false, poll_supported: false, is_series: true, has_selection: true,
        auto_sync: false, poll_interval: 0, last_poll_at: null, next_poll_at: null,
        source_missing: false, sync_error: '' },
      state.syncStatus || {},
    ) : { ok: true }
  }
  if (/^\/groups\/gA1\/posts\/\w+\/sync-config$/.test(path) && method === 'PUT') {
    state.syncStatus = Object.assign(state.syncStatus || {}, body)
    return Object.assign(
      { supported: true, poll_supported: true, is_series: true, has_selection: true,
        auto_sync: false, poll_interval: 0, source_missing: false, sync_error: '' },
      state.syncStatus,
    )
  }
  // 资源详情（GET /posts/{pid}）→ items / empty_dirs；勾选秒存；作者编辑卡片 / 换文件；复用已有分享发布
  const pd = path.match(/^\/groups\/gA1\/posts\/(\w+)$/)
  if (pd && method === 'GET') {
    const p = state.gposts.find(x => x.post_id === pd[1])
    return { post_id: p.post_id, seq: p.seq, revision: p.revision, author_member_id: p.author_member_id, card: p.card,
      saved: p.saved, items: previewItems, empty_dirs: ['Show/Extras'], file_count: 3, total_size: 6000 }
  }
  if (pd && method === 'PATCH') {
    const p = state.gposts.find(x => x.post_id === pd[1])
    Object.assign(p.card, body)
    return { post_id: p.post_id, seq: p.seq, revision: p.revision, card: p.card }
  }
  const ps = path.match(/^\/groups\/gA1\/posts\/(\w+)\/save$/)
  if (ps && method === 'POST') return groupTask(body.selected_item_ids ? body.selected_item_ids.length : 3)
  const pi = path.match(/^\/groups\/gA1\/posts\/(\w+)\/save-incremental$/)
  if (pi && method === 'POST') return groupTask(1)
  const af = path.match(/^\/groups\/gA1\/posts\/(\w+)\/auto-follow\?enabled=(true|false)$/)
  if (af && method === 'PUT') {
    const p = state.gposts.find(x => x.post_id === af[1])
    if (p) p.saved = Object.assign({}, p.saved || {}, { auto_follow: af[2] === 'true' })
    return { auto_follow: af[2] === 'true', saved: p ? p.saved : {} }
  }
  const pf = path.match(/^\/groups\/gA1\/posts\/(\w+)\/files$/)
  if (pf && method === 'PUT') {
    const p = state.gposts.find(x => x.post_id === pf[1])
    return { post_id: p.post_id, seq: p.seq, revision: p.revision + 1, card: p.card, skipped: [] }
  }
  if (path === '/groups/gA1/posts/from-share' && method === 'POST') {
    return { post_id: 'pShare', seq: 9, card: { title: body.title || 'Show ' + XSS, file_count: 3, total_size: 450000 },
      skipped: [], evicted_post_ids: [] }
  }
  // 成员 / 邀请 / 踢人 / Bot
  if (path === '/groups/gA1/members' && method === 'GET') return { members: state.members }
  if (/^\/groups\/gA1\/members\/\w+\/(kick|approve|reject)$/.test(path) && method === 'POST') return {}
  if (path === '/groups/gA1/invites' && method === 'GET') return { invites: state.invites }
  if (path === '/groups/gA1/invites' && method === 'POST') {
    return { invite_id: 'inv2', link: 'https://relay.example.com/g/gA1#i=inv2&k=KEY', max_uses: body.max_uses, expire_at: body.ttl_seconds ? 1733600000 : null }
  }
  if (path === '/groups/gA1/bot') return state.bot
  // 2.1：刷新审批状态（POST /groups/{gid}/refresh）可能带回 key_warning / verify_error；默认不带告警
  const rf = path.match(/^\/groups\/(\w+)\/refresh$/)
  if (rf && method === 'POST') return state.refreshResult || { group_id: rf[1], status: 'pending' }
  // 建群（backup_required）/ 入群（key_warning）/ 备份导出与导入（results[].key_warning）
  if (path === '/groups' && method === 'POST') {
    return { group_id: 'gNew', member_id: 'mNew', role: 'owner', status: 'active', profile: { name: body.name }, backup_required: true }
  }
  if (path === '/groups/join' && method === 'POST') {
    return { group_id: 'gB2', member_id: 'mJ', role: 'member', status: 'active', profile: { name: '备份群' },
      key_warning: '群资料无法用邀请里的群密钥解密 ' + XSS }
  }
  if (path === '/groups/backup/export' && method === 'POST') return { format: 'dc115g-backup-v1', count: 1, kdf: {}, ct: 'AAAA' }
  if (path === '/groups/backup/import' && method === 'POST') {
    return { imported: 1, skipped: 0, identity_reset: 0, verified: 0,
      results: [{ group_id: 'gA1', name: '影视群', key_warning: '密钥指纹不一致 ' + XSS }] }
  }
  if (path === '/groups' && method === 'GET') {
    return {
      groups: state.groups,
      series_sync_supported: !!state.seriesSyncSupported,
      series_poll_supported: !!state.seriesPollSupported,
    }
  }
  // rapid_group_posts.publish → {post_id, seq, card: {...}, skipped, evicted_post_ids}
  const pub = path.match(/^\/groups\/(\w+)\/posts$/)
  if (pub && method === 'POST') {
    if (state.publishFails[pub[1]] > 0) { state.publishFails[pub[1]]--; return null }
    return { post_id: 'p' + pub[1], seq: 7, revision: 1,
      card: { title: body.title || 'Show 等 2 项', file_count: 3, total_size: 450000, tags: body.tags || [], is_series: !!body.is_series },
      skipped: [{ path: 'Show/x.mkv', reason: '缺少 SHA1' }], evicted_post_ids: [] }
  }
  if (path === '/status') return { relay_url: state.settings.relay_url, connections: [{ connected: true }], active_shares: 1 }
  if (path === '/group-notify' && method === 'GET') return { telegram: { enabled: false, token_set: false, chat_id: '', api_base: '' }, webhook: { enabled: false, url: '' } }
  if (path === '/group-notify' && method === 'PUT') return body
  if (path === '/group-notify/test' && method === 'POST') return { ok: true }
  if (path === '/settings' && method === 'GET') return { settings: state.settings }
  if (path === '/settings' && method === 'PUT') { Object.assign(state.settings, body); return { settings: state.settings } }
  if (path === '/shares' && method === 'GET') return { shares: state.shares }
  if (/^\/shares\/\w+\/pause$/.test(path)) { state.shares[0].state = 'paused'; return state.shares[0] }
  if (path === '/shares' && method === 'POST') {
    return { ...state.shares[0], title: body.title || 'Show 等 2 项', password: body.password, skipped: [{ path: 'Show/x.mkv', reason: '缺少 SHA1' }] }
  }
  if (path === '/codes/export') return { text: '115://movie.mkv|3000|' + 'A'.repeat(40), count: 1, total_size: 3000, skipped: [] }
  if (path === '/drives') return { drives: [{ id: 2, name: '我的115', is_active: true }, { id: 3, name: '备用115', is_active: true }], can_search: true }
  if (path === '/recent-targets' && method === 'GET') return { targets: state.recentTargets }
  if (path.startsWith('/recent-targets?') && method === 'DELETE') {
    const qs = new URL('http://x' + path).searchParams
    const did = Number(qs.get('drive_id')), pid = qs.get('parent_id') || '0'
    state.recentTargets = state.recentTargets.filter(t => !(t.drive_id === did && String(t.parent_id) === pid))
    return { targets: state.recentTargets }
  }
  if (path.startsWith('/drives/3/browse')) {
    const url = new URL('http://x' + path)
    const parent = url.searchParams.get('parent_id')
    const incAnc = url.searchParams.get('include_ancestors') === 'true'
    const dirs = { '0': ['70', '影视'], '70': ['1234567890123456789', '电影'], '1234567890123456789': ['80', '新片'] }
    const ancs = {
      '70': [{ id: '70', name: '影视' }],
      '1234567890123456789': [{ id: '70', name: '影视' }, { id: '1234567890123456789', name: '电影' }],
      '80': [{ id: '70', name: '影视' }, { id: '1234567890123456789', name: '电影' }, { id: '80', name: '新片' }],
    }
    if (parent === 'big_dir') {
      const ob = url.searchParams.get('order_by') || 'name'
      const od = url.searchParams.get('order_dir') || 'asc'
      const pt = Number(url.searchParams.get('page_token') || '0')
      const pool = [
        { id: 'bd1', name: 'A-Old', is_dir: true, size: 0, modified_at: 1733500100 },
        { id: 'bd2', name: 'B-Mid', is_dir: true, size: 0, modified_at: 1733500200 },
        { id: 'bd3', name: 'C-New', is_dir: true, size: 0, modified_at: 1733500300 },
      ].sort((a, b) => {
        const diff = ob === 'modified_at' ? a.modified_at - b.modified_at : a.name.localeCompare(b.name)
        return od === 'desc' ? -diff : diff
      })
      const page = pool.slice(pt, pt + 2)
      return { items: page, next_page_token: pt + 2 < pool.length ? String(pt + 2) : null, paged: true }
    }
    const out = { items: dirs[parent] ? [{ id: dirs[parent][0], name: dirs[parent][1], is_dir: true, size: 0 }] : [], next_page_token: null, paged: true }
    if (!state.noAncestors && incAnc && ancs[parent]) out.ancestors = ancs[parent]
    return out
  }
  if (path.startsWith('/drives/2/browse')) {
    const url = new URL('http://x' + path)
    const parent = url.searchParams.get('parent_id')
    const withFiles = url.searchParams.get('files') === 'true'
    const items = parent === '0'
      ? [{ id: '50', name: 'Inbox', is_dir: true, size: 0, modified_at: 1733500100 }]
      : (parent === '50' ? [
        { id: '52', name: 'Alpha', is_dir: true, size: 0, modified_at: 1733500100 },
        { id: '53', name: 'Zulu', is_dir: true, size: 0, modified_at: 1733500900 },
        ...(withFiles ? [
          { id: '54', name: 'small.mkv', is_dir: false, size: 1000, modified_at: 1733500800 },
          { id: '55', name: 'big.mkv', is_dir: false, size: 9000, modified_at: 1733500200 },
        ] : []),
      ] : [])
    const out = { items }
    if (parent === '50') out.ancestors = [{ id: '50', name: 'Inbox' }]
    return out
  }
  if (/^\/drives\/\d+\/search\?/.test(path)) {
    const url = new URL('http://x' + path)
    const did = Number(path.match(/^\/drives\/(\d+)\//)[1])
    const q = (url.searchParams.get('q') || '').toLowerCase()
    const withFiles = url.searchParams.get('files') === 'true'
    const pool = did === 3 ? [
      { id: '70', name: '影视', is_dir: true, size: 0, parent_id: '0', location: '根目录' },
      { id: '1234567890123456789', name: '电影', is_dir: true, size: 0, parent_id: '70', location: '影视' },
      { id: '80', name: '新片', is_dir: true, size: 0, parent_id: '1234567890123456789', location: '电影 ' + XSS },
    ] : [
      { id: '50', name: 'Inbox', is_dir: true, size: 0, parent_id: '0', location: '根目录' },
      { id: '51', name: 'InboxFile.mkv', is_dir: false, size: 4096, parent_id: '50', location: 'Inbox' },
    ]
    return { items: pool.filter(i => (withFiles || i.is_dir) && i.name.toLowerCase().includes(q)) }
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

// P2-06：按「方法 + 路径」压住某个请求的响应，测试里手动放行，用来模拟旧弹窗的请求晚到
const holds = new Map()
function hold (method, path) {
  let release
  const promise = new Promise(resolve => { release = resolve })
  holds.set(method + ' ' + path, promise)
  return release            // release() 照常返回路由结果；release({ status, body }) 返回指定的错误响应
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
    const gate = holds.get(req.method + ' ' + sub)
    if (gate) {
      holds.delete(req.method + ' ' + sub)
      const over = await gate
      if (over) { res.writeHead(over.status || 500, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(over.body || {})); return }
    }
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
  // 最近秒存一键目录：跨盘切换 + 完整祖先面包屑 + XSS 转义 + 移除单条记录
  await until(`document.querySelectorAll('#receive-form .dp-chip').length === 2`, 'recent target chips')
  assert.equal(await evaluate(`document.querySelectorAll('#receive-form .dp-recent img').length`), 0)
  assert.match(await text('#receive-form .dp-recent'), /\/Inbox <img src=x/)
  await click('#receive-form .dp-chip-btn[data-recent="0"]')
  await until(`document.querySelector('#receive-form .dp-drive').value === '3' && document.querySelector('#receive-form .dp-crumbs').textContent.includes('电影')`, 'recent chip jump')
  assert.match(await text('#receive-form .dp-crumbs'), /根目录\/影视\/电影/)
  assert.equal(await evaluate(`document.querySelector('#receive-form .dp-chip').classList.contains('active')`), true)
  // 搜索框：输入仅本地即时筛选（不发 /search 请求）；按回车 / 点「全盘搜」才调用后端搜索；点搜索结果目录直达并展开面包屑
  const searchMark = calls.length
  await setValue('#receive-form .dp-search-input', '不存在目录')
  await until(`document.querySelector('#receive-form .dp-list').textContent.includes('当前目录无匹配项')`, 'local dir filter')
  assert.equal(calls.slice(searchMark).some(c => c.path.includes('/search')), false)
  await setValue('#receive-form .dp-search-input', '新片')
  await click('#receive-form .dp-search-btn')
  await until(`document.querySelector('#receive-form .dp-search-head') && document.querySelector('#receive-form .dp-loc')`, 'remote drive search')
  assert.match(lastCall('GET', '/drives/3/search').path, /q=%E6%96%B0%E7%89%87/)
  assert.equal(await evaluate(`document.querySelectorAll('#receive-form .dp-list img').length`), 0)
  assert.match(await text('#receive-form .dp-loc'), /电影 <img src=x/)
  await evaluate(`document.querySelector('#receive-form .dp-list .entry').click()`)
  await until(`document.querySelector('#receive-form .dp-crumbs').textContent.includes('新片') && !document.querySelector('#receive-form .dp-search-head')`, 'enter searched dir')
  assert.match(await text('#receive-form .dp-crumbs'), /根目录\/影视\/电影\/新片/)
  // 移除一条最近秒存目录记录，再切回「我的115 / Inbox」完成任务提交
  await click('#receive-form .dp-chip-del[data-recent-del="0"]')
  await until(`document.querySelectorAll('#receive-form .dp-chip').length === 1`, 'delete recent chip')
  assert.match(lastCall('DELETE', '/recent-targets').path, /drive_id=3&parent_id=1234567890123456789/)
  await evaluate(`(() => { const s = document.querySelector('#receive-form .dp-drive'); s.value = '2'; s.dispatchEvent(new Event('change', { bubbles: true })) })()`)
  await until(`document.querySelector('#receive-form .dp-list .entry') && document.querySelector('#receive-form .dp-list .entry').textContent.includes('Inbox')`, 'switch back to drive 2')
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
    // P2：键盘 Enter / Space 折叠展开目录并恢复焦点
    const dirRow = box.querySelector('.dir-node[data-toggle="__proto__"]')
    out.a11y = {
      role: dirRow.getAttribute('role'),
      tabIndex: dirRow.getAttribute('tabindex'),
      expandedBefore: dirRow.getAttribute('aria-expanded'),
    }
    dirRow.focus()
    dirRow.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    const afterEnter = box.querySelector('.dir-node[data-toggle="__proto__"]')
    out.a11y.expandedAfterEnter = afterEnter.getAttribute('aria-expanded')
    out.a11y.focusedAfterEnter = document.activeElement === afterEnter
    afterEnter.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }))
    const afterSpace = box.querySelector('.dir-node[data-toggle="__proto__"]')
    out.a11y.expandedAfterSpace = afterSpace.getAttribute('aria-expanded')
    out.a11y.focusedAfterSpace = document.activeElement === afterSpace
    box.remove()
    return out
  })()`)
  assert.deepEqual(proto, {
    all: true, ids: ['__proto__', 'constructor', 'valueOf'], dirs: ['__proto__/empty', 'toString/x'], size: 7,
    dirBoxes: 5, fileBoxes: 3,
    names: ['__proto__', 'constructor', 'a.mkv', 'empty', 'toString', 'x', 'hasOwnProperty', 'constructor'],
    after: { ids: ['constructor', 'valueOf'], dirs: ['toString/x'], size: 6, checked: false, file: false },
    a11y: {
      role: 'button', tabIndex: '0', expandedBefore: 'true',
      expandedAfterEnter: 'false', focusedAfterEnter: true,
      expandedAfterSpace: 'true', focusedAfterSpace: true,
    },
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
  // DirPicker 排序（名称 / 时间含 .dp-mtime / 大小，且文件夹始终在文件前，零网络请求）
  await evaluate(`document.querySelector('#codes-export-picker .dp-list .entry').click()`)
  await until(`document.querySelectorAll('#codes-export-picker .dp-list .entry').length === 4`, 'enter inbox with 4 items')
  const pickerNames = () => evaluate(`[...document.querySelectorAll('#codes-export-picker .dp-list .entry .name')].map(n => n.textContent)`)
  assert.deepEqual(await pickerNames(), ['Alpha', 'Zulu', 'big.mkv', 'small.mkv'])
  const dpSortMark = calls.length
  await evaluate(`(() => { const s = document.querySelector('#codes-export-picker .dp-sort'); s.value = 'name_desc'; s.dispatchEvent(new Event('change', { bubbles: true })) })()`)
  assert.deepEqual(await pickerNames(), ['Zulu', 'Alpha', 'small.mkv', 'big.mkv'])
  await evaluate(`(() => { const s = document.querySelector('#codes-export-picker .dp-sort'); s.value = 'time_desc'; s.dispatchEvent(new Event('change', { bubbles: true })) })()`)
  assert.deepEqual(await pickerNames(), ['Zulu', 'Alpha', 'small.mkv', 'big.mkv'])
  assert.equal(await evaluate(`document.querySelectorAll('#codes-export-picker .dp-mtime').length`), 4)
  await evaluate(`(() => { const s = document.querySelector('#codes-export-picker .dp-sort'); s.value = 'size_desc'; s.dispatchEvent(new Event('change', { bubbles: true })) })()`)
  assert.deepEqual(await pickerNames(), ['Alpha', 'Zulu', 'big.mkv', 'small.mkv'])
  await evaluate(`(() => { const s = document.querySelector('#codes-export-picker .dp-sort'); s.value = 'size_asc'; s.dispatchEvent(new Event('change', { bubbles: true })) })()`)
  assert.deepEqual(await pickerNames(), ['Alpha', 'Zulu', 'small.mkv', 'big.mkv'])
  assert.equal(calls.length, dpSortMark, 'DirPicker sort on fully-loaded dir should not make extra requests')

  // DirPicker 大目录分页 + 切排序触发服务端 order_by + 加载更多追加下一页
  const pagedStats = await evaluate(`(async () => {
    const box = document.createElement('div'); document.body.appendChild(box)
    const dp = RU.DirPicker(box, { initialDriveId: 3, initialParentId: 'big_dir', initialLabel: '/大目录', recent: false })
    await dp.ready
    const first = [...box.querySelectorAll('.dp-list .entry .name')].map(n => n.textContent)
    const moreText1 = box.querySelector('.dp-more-btn') ? box.querySelector('.dp-more-btn').textContent : ''
    // 未加载完时切「时间 最新」：向后端带 order_by=modified_at&order_dir=desc 重拉首页
    const sel = box.querySelector('.dp-sort')
    sel.value = 'time_desc'
    sel.dispatchEvent(new Event('change', { bubbles: true }))
    const wait = async fn => { const end = Date.now() + 4000; while (!fn()) { if (Date.now() > end) throw Error('t'); await new Promise(r => setTimeout(r, 20)) } }
    await wait(() => box.querySelector('.dp-list .entry .name') && box.querySelector('.dp-list .entry .name').textContent === 'C-New')
    const afterSort = [...box.querySelectorAll('.dp-list .entry .name')].map(n => n.textContent)
    // 点「加载更多」追加第 2 页后，分页按钮消失
    box.querySelector('.dp-more-btn').click()
    await wait(() => box.querySelectorAll('.dp-list .entry').length === 3 && !box.querySelector('.dp-more-btn'))
    const afterMore = [...box.querySelectorAll('.dp-list .entry .name')].map(n => n.textContent)
    dp.destroy(); box.remove()
    return { first, moreText1, afterSort, afterMore }
  })()`)
  assert.deepEqual(pagedStats.first, ['A-Old', 'B-Mid'])
  assert.match(pagedStats.moreText1, /加载更多.*2/)
  assert.deepEqual(pagedStats.afterSort, ['C-New', 'B-Mid'])
  assert.deepEqual(pagedStats.afterMore, ['C-New', 'B-Mid', 'A-Old'])
  assert(calls.some(c => c.path.includes('/drives/3/browse?parent_id=big_dir') && c.path.includes('order_by=modified_at') && c.path.includes('order_dir=desc')))
  assert(calls.some(c => c.path.includes('/drives/3/browse?parent_id=big_dir') && c.path.includes('page_token=2') && c.path.includes('order_by=modified_at')))

  await command('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true })
  assert.equal(await evaluate('document.documentElement.scrollWidth <= window.innerWidth'), true)
  await command('Emulation.setDeviceMetricsOverride', { width: 800, height: 900, deviceScaleFactor: 1, mobile: false })

  // ── 主页：群组 Tab（角标 / 已读 / 告警 / 搜索筛选 / 详情勾选秒存 / 编辑 / 换文件 / 发布 / 认领保种 / 连载 / 我的保种） ──
  const waitFor = async (fn, what) => {
    const end = Date.now() + 6000
    while (!fn()) { if (Date.now() > end) throw new Error('wait timed out: ' + what); await new Promise(r => setTimeout(r, 30)) }
  }
  const noImg = async () => assert.equal(await evaluate(`document.querySelectorAll('#groups-root img').length`), 0)
  const setCheck = (sel, on) => evaluate(`(() => { const c = document.querySelector(${JSON.stringify(sel)}); c.checked = ${on}; c.dispatchEvent(new Event('change', { bubbles: true })) })()`)
  const setSelect = (sel, v) => evaluate(`(() => { const s = document.querySelector(${JSON.stringify(sel)}); s.value = ${JSON.stringify(v)}; s.dispatchEvent(new Event('change', { bubbles: true })) })()`)
  const postCount = n => `document.querySelectorAll('#groups-root [data-post]').length === ${n}`
  const dlgClosed = what => until(`document.querySelector('#g-dlg').classList.contains('hidden')`, what)

  await click('.tab[data-tab=groups]')
  await until(postCount(2), 'group posts')
  // 群资源工具栏布局：发布按钮行不能与首条资源卡片重叠
  const toolbarGap = await evaluate(`(() => {
    const acts = document.querySelector('.posts-actions').getBoundingClientRect()
    const first = document.querySelector('#g-posts .card').getBoundingClientRect()
    return first.top - acts.bottom
  })()`)
  assert(toolbarGap >= 8, 'expected .posts-actions separated from first post card by >= 8px, got ' + toolbarGap)
  assert.match(await text('#g-list'), /<img src=x/)
  // 2.19 角标：资源列表加载成功后 mark-read，未读角标消失；待审角标保留；恶意 unread_count 不出角标
  await until(`!document.querySelector('#g-list [data-badge=unread]')`, 'mark-read clears unread badge')
  assert(lastCall('POST', '/groups/gA1/mark-read'))
  assert.match(await text('#g-list [data-gid="gA1"] [data-badge=pending]'), /1 人待审/)
  assert(await evaluate(`!document.querySelector('#g-list [data-gid="gB2"] [data-badge]')`))
  // P0-01：恶意计数字段（invalid_reports / saved_count）按数字处理，绝不进 HTML
  assert(await evaluate(`!document.querySelector('[data-post="p1"] .badge.err')`))
  assert.match(await text('[data-post="p2"] [data-saved=partial]'), /已存 0\/5（约）/)
  // M3 本地告警：连载 + 保种异常成员，全部纯文本
  await until(`!document.querySelector('#g-alerts').classList.contains('hidden')`, 'group alerts')
  assert.match(await text('#g-alerts'), /连载同步.*#2 连载剧：源目录不见了 <img src=x/)
  assert.match(await text('#g-alerts [data-alert=provider_misbehaving]'), /保种异常成员.*成员 坏种子 <img src=x.*0 次：应答异常 <img src=x/)
  await noImg()
  // 别人发的资源可认领；自己发的连载有同步 / 编辑 / 换文件按钮、没有认领
  assert(await evaluate(`!!document.querySelector('[data-post="p1"] [data-p=claim]')`))
  assert(await evaluate(`!document.querySelector('[data-post="p1"] [data-p=series-sync]')`))
  assert(await evaluate(`!document.querySelector('[data-post="p1"] [data-p=edit]')`))
  assert(await evaluate(`!!document.querySelector('[data-post="p2"] [data-p=series-sync]')`))
  assert(await evaluate(`!!document.querySelector('[data-post="p2"] [data-p=edit]') && !!document.querySelector('[data-post="p2"] [data-p=files]')`))
  assert(await evaluate(`!document.querySelector('[data-post="p2"] [data-p=claim]')`))
  await click('#g-alerts [data-g=clear-alerts]')
  await until(`document.querySelector('#g-alerts').classList.contains('hidden')`, 'alerts cleared')
  assert(lastCall('DELETE', '/groups/gA1/alerts'))

  // 2.19 文件名搜索（后端 q，命中文件名展示在卡片下方，恶意文件名纯文本）
  await setValue('#gp-q', 'disc1')
  await until(postCount(1) + ` && document.querySelector('[data-post="p1"] [data-matched]')`, 'file-name search')
  assert.match(lastCall('GET', '/groups/gA1/posts?').path, /q=disc1/)
  assert.match(await text('[data-post="p1"] [data-matched]'), /nature <img src=x.*ocean\.mkv/)
  await noImg()
  await setValue('#gp-q', '')
  await until(postCount(2), 'search cleared')
  // 发布者筛选（author）
  await until(`document.querySelector('#gp-author option[value="mMe"]')`, 'author options')
  await setSelect('#gp-author', 'mMe')
  await until(postCount(1) + ` && document.querySelector('[data-post="p2"]')`, 'author filter')
  assert.match(lastCall('GET', '/groups/gA1/posts?').path, /author=mMe/)
  await setSelect('#gp-author', '')
  await until(postCount(2), 'author cleared')
  // 仅看在线保种（online_only）
  await setCheck('#gp-online', true)
  await until(postCount(1) + ` && document.querySelector('[data-post="p1"]')`, 'online filter')
  assert.match(lastCall('GET', '/groups/gA1/posts?').path, /online_only=true/)
  await setCheck('#gp-online', false)
  await until(postCount(2), 'online cleared')
  // 群资源排序（时间 / 名称 / 大小 / 保种，纯前端即时排序，零额外请求）
  const gpIds = () => evaluate(`[...document.querySelectorAll('#g-posts [data-post]')].map(el => el.getAttribute('data-post'))`)
  assert.deepEqual(await gpIds(), ['p1', 'p2'])
  const gpSortMark = calls.length
  await setSelect('#gp-sort', 'time_desc')
  assert.deepEqual(await gpIds(), ['p2', 'p1'])
  await setSelect('#gp-sort', 'time_asc')
  assert.deepEqual(await gpIds(), ['p1', 'p2'])
  await setSelect('#gp-sort', 'size_desc')
  assert.deepEqual(await gpIds(), ['p2', 'p1'])
  await setSelect('#gp-sort', 'size_asc')
  assert.deepEqual(await gpIds(), ['p1', 'p2'])
  await setSelect('#gp-sort', 'seeders_desc')
  assert.deepEqual(await gpIds(), ['p1', 'p2'])
  await setSelect('#gp-sort', 'name_desc')
  assert.deepEqual(await gpIds(), ['p2', 'p1'])
  await setSelect('#gp-sort', 'default')
  assert.deepEqual(await gpIds(), ['p1', 'p2'])
  assert.equal(calls.length, gpSortMark, 'group post sort should not make extra requests')

  // 资源详情（GET /posts/{pid}）→ 目录树勾选部分文件 → selected_item_ids / selected_empty_dirs
  await click('[data-post="p1"] [data-p=detail]')
  await until(`document.querySelector('#g-dlg input[data-id="2"]') && document.querySelector('#gd-pick .dp-list .entry')`, 'post detail tree')
  assert(lastCall('GET', '/groups/gA1/posts/p1'))
  const treeLayout = await evaluate(`(() => {
    const tree = document.querySelector('#gd-tree')
    const dirNode = tree.querySelector('.node.dir-node')
    const dirStyle = getComputedStyle(dirNode)
    const nameRect = dirNode.querySelector('.name').getBoundingClientRect()
    const size = dirNode.querySelector('.size')
    const sizeRect = size.getBoundingClientRect()
    const sizeStyle = getComputedStyle(size)
    const childNodes = [...tree.querySelectorAll('.node')].filter((n) => parseFloat(getComputedStyle(n).paddingLeft) >= 18)
    const allLabelStyle = getComputedStyle(document.querySelector('#gd-all').parentElement)
    return {
      hasTree: tree.classList.contains('tree'),
      display: dirStyle.display,
      gap: parseFloat(dirStyle.columnGap),
      nameSizeGap: sizeRect.left - nameRect.right,
      sizeWhiteSpace: sizeStyle.whiteSpace,
      rowHeight: Math.round(dirNode.getBoundingClientRect().height),
      indentedCount: childNodes.length,
      allLabelMarginTop: allLabelStyle.marginTop,
    }
  })()`)
  assert.equal(treeLayout.hasTree, true)
  assert.equal(treeLayout.display, 'flex')
  assert(treeLayout.gap >= 6, 'expected .node.dir columnGap >= 6, got ' + treeLayout.gap)
  assert(treeLayout.nameSizeGap >= 6, 'expected gap between .name and .size >= 6, got ' + treeLayout.nameSizeGap)
  assert.equal(treeLayout.sizeWhiteSpace, 'nowrap')
  assert.equal(treeLayout.rowHeight, 28, 'expected fixed virtual row height 28px, got ' + treeLayout.rowHeight)
  assert(treeLayout.indentedCount >= 3, 'expected nested rows indented >= 18px, got ' + treeLayout.indentedCount)
  assert.equal(treeLayout.allLabelMarginTop, '0px')
  assert.match(await text('#gd-count'), /已选 3 \/ 3/)
  await evaluate(`document.querySelector('#g-dlg input[data-id="2"]').click()`)
  assert.match(await text('#gd-count'), /已选 2 \/ 3/)
  await noImg()
  await evaluate(`document.querySelector('#gd-pick .dp-list .entry').click()`)
  await until(`document.querySelector('#gd-pick .dp-crumbs').textContent.includes('Inbox')`, 'detail target dir')
  await click('#g-dlg [data-g=detail-save]')
  await dlgClosed('detail save')
  const dsave = lastCall('POST', '/groups/gA1/posts/p1/save').body
  assert.equal(dsave.drive_id, 2)
  assert.equal(dsave.parent_id, '50')
  assert.deepEqual(dsave.selected_item_ids, ['1', '3'])
  assert.deepEqual(dsave.selected_empty_dirs, ['Show/Extras'])

  // 作者编辑卡片（PATCH：只提交改动字段）
  await until(`document.querySelector('[data-post="p2"] [data-p=edit]')`, 'edit button')
  await click('[data-post="p2"] [data-p=edit]')
  await until(`document.querySelector('#ge-title')`, 'edit dialog')
  assert.equal(await evaluate(`document.querySelector('#ge-title').value`), '连载剧')
  await setValue('#ge-title', '连载剧 S2')
  await click('#g-dlg [data-g=edit-save]')
  await dlgClosed('edit saved')
  assert.deepEqual(lastCall('PATCH', '/groups/gA1/posts/p2').body, { title: '连载剧 S2' })
  // 作者更换文件：按原选择重新扫描 + 更新说明（PUT /posts/{pid}/files）
  await until(`document.querySelector('[data-post="p2"] [data-p=files]')`, 'files button')
  await click('[data-post="p2"] [data-p=files]')
  await until(`document.querySelector('#gf-sum')`, 'files dialog')
  await setValue('#gf-sum', '新增第 6 集')
  await click('#g-dlg [data-g=files-rescan]')
  await dlgClosed('files rescan')
  assert.deepEqual(lastCall('PUT', '/groups/gA1/posts/p2/files').body, { change_summary: '新增第 6 集' })

  // P2-05：标签按 Unicode 码点截断（Emoji 等非 BMP 字符不提前截断、不劈开代理对），截断后再去重
  const EMOJI32 = '\u{1F600}'.repeat(32)
  await until(`document.querySelector('[data-post="p2"] [data-p=edit]')`, 'edit button (emoji tags)')
  await click('[data-post="p2"] [data-p=edit]')
  await until(`document.querySelector('#ge-tags')`, 'edit dialog (emoji tags)')
  await setValue('#ge-tags', EMOJI32 + '\u{1F600} ' + EMOJI32 + ' 4K')
  await click('#g-dlg [data-g=edit-save]')
  await dlgClosed('emoji tags saved')
  assert.deepEqual(lastCall('PATCH', '/groups/gA1/posts/p2').body.tags, [EMOJI32, '4K'])

  // P2-06：旧弹窗的请求晚到时，不能关闭用户新打开的弹窗，也不能把错误写进新弹窗
  const lateSleep = ms => new Promise(r => setTimeout(r, ms))
  const lateUntil = async (fn, what) => {
    const end = Date.now() + 6000
    while (!fn()) { if (Date.now() > end) throw new Error('wait timed out: ' + what); await lateSleep(30) }
  }
  const lateEditPath = '/groups/gA1/posts/p2'
  const openLateEdit = async (title, what) => {
    await until(`document.querySelector('[data-post="p2"] [data-p=edit]')`, what + ' edit button')
    await click('[data-post="p2"] [data-p=edit]')
    await until(`document.querySelector('#ge-title')`, what + ' edit dialog')
    await setValue('#ge-title', title)
  }
  for (const failure of [false, true]) {
    const what = failure ? 'late failure' : 'late success'
    const release = hold('PATCH', lateEditPath)
    await openLateEdit('晚到请求 ' + what, what)
    const mark = calls.length
    await click('#g-dlg [data-g=edit-save]')
    await lateUntil(() => calls.slice(mark).some(c => c.method === 'PATCH' && c.path === lateEditPath), what + ' sent')
    await click('#g-dlg [data-g=dlg-close]')
    await dlgClosed(what + ' manual close')
    await openLateEdit('新弹窗正在输入', what + ' new dialog')
    const msgMark = await evaluate(`window.__msgs.length`)
    release(failure ? { status: 409, body: { detail: '旧请求失败-LATE' } } : undefined)
    if (!failure) {
      await until(`window.__msgs.slice(${msgMark}).some(m => m.type === 'plugin.toast' && JSON.stringify(m.payload || {}).includes('资源卡片已更新'))`, what + ' toast')
    }
    await lateSleep(500)
    assert.equal(await evaluate(`document.querySelector('#g-dlg').classList.contains('hidden')`), false, what + '：新弹窗被旧请求关闭')
    assert.equal(await evaluate(`document.querySelector('#ge-title').value`), '新弹窗正在输入', what + '：新弹窗输入丢失')
    assert.doesNotMatch(await text('#g-dlg-msg'), /旧请求失败-LATE/, what + '：旧请求错误写进了新弹窗')
    await click('#g-dlg [data-g=dlg-close]')
    await dlgClosed(what + ' cleanup')
  }

  // ⑧：renderDetail() 重建视图时必须关闭旧弹窗；旧弹窗晚到的清单回调（dlgLive = live(t) + dlgSeq）
  // 不能写进重建后的视图或用户新打开的弹窗
  {
    const what = '⑧ renderDetail'
    const detailPath = '/groups/gA1/posts/p1'
    const release = hold('GET', detailPath)
    const mark = calls.length
    await until(`document.querySelector('[data-post="p1"] [data-p=detail]')`, what + ' detail button')
    await click('[data-post="p1"] [data-p=detail]')
    await until(`document.querySelector('#gd-info')`, what + ' detail dialog')
    await lateUntil(() => calls.slice(mark).some(c => c.method === 'GET' && c.path === detailPath), what + ' detail sent')
    assert.equal(holds.has('GET ' + detailPath), false, what + '：详情请求未被压住（路径不匹配）')
    // 切回群组页：loadGroups() → renderDetail()，期间没有任何显式 closeDialog()
    await evaluate(`window.RUGroups.show()`)
    await dlgClosed(what + ' closes stale dialog')
    assert.equal(await evaluate(`!!document.querySelector('#gd-tree, #gd-info')`), false, what + '：旧详情弹窗残留在新视图上')
    await openLateEdit('⑧ 新弹窗正在输入', what + ' new dialog')
    release()
    await lateUntil(() => !holds.has('GET ' + detailPath), what + ' released')
    await lateSleep(500)
    assert.equal(await evaluate(`document.querySelector('#g-dlg').classList.contains('hidden')`), false, what + '：新弹窗被旧回调关闭')
    assert.equal(await evaluate(`document.querySelector('#ge-title').value`), '⑧ 新弹窗正在输入', what + '：新弹窗输入丢失')
    assert.equal(await evaluate(`!!document.querySelector('#g-dlg input[data-id], #gd-tree, #gd-count')`), false, what + '：旧清单写进了新弹窗')
    await click('#g-dlg [data-g=dlg-close]')
    await dlgClosed(what + ' cleanup')
  }

  // 从已有分享发布（GET /shares → POST /posts/from-share）
  await until(`document.querySelector('[data-g=publish-share]')`, 'publish-share button')
  await click('[data-g=publish-share]')
  await until(`document.querySelector('input[name="gfs-pick"]')`, 'shares in dialog')
  assert.match(await text('#gfs-list'), /Show <img src=x/)
  await setValue('#gfs-title', '复用分享')
  await setValue('#gfs-tags', '纪录片, 4K，纪录片')
  await click('#g-dlg [data-g=from-share-go]')
  await dlgClosed('from-share publish')
  assert.deepEqual(lastCall('POST', '/groups/gA1/posts/from-share').body,
    { share_id: 'aB3k9Xm2Qp7Z', title: '复用分享', description: '', tags: ['纪录片', '4K'], is_series: false })
  // 群内直接发布（选网盘文件 → POST /posts）
  await until(`document.querySelector('[data-g=publish]')`, 'publish button')
  await click('[data-g=publish]')
  await until(`document.querySelector('#gpub-pick input[data-pick]')`, 'publish picker')
  await evaluate(`document.querySelector('#gpub-pick input[data-pick]').click()`)
  await setValue('#gpub-title', '群内发布')
  await click('#g-dlg [data-g=publish-go]')
  await dlgClosed('in-group publish')
  const inPub = calls.filter(c => c.method === 'POST' && c.path === '/groups/gA1/posts').pop().body
  assert.deepEqual(inPub.items, [{ id: '50', name: 'Inbox', is_dir: true, parent_id: '0' }])
  assert.equal(inPub.drive_id, 2)
  assert.equal(inPub.parent_id, '0')
  assert.equal(inPub.title, '群内发布')
  await until(postCount(2), 'posts after publish')
  await noImg()

  // 认领保种：根目录 0 被前端拦截（不发请求）；进入子目录后认领，读 {matched, total, seeding}
  await click('[data-post="p1"] [data-p=claim]')
  await until(`document.querySelector('[data-post="p1"] .g-claim .dp-list .entry')`, 'claim picker')
  await click('[data-post="p1"] [data-p=claim-go]')
  await until(`document.querySelector('#g-msg').textContent.includes('不能认领整个网盘根目录')`, 'claim root rejected')
  assert.equal(calls.filter(c => c.path.endsWith('/seed/claim')).length, 0)
  await evaluate(`document.querySelector('[data-post="p1"] .g-claim .dp-list .entry').click()`)
  await until(`document.querySelector('[data-post="p1"] .g-claim .dp-crumbs').textContent.includes('Inbox')`, 'claim dir')
  await click('[data-post="p1"] [data-p=claim-go]')
  await until(`document.querySelectorAll('#groups-root [data-post]').length === 2 && document.querySelector('[data-post="p1"] .g-claim').classList.contains('hidden')`, 'claim done')
  assert.deepEqual(lastCall('POST', '/groups/gA1/posts/p1/seed/claim').body, { drive_id: 2, folder_id: '50' })
  // 2.1：seeding 为整型、paused 为布尔；未暂停 → 「开始保种」
  const toastHas = (s) => `window.__msgs.some(m => m.type === 'plugin.toast' && JSON.stringify(m.payload || {}).includes(${JSON.stringify(s)}))`
  await until(toastHas('开始保种'), 'claim toast seeding')
  // 已有保种映射处于暂停：再次认领成功匹配，必须提示暂停状态而不是「开始保种」
  state.seeds.find(e => e.post_id === 'p1').paused = true
  const toastMark = await evaluate(`window.__msgs.length`)
  await click('[data-post="p1"] [data-p=claim]')
  await until(`document.querySelector('[data-post="p1"] .g-claim .dp-list .entry')`, 'claim picker 2')
  await evaluate(`document.querySelector('[data-post="p1"] .g-claim .dp-list .entry').click()`)
  await until(`document.querySelector('[data-post="p1"] .g-claim .dp-crumbs').textContent.includes('Inbox')`, 'claim dir 2')
  await click('[data-post="p1"] [data-p=claim-go]')
  await until(`window.__msgs.slice(${toastMark}).some(m => m.type === 'plugin.toast' && JSON.stringify(m.payload || {}).includes('暂停状态'))`, 'claim toast paused')
  assert.equal(await evaluate(`window.__msgs.slice(${toastMark}).some(m => m.type === 'plugin.toast' && JSON.stringify(m.payload || {}).includes('开始保种'))`), false)
  assert.match(await evaluate(`JSON.stringify(window.__msgs.slice(${toastMark}).filter(m => m.type === 'plugin.toast').map(m => m.payload))`), /恢复保种后生效/)
  state.seeds.find(e => e.post_id === 'p1').paused = false
  await until(`document.querySelectorAll('#groups-root [data-post]').length === 2 && document.querySelector('[data-post="p1"] .g-claim').classList.contains('hidden')`, 'claim done 2')

  await click('[data-post="p2"] [data-p=series-sync]')
  await until(`document.querySelector('[data-post="p2"] [data-p=series-sync]') && !document.querySelector('[data-post="p2"] [data-p=series-sync]').disabled`, 'series sync')
  assert(lastCall('POST', '/groups/gA1/posts/p2/sync'))
  // 旧宿主（Hook 与定时均不支持）：点「同步设置」弹出提示且不展示保存按钮，绝不发 PUT
  await click('[data-post="p2"] [data-p=auto-sync]')
  await until(`document.querySelector('#gsync-auto') && document.querySelector('#gsync-poll')`, 'sync cfg dlg old')
  assert(lastCall('GET', '/groups/gA1/posts/p2/sync'))
  assert.equal(await evaluate(`document.querySelector('#gsync-auto').disabled`), true)
  assert.equal(await evaluate(`document.querySelector('#gsync-poll').disabled`), true)
  assert.equal(await evaluate(`!document.querySelector('[data-g=sync-cfg-save]')`), true)
  assert.equal(lastCall('PUT', '/groups/gA1/posts/p2/sync-config'), undefined)
  await click('[data-g=dlg-close]')
  await until(`document.querySelector('#g-dlg').classList.contains('hidden')`, 'sync cfg close old')

  // 新宿主（支持实时 + 定时）：独立打开定时 12h 并关闭实时同步
  state.syncStatus = { supported: true, poll_supported: true, auto_sync: true, poll_interval: 21600, has_selection: true }
  await click('[data-post="p2"] [data-p=auto-sync]')
  await until(`document.querySelector('[data-g=sync-cfg-save]')`, 'sync cfg dlg new')
  assert.equal(await evaluate(`document.querySelector('#gsync-auto').checked`), true)
  assert.equal(await evaluate(`document.querySelector('#gsync-poll').checked`), true)
  assert.equal(await evaluate(`document.querySelector('#gsync-poll-int').value`), '21600')
  await setCheck('#gsync-auto', false)
  await setSelect('#gsync-poll-int', '43200')
  await click('[data-g=sync-cfg-save]')
  await until(`document.querySelector('#g-dlg').classList.contains('hidden')`, 'sync cfg saved')
  assert.deepEqual(lastCall('PUT', '/groups/gA1/posts/p2/sync-config').body, { auto_sync: false, poll_interval: 43200 })
  state.syncStatus = null

  await click('#g-views [data-view=seeds]')
  await until(`document.querySelector('#g-seeds [data-seed="p1"]')`, 'my seeds')
  assert.match(await text('#g-seeds'), /#1 纪录片 <img src=x/)
  assert.match(await text('#g-seeds'), /保种中/)
  await click('#g-seeds [data-s=pause]')
  await until(`document.querySelector('#g-seeds [data-s=resume]')`, 'seed paused')
  assert.match(await text('#g-seeds'), /已暂停/)
  assert(lastCall('PUT', '/groups/gA1/posts/p1/seed/paused?paused=true'))
  await click('#g-seeds [data-s=remove]')
  await until(`document.querySelector('#g-seeds .empty-state')`, 'seed removed')
  assert(lastCall('DELETE', '/groups/gA1/posts/p1/seed'))
  await noImg()

  // 成员与邀请：恶意 used_count / max_uses / online 纯文本化；长期邀请 ttl_seconds=0；踢人弹窗可取消作废邀请码
  await click('#g-views [data-view=members]')
  await until(`document.querySelector('[data-inv="inv1"]') && document.querySelector('[data-mid="mOther"]')`, 'members view')
  assert.match(await text('[data-inv="inv1"]'), /已用 0 \/ 不限 · 长期有效/)
  // 恶意 online（非 true）不出「在线」徽标（注意「正常」状态徽标本身也是 badge ok，不能用 .badge.ok 判断）
  assert(await evaluate(`!document.querySelector('[data-mid="mOther"]').textContent.includes('在线')`))
  assert.match(await text('[data-mid="mPend"]'), /申请备注：备注 <img src=x/)
  await noImg()
  await setSelect('#gi-ttl', '0')
  await click('[data-g=invite]')
  await until(`document.querySelector('#gi-result input')`, 'invite created')
  assert.deepEqual(lastCall('POST', '/groups/gA1/invites').body, { max_uses: 1, ttl_seconds: 0 })
  await click('[data-mid="mOther"] [data-m=kick]')
  await until(`document.querySelector('#gk-revoke')`, 'kick dialog')
  assert.deepEqual(await evaluate(`[document.querySelector('#gk-revoke').checked, document.querySelector('#gk-del').checked]`), [true, false])
  await noImg()
  await setCheck('#gk-revoke', false)
  await click('#g-dlg [data-g=kick-go]')
  await dlgClosed('kick done')
  assert.deepEqual(lastCall('POST', '/groups/gA1/members/mOther/kick').body, { delete_posts: false, revoke_invite: false })

  // P0-02 回归：群已开启入群审批；设置页等 GET /groups/{gid} 加载后才可保存；只改公告时 PATCH 只含 announcement
  await click('#g-views [data-view=settings]')
  await until(`document.querySelector('[data-g=policy]') && !document.querySelector('[data-g=policy]').disabled`, 'policy loaded')
  assert(calls.some(c => c.method === 'GET' && c.path === '/groups/gA1'))
  assert.deepEqual(await evaluate(`[document.querySelector('#gp-approval').checked, document.querySelector('#gp-invite').checked, document.querySelector('#gp-max').value]`), [true, false, '100'])
  assert.match(await text('#g-body'), /移出成员后不会轮换群密钥/)
  assert.match(await text('#g-body'), /网页端的页面代码由对应 Relay 下发/)
  await setValue('#gp-ann', '新公告')
  await click('[data-g=policy]')
  await waitFor(() => state.patches.length === 1, 'policy patch')
  assert.deepEqual(state.patches[0], { announcement: '新公告' })
  assert.equal(state.groupInfo.require_approval, true)
  await until(`document.querySelector('#gp-ann') && document.querySelector('#gp-ann').value === '新公告' && !document.querySelector('[data-g=policy]').disabled`, 'settings reloaded')
  await click('[data-g=policy]')                                  // 无改动：不发 PATCH
  await new Promise(r => setTimeout(r, 300))
  assert.equal(state.patches.length, 1)
  // 群设置 → 本群默认秒存目录：默认收起选择器并明确展示当前状态；支持多网盘 19 位长目录 ID；
  // 选择目录保存后自动收起并展示已保存路径；修改目录时直接进入原已保存路径；帖子卡片/详情联动默认目录禁用态；
  // 保存期间锁定表单；关闭重开选择器旧回调不污染；过期失败请求不弹 Toast；原网盘失效时强制显式重选；XSS & 375px 安全
  assert.match(await text('#gs-def-status'), /未设置/)
  assert.equal(await evaluate(`document.querySelector('#gs-picker-wrap').classList.contains('hidden')`), true)
  // P2-05：未设置默认目录时，帖子卡片与详情弹窗里的「存到本群默认目录」禁用
  await click('#g-views [data-view=posts]')
  await until(postCount(2), 'posts check unset default save btn')
  await click('[data-post="p1"] [data-p=save]')
  await until(`document.querySelector('[data-post="p1"] [data-p=save-default]')`, 'post save panel unset')
  assert.equal(await evaluate(`document.querySelector('[data-post="p1"] [data-p=save-default]').disabled`), true)
  await click('[data-post="p1"] [data-p=detail]')
  await until(`document.querySelector('#g-dlg [data-g=detail-save-default]')`, 'detail unset default btn')
  assert.equal(await evaluate(`document.querySelector('#g-dlg [data-g=detail-save-default]').disabled`), true)
  await click('#g-dlg [data-g=dlg-close]')
  await dlgClosed('detail unset close')
  await click('#g-views [data-view=settings]')
  await until(`document.querySelector('#gs-def-status') && document.querySelector('[data-g=policy]') && !document.querySelector('[data-g=policy]').disabled`, 'back to settings')

  // 在第二个网盘选择多级目录（19 位长目录 ID）并点「设为默认目录」
  const waitGsDir = name => until(`document.querySelector('#gs-picker .entry .name')?.textContent === ${JSON.stringify(name)}`, 'gs dir ' + name)
  await click('[data-g=def-pick]')
  await waitGsDir('Inbox')
  await setSelect('#gs-picker .dp-drive', '3')
  await waitGsDir('影视')
  await click('#gs-picker .entry')
  await waitGsDir('电影')
  await click('#gs-picker .entry')
  await waitGsDir('新片')
  assert.match(await text('#gs-picker .dp-current'), /当前选中：备用115 \/影视\/电影/)
  await click('[data-g=def-save]')
  await until(`document.querySelector('#gs-picker-wrap').classList.contains('hidden') && document.querySelector('#gs-def-path')`, 'default dir saved and collapsed')
  assert.equal(await text('#gs-def-path'), '备用115 /影视/电影')
  assert.match(await text('#gs-def-status'), /已设置/)
  assert.match(await text('#gs-local-msg'), /本机设置已保存，当前默认目录：备用115 \/影视\/电影/)
  assert.deepEqual(lastCall('PUT', '/groups/gA1/local-settings').body, {
    remote_save_enabled: false, remote_save_auto_follow: false, auto_seed: false, default_drive_id: 3, default_parent_id: '1234567890123456789', default_target_label: '/影视/电影',
  })

  // 切到资源页：帖子卡片与详情弹窗里「存到本群默认目录」变为可用并显示已存路径；
  // 非连载（含非法字符串 "false"）p1 不展示追更勾选框，连载 p2 首次真实秒存默认勾选自动追更并提交 enable_auto_follow=true
  state.gposts[0].card.is_series = 'false'
  await click('#g-views [data-view=posts]')
  await until(postCount(2), 'back to posts after default dir')
  await click('[data-post="p1"] [data-p=save]')
  await until(`document.querySelector('[data-post="p1"] [data-p=save-default]')`, 'post save panel enabled')
  assert.equal(await evaluate(`document.querySelector('[data-post="p1"] [data-p=save-default]').disabled`), false)
  assert.match(await text('[data-post="p1"] .g-save'), /本群默认目录：备用115 \/影视\/电影/)
  assert.equal(await evaluate(`!document.querySelector('[data-post="p1"] .g-save-follow')`), true)
  await click('[data-post="p2"] [data-p=save]')
  await until(`(() => { const b = document.querySelector('[data-post="p2"] [data-p=save-default]'); return !!b && !b.disabled })()`, 'series save panel')
  assert.equal(await evaluate(`!!document.querySelector('[data-post="p2"] .g-save-follow')?.checked`), true)
  await click('[data-post="p2"] [data-p=save-default]')
  await waitFor(() => !!lastCall('POST', '/groups/gA1/posts/p2/save'), 'series default save with auto follow')
  assert.equal(lastCall('POST', '/groups/gA1/posts/p2/save').body.enable_auto_follow, true)
  // 详情弹窗：非连载（含 "false"）p1 无 #gd-follow；连载 p2 默认勾选 #gd-follow，取消勾选文件 #3 后
  // 同时提交 selected_item_ids=['1','2']、expected_revision=3 与 enable_auto_follow=true
  await click('[data-post="p1"] [data-p=detail]')
  await until(`document.querySelector('#g-dlg [data-g=detail-save-default]')`, 'non-series detail opened')
  assert.equal(await evaluate(`!document.querySelector('#gd-follow')`), true)
  await click('#g-dlg [data-g=dlg-close]')
  await dlgClosed('non-series detail closed')
  delete state.gposts[0].card.is_series
  await click('[data-post="p2"] [data-p=detail]')
  await until(`document.querySelector('#gd-follow') && document.querySelector('#gd-tree input[data-id="3"]')`, 'detail tree and follow checkbox')
  assert.equal(await evaluate(`document.querySelector('#gd-follow').checked`), true)
  await evaluate(`document.querySelector('#gd-tree input[data-id="3"]').click()`)
  const beforeDetailSave = calls.length
  await click('#g-dlg [data-g=detail-save-default]')
  await waitFor(() => calls.slice(beforeDetailSave).some(c => c.method === 'POST' && c.path === '/groups/gA1/posts/p2/save'), 'detail partial save with follow')
  const detailSaveBody = lastCall('POST', '/groups/gA1/posts/p2/save').body
  assert.equal(detailSaveBody.enable_auto_follow, true)
  assert.deepEqual([...detailSaveBody.selected_item_ids].sort(), ['1', '2'])
  assert.equal(detailSaveBody.expected_revision, 3)
  await dlgClosed('detail partial save closed')
  await waitFor(() => calls.slice(beforeDetailSave).some(c => c.method === 'GET' && c.path === '/groups/gA1/posts?sync=false'), 'detail refreshAfter done')
  await new Promise(r => setTimeout(r, 80))
  // P2-05 / R2-P1-04 / R2-P2-01：
  // 1) 行内打开连载面板发 GET /posts?sync=false（纯本地不触发同步），请求未返回前锁定保存按钮；
  //    关闭后重开，新请求先回 auto_follow=false，旧请求晚到返回 auto_follow=true 绝不覆盖最新未勾选状态
  const origP2Saved = state.gposts[1].saved
  const beforeInlineSync = calls.length
  const releaseStaleInline = hold('GET', '/groups/gA1/posts?sync=false')
  await click('[data-post="p2"] [data-p=save]')
  await until(`document.querySelector('[data-post="p2"] [data-p=save-go]')`, 'inline panel rendered')
  await waitFor(() => calls.slice(beforeInlineSync).some(c => c.method === 'GET' && c.path === '/groups/gA1/posts?sync=false'), 'inline local sync=false sent')
  assert.equal(calls.slice(beforeInlineSync).some(c => c.method === 'GET' && c.path === '/groups/gA1/posts'), false)
  assert.deepEqual(await evaluate(`[
    document.querySelector('[data-post="p2"] [data-p=save-go]').disabled,
    document.querySelector('[data-post="p2"] [data-p=save-default]').disabled,
  ]`), [true, true])
  // 关掉再重开，后端已变为 drive_id=3, auto_follow=false，新请求先返回解锁并同步为未勾选
  state.gposts[1].saved = { ...origP2Saved, drive_id: 3, auto_follow: false }
  await click('[data-post="p2"] [data-p=save]')
  await click('[data-post="p2"] [data-p=save]')
  await until(`document.querySelector('[data-post="p2"] .g-save-follow') && !document.querySelector('[data-post="p2"] .g-save-follow').checked && !document.querySelector('[data-post="p2"] [data-p=save-default]').disabled`, 'inline follow synced to false and unlocked')
  // 放行旧请求（带 auto_follow=true）：乱序晚到响应必须被忽略，勾选框仍为未勾选
  releaseStaleInline({ status: 200, body: { posts: [state.gposts[0], { ...state.gposts[1], saved: { ...origP2Saved, drive_id: 3, auto_follow: true } }], posts_ver: 1, warning: '' } })
  await new Promise(r => setTimeout(r, 150))
  assert.equal(await evaluate(`document.querySelector('[data-post="p2"] .g-save-follow').checked`), false)
  const beforeInlineFalse = calls.length
  await click('[data-post="p2"] [data-p=save-default]')
  await waitFor(() => calls.slice(beforeInlineFalse).some(c => c.method === 'POST' && c.path === '/groups/gA1/posts/p2/save'), 'inline save with follow=false')
  assert.equal(lastCall('POST', '/groups/gA1/posts/p2/save').body.enable_auto_follow, false)
  await click('[data-post="p2"] [data-p=detail]')
  await until(`document.querySelector('#gd-follow') && document.querySelector('#gd-tree input[data-id="1"]') && !document.querySelector('#gd-follow').checked`, 'detail follow synced to false')
  const beforeDetailFalse = calls.length
  await click('#g-dlg [data-g=detail-save-default]')
  await waitFor(() => calls.slice(beforeDetailFalse).some(c => c.method === 'POST' && c.path === '/groups/gA1/posts/p2/save'), 'detail save with follow=false')
  assert.equal(lastCall('POST', '/groups/gA1/posts/p2/save').body.enable_auto_follow, false)
  await dlgClosed('detail follow=false closed')
  // R2-P1-04：后台任务完成后 saved.auto_follow 变为 true，打开详情刷新台账后关闭，原卡片按钮同步变为「关闭追更」且点击发 enabled=false（绝不方向相反）
  state.gposts[1].saved = { ...origP2Saved, drive_id: 3, auto_follow: true }
  await click('[data-post="p2"] [data-p=detail]')
  await until(`document.querySelector('#gd-follow') && document.querySelector('#gd-follow').checked`, 'detail synced to true')
  await click('#g-dlg [data-g=dlg-close]')
  await dlgClosed('detail true closed')
  assert.equal(await text('[data-post="p2"] [data-p=follow]'), '关闭追更')
  assert.equal(await text('[data-post="p2"] .card-head .badge.follow[data-follow-tag]'), '追更中')
  assert.equal(await evaluate(`document.querySelector('[data-post="p2"] [data-p=follow]').getAttribute('data-next-follow')`), '0')
  const beforeFollowClick = calls.length
  await click('[data-post="p2"] [data-p=follow]')
  await waitFor(() => calls.slice(beforeFollowClick).some(c => c.method === 'PUT' && c.path === '/groups/gA1/posts/p2/auto-follow?enabled=false'), 'follow button matches text and sends false')
  await waitFor(() => calls.slice(beforeFollowClick).some(c => c.method === 'GET' && c.path === '/groups/gA1/posts?sync=false'), 'follow refreshAfter done')
  await until(`!document.querySelector('[data-post="p2"] .card-head [data-follow-tag]')`, 'follow badge removed')
  await new Promise(r => setTimeout(r, 80))

  // R3-P2-03：未保存卡片 p1 在后台完成首次部分保存并开启追更后，打开详情刷新并关闭，卡片整组按钮完整同步（出现增量/关闭追更/清除已存，移除标记已存）；反向恢复未保存也同步移除
  const origP1Saved = state.gposts[0].saved
  assert.equal(await evaluate(`!!document.querySelector('[data-post="p1"] [data-p=mark]') && !document.querySelector('[data-post="p1"] [data-p=follow]')`), true)
  state.gposts[0].saved = { saved: true, status: 'partial', saved_count: 1, total: 3, count_exact: true, drive_id: 3, target_label: '/影视', auto_follow: true }
  await click('[data-post="p1"] [data-p=detail]')
  await until(`document.querySelector('#gd-tree input[data-id="1"]')`, 'p1 detail loaded after save')
  await click('#g-dlg [data-g=dlg-close]')
  await dlgClosed('p1 detail closed after save')
  assert.equal(await evaluate(`!document.querySelector('[data-post="p1"] [data-p=mark]') && !!document.querySelector('[data-post="p1"] [data-p=unmark]') && !!document.querySelector('[data-post="p1"] [data-p=inc]')`), true)
  assert.equal(await text('[data-post="p1"] [data-p=follow]'), '关闭追更')
  assert.equal(await evaluate(`document.querySelector('[data-post="p1"] [data-p=follow]').getAttribute('data-next-follow')`), '0')
  state.gposts[0].saved = origP1Saved
  await click('[data-post="p1"] [data-p=detail]')
  await until(`document.querySelector('#gd-tree input[data-id="1"]')`, 'p1 detail loaded after clear')
  await click('#g-dlg [data-g=dlg-close]')
  await dlgClosed('p1 detail closed after clear')
  assert.equal(await evaluate(`!!document.querySelector('[data-post="p1"] [data-p=mark]') && !document.querySelector('[data-post="p1"] [data-p=follow]') && !document.querySelector('[data-post="p1"] [data-p=inc]') && !document.querySelector('[data-post="p1"] [data-p=unmark]')`), true)

  // R3-P2-04：行内手动切换复选框后不提交关闭，后台追更状态翻转为 true 后重开面板，仍重新触发加载锁并同步回 true
  state.gposts[1].saved = { ...origP2Saved, drive_id: 3, auto_follow: false }
  await click('[data-post="p2"] [data-p=save]')
  await until(`document.querySelector('[data-post="p2"] .g-save-follow') && !document.querySelector('[data-post="p2"] [data-p=save-default]').disabled`, 'p2 inline ready before touch')
  await setCheck('[data-post="p2"] .g-save-follow', true)
  await setCheck('[data-post="p2"] .g-save-follow', false)
  // 关闭面板（不提交）
  await click('[data-post="p2"] [data-p=save]')
  await until(`document.querySelector('[data-post="p2"] .g-save').classList.contains('hidden')`, 'p2 inline closed after touch')
  // 后台状态变为 auto_follow=true，重开面板应重新锁定按钮并同步最新勾选值
  state.gposts[1].saved = { ...origP2Saved, drive_id: 3, auto_follow: true }
  const beforeReopen = calls.length
  const releaseReopen = hold('GET', '/groups/gA1/posts?sync=false')
  await click('[data-post="p2"] [data-p=save]')
  await waitFor(() => calls.slice(beforeReopen).some(c => c.method === 'GET' && c.path === '/groups/gA1/posts?sync=false'), 'reopen sync=false sent')
  assert.deepEqual(await evaluate(`[
    document.querySelector('[data-post="p2"] [data-p=save-go]').disabled,
    document.querySelector('[data-post="p2"] [data-p=save-default]').disabled,
  ]`), [true, true])
  releaseReopen()
  await until(`document.querySelector('[data-post="p2"] .g-save-follow').checked && !document.querySelector('[data-post="p2"] [data-p=save-default]').disabled`, 'reopen synced true and unlocked')
  await click('[data-post="p2"] [data-p=save]')
  // R4-P2-03：行内刷新 GET /posts?sync=false 返回重建卡片按钮行时，正在进行中的「增量秒存」按钮必须保持禁用
  const beforeBusyTest = calls.length
  const releaseInc = hold('POST', '/groups/gA1/posts/p2/save-incremental')
  const releaseSyncDuringInc = hold('GET', '/groups/gA1/posts?sync=false')
  await click('[data-post="p2"] [data-p=inc]')
  await waitFor(() => calls.slice(beforeBusyTest).some(c => c.method === 'POST' && c.path === '/groups/gA1/posts/p2/save-incremental'), 'inc request held')
  assert.equal(await evaluate(`document.querySelector('[data-post="p2"] [data-p=inc]').disabled`), true)
  await click('[data-post="p2"] [data-p=save]')
  await waitFor(() => calls.slice(beforeBusyTest).some(c => c.method === 'GET' && c.path === '/groups/gA1/posts?sync=false'), 'sync during inc held')
  releaseSyncDuringInc()
  await until(`!document.querySelector('[data-post="p2"] [data-p=save-go]').disabled`, 'sync during inc finished')
  assert.equal(await evaluate(`document.querySelector('[data-post="p2"] [data-p=inc]').disabled`), true)
  releaseInc()
  await until(`!document.querySelector('[data-post="p2"] [data-p=inc]').disabled`, 'inc finished and unlocked')
  await click('[data-post="p2"] [data-p=save]')
  // R5-P2-02：点击「增量秒存」请求未结束时切至群设置再返回资源列表（vseq 递增），按钮先保持禁用，请求完成后必须自动解锁
  {
    const beforeCrossView = calls.length
    const releaseCrossInc = hold('POST', '/groups/gA1/posts/p2/save-incremental')
    await click('[data-post="p2"] [data-p=inc]')
    await waitFor(() => calls.slice(beforeCrossView).some(c => c.method === 'POST' && c.path === '/groups/gA1/posts/p2/save-incremental'), 'cross-view inc held')
    await click('#g-views [data-view=settings]')
    await until(`!!document.querySelector('#gs-def-path')`, 'switched to settings during inc')
    await click('#g-views [data-view=posts]')
    await until(`!!document.querySelector('[data-post="p2"] [data-p=inc]')`, 'returned to posts during inc')
    assert.equal(await evaluate(`document.querySelector('[data-post="p2"] [data-p=inc]').disabled`), true)
    releaseCrossInc()
    await until(`!document.querySelector('[data-post="p2"] [data-p=inc]').disabled`, 'cross-view inc finished and unlocked')
  }
  state.gposts[1].saved = origP2Saved
  await click('#g-views [data-view=settings]')
  await until(`document.querySelector('#gs-def-path') && document.querySelector('[data-g=policy]') && !document.querySelector('[data-g=policy]').disabled`, 'settings reopened with saved default dir')
  assert.equal(await text('#gs-def-path'), '备用115 /影视/电影')
  assert.equal(await evaluate(`document.querySelector('#gs-picker-wrap').classList.contains('hidden')`), true)

  // P2-04：点「修改目录」直接恢复到「备用115 /影视/电影」并列出其下级目录「新片」，点「根目录」可返回根目录
  await click('[data-g=def-pick]')
  await waitGsDir('新片')
  assert.equal(await text('#gs-picker .dp-current'), '当前选中：备用115 /影视/电影')
  await click('#gs-picker .entry')
  await until(`document.querySelector('#gs-picker .dp-current').textContent === '当前选中：备用115 /影视/电影/新片'`, 'enter child of restored default')
  await click('#gs-picker .crumb[data-i="0"]')
  await waitGsDir('影视')
  // 展开选择器时点底部的「保存本机设置」：同样会把当前选中根目录一并保存并收起选择器
  await click('[data-g=local]')
  await until(`document.querySelector('#gs-picker-wrap').classList.contains('hidden') && document.querySelector('#gs-def-path').textContent === '备用115 /'`, 'save via local btn while picker open')
  assert.deepEqual(lastCall('PUT', '/groups/gA1/local-settings').body, {
    remote_save_enabled: false, remote_save_auto_follow: false, auto_seed: false, default_drive_id: 3, default_parent_id: '0', default_target_label: '/',
  })

  // P1-02：保存请求进行期间锁定所有本机设置控件（含复选框、远程追更开关、修改/清除/保存按钮），完成后解锁且不覆盖默认目录
  assert.equal(await evaluate(`document.querySelector('#gs-remote-follow').disabled`), true)
  await setCheck('#gs-remote', true)
  assert.equal(await evaluate(`document.querySelector('#gs-remote-follow').disabled`), false)
  await setCheck('#gs-remote-follow', true)
  {
    const release = hold('PUT', '/groups/gA1/local-settings')
    const mark = calls.length
    await click('[data-g=local]')
    await waitFor(() => calls.slice(mark).some(c => c.method === 'PUT' && c.path === '/groups/gA1/local-settings'), 'local put sent')
    assert.deepEqual(await evaluate(`[
      document.querySelector('#gs-remote').disabled,
      document.querySelector('#gs-remote-follow').disabled,
      document.querySelector('#gs-seed').disabled,
      document.querySelector('[data-g=local]').disabled,
      document.querySelector('[data-g=def-pick]').disabled,
      document.querySelector('[data-g=def-clear]').disabled,
    ]`), [true, true, true, true, true, true])
    release()
    await until(`document.querySelector('#gs-local-msg').textContent === '本机设置已保存' && !document.querySelector('#gs-remote').disabled`, 'toggle remote done and unlocked')
    assert.deepEqual(lastCall('PUT', '/groups/gA1/local-settings').body, { remote_save_enabled: true, remote_save_auto_follow: true, auto_seed: false })
    assert.equal(await evaluate(`document.querySelector('#gs-remote-follow').disabled`), false)
    assert.equal(await text('#gs-def-path'), '备用115 /')
  }

  // P1-01：打开选择器在子目录 /browse 尚未返回时点取消并立刻重开，旧实例晚到响应不能覆盖新实例的 .dp-current 或目录列表
  {
    await click('[data-g=def-pick]')
    await waitGsDir('影视')
    const release = hold('GET', '/drives/3/browse?parent_id=70')
    const mark = calls.length
    await click('#gs-picker .entry')
    await waitFor(() => calls.slice(mark).some(c => c.method === 'GET' && c.path === '/drives/3/browse?parent_id=70'), 'picker browse 70 held')
    await click('[data-g=def-cancel]')
    await until(`document.querySelector('#gs-picker-wrap').classList.contains('hidden')`, 'picker cancelled while loading')
    await click('[data-g=def-pick]')
    await waitGsDir('影视')
    assert.equal(await text('#gs-picker .dp-current'), '当前选中：备用115 /')
    release()
    await new Promise(r => setTimeout(r, 250))
    assert.equal(await text('#gs-picker .dp-current'), '当前选中：备用115 /')
    assert.equal(await text('#gs-picker .entry .name'), '影视')
    await click('[data-g=def-cancel]')
    await until(`document.querySelector('#gs-picker-wrap').classList.contains('hidden')`, 'picker cancelled after race')
  }

  // P2-01：保存请求尚未返回时切换子页，旧请求失败不得弹出全局错误 Toast
  {
    const release = hold('PUT', '/groups/gA1/local-settings')
    const mark = calls.length
    const msgMark = await evaluate(`window.__msgs.length`)
    await click('[data-g=local]')
    await waitFor(() => calls.slice(mark).some(c => c.method === 'PUT' && c.path === '/groups/gA1/local-settings'), 'stale put held')
    await click('#g-views [data-view=posts]')
    await until(postCount(2), 'switched away before stale error')
    release({ status: 500, body: { detail: '旧错误-STALE' } })
    await new Promise(r => setTimeout(r, 300))
    assert.equal(await evaluate(`window.__msgs.slice(${msgMark}).some(m => JSON.stringify(m).includes('旧错误-STALE'))`), false)
  }

  // P1-R01：同群先后发出 A（保存目录）、B（清除目录），B 先返回、A 后返回时，A 不得把群缓存覆写回旧目录
  {
    await click('#g-views [data-view=settings]')
    await until(`document.querySelector('#gs-def-path')`, 'settings for P1-R01')
    const releaseA = hold('PUT', '/groups/gA1/local-settings')
    const markA = calls.length
    await click('[data-g=def-pick]')
    await waitGsDir('影视')
    await click('[data-g=def-save]')
    await waitFor(() => calls.slice(markA).some(c => c.method === 'PUT' && c.path === '/groups/gA1/local-settings'), 'P1-R01 req A held')
    // 切走再切回，触发新操作 B（清除目录）并让 B 先返回
    await click('#g-views [data-view=posts]')
    await until(postCount(2), 'P1-R01 switch away')
    await click('#g-views [data-view=settings]')
    await until(`document.querySelector('[data-g=def-clear]')`, 'P1-R01 back to settings')
    await click('[data-g=def-clear]')
    await until(`document.querySelector('#gs-local-msg').textContent.includes('已清除')`, 'P1-R01 req B cleared')
    // 放行旧请求 A（返回旧目录）：不能覆盖 B 的清除结果
    releaseA({ status: 200, body: { group_id: 'gA1', default_drive_id: 3, default_drive_name: '备用115',
      default_drive_available: true, default_parent_id: '0', default_target_label: '/' } })
    await new Promise(r => setTimeout(r, 250))
    await click('#g-views [data-view=posts]')
    await until(postCount(2), 'P1-R01 check posts after stale A')
    await click('#g-views [data-view=settings]')
    await until(`document.querySelector('#gs-def-status')`, 'P1-R01 check settings after stale A')
    assert.match(await text('#gs-def-status'), /未设置/)
  }

  // P1-R02：目录加载中或浏览失败（目录已删除）时，禁止提交保存默认目录
  {
    const releaseLoad = hold('GET', '/drives/2/browse?parent_id=0')
    const markL = calls.length
    await click('[data-g=def-pick]')
    await waitFor(() => calls.slice(markL).some(c => c.method === 'GET' && c.path === '/drives/2/browse?parent_id=0'), 'P1-R02 browse held')
    const putBefore = calls.filter(c => c.method === 'PUT' && c.path === '/groups/gA1/local-settings').length
    await click('[data-g=def-save]')
    await until(`document.querySelector('#gs-local-msg').textContent.includes('正在加载')`, 'P1-R02 block while loading')
    assert.equal(calls.filter(c => c.method === 'PUT' && c.path === '/groups/gA1/local-settings').length, putBefore)
    releaseLoad({ status: 502, body: { detail: '目录不存在' } })
    await until(`document.querySelector('#gs-picker .dp-msg').textContent.includes('目录不存在')`, 'P1-R02 browse failed')
    await click('[data-g=def-save]')
    await until(`document.querySelector('#gs-local-msg').textContent.includes('无法访问')`, 'P1-R02 block on browse error')
    assert.equal(calls.filter(c => c.method === 'PUT' && c.path === '/groups/gA1/local-settings').length, putBefore)
    await click('[data-g=def-cancel]')
    await until(`document.querySelector('#gs-picker-wrap').classList.contains('hidden')`, 'P1-R02 cancel')
  }

  // P2-R01：旧记录有非零 parent_id 但缺 target_label 时，展示「目录 #ID」且宿主无 ancestors 时仍按原 parent_id 恢复、不落盘假路径
  {
    state.noAncestors = true
    state.groups[0].default_drive_id = 3
    state.groups[0].default_drive_name = '备用115'
    state.groups[0].default_drive_available = true
    state.groups[0].default_parent_id = '1234567890123456789'
    state.groups[0].default_target_label = ''
    await click('[data-g=reload]')
    await until(`document.querySelector('#gs-def-path')`, 'P2-R01 reload')
    assert.equal(await text('#gs-def-path'), '备用115 目录 #1234567890123456789')
    await click('[data-g=def-pick]')
    await waitGsDir('新片')
    await click('[data-g=def-save]')
    await until(`document.querySelector('#gs-picker-wrap').classList.contains('hidden')`, 'P2-R01 saved')
    assert.equal(lastCall('PUT', '/groups/gA1/local-settings').body.default_parent_id, '1234567890123456789')
    assert.equal(lastCall('PUT', '/groups/gA1/local-settings').body.default_target_label, '')
    state.noAncestors = false
  }

  // P2-02 & 原网盘不可用：帖子入口禁用默认保存并告警；群设置展示「网盘不可用」；点重新选择时不自动选首个网盘
  state.groups[0].default_drive_id = 99
  state.groups[0].default_drive_name = '已删115'
  state.groups[0].default_drive_available = false
  state.groups[0].default_target_label = '/旧目录'
  await click('#g-views [data-view=posts]')
  await until(postCount(2), 'posts before unavailable reload')
  {
    const markU = calls.length
    await click('[data-g=reload]')
    await waitFor(() => calls.slice(markU).some(c => c.method === 'GET' && c.path === '/groups/gA1/posts'), 'unavailable reload posts')
    await until(postCount(2), 'reloaded with unavailable drive')
  }
  await click('[data-post="p1"] [data-p=save]')
  await until(`document.querySelector('[data-post="p1"] [data-p=save-default]')`, 'post save unavailable')
  assert.equal(await evaluate(`document.querySelector('[data-post="p1"] [data-p=save-default]').disabled`), true)
  assert.match(await text('[data-post="p1"] .g-save'), /网盘不可用/)
  await click('#g-views [data-view=settings]')
  await until(`document.querySelector('#gs-def-status') && document.querySelector('#gs-def-status').textContent.includes('网盘不可用')`, 'settings unavailable drive')
  await click('[data-g=def-pick]')
  await until(`document.querySelector('#gs-picker .dp-msg').textContent.includes('原网盘不可用')`, 'explicit drive prompt')
  assert.equal(await evaluate(`document.querySelector('#gs-picker .dp-drive').value`), '')
  const putBeforeMissing = calls.filter(c => c.method === 'PUT' && c.path === '/groups/gA1/local-settings').length
  await click('[data-g=def-save]')
  await until(`document.querySelector('#gs-local-msg').textContent.includes('请先选择可用的 115 网盘')`, 'reject unset drive')
  assert.equal(calls.filter(c => c.method === 'PUT' && c.path === '/groups/gA1/local-settings').length, putBeforeMissing)
  await setSelect('#gs-picker .dp-drive', '2')
  await waitGsDir('Inbox')
  await click('[data-g=def-cancel]')
  await until(`document.querySelector('#gs-picker-wrap').classList.contains('hidden')`, 'cancel unavailable picker')

  // 清除默认目录：状态回到未设置，并提示已开启远程秒存需设置默认目录
  await click('[data-g=def-clear]')
  await until(`document.querySelector('#gs-local-msg').textContent.includes('已清除')`, 'default dir cleared')
  assert.deepEqual(lastCall('PUT', '/groups/gA1/local-settings').body, {
    default_drive_id: null, default_parent_id: '0', default_target_label: '',
  })
  assert.match(await text('#gs-def-status'), /未设置/)
  assert.match(await text('#gs-def-status'), /已开启远程秒存/)
  // XSS 与移动端不溢出：网盘名 / 目录含恶意 HTML 纯文本渲染；375px 宽度下群设置不溢出
  state.groups[0].default_drive_id = 2
  state.groups[0].default_drive_name = '盘 ' + XSS
  state.groups[0].default_drive_available = true
  state.groups[0].default_target_label = '/目录/' + XSS
  await click('[data-g=reload]')
  await until(`document.querySelector('#gs-def-path') && document.querySelector('#gs-bot-alert')`, 'settings with xss dir')
  assert.match(await text('#gs-def-path'), /盘 <img src=x.*\/目录\/<img src=x/)
  await noImg()
  await command('Emulation.setDeviceMetricsOverride', { width: 375, height: 812, deviceScaleFactor: 1, mobile: true })
  assert.equal(await evaluate('document.documentElement.scrollWidth <= window.innerWidth'), true)
  await command('Emulation.setDeviceMetricsOverride', { width: 800, height: 900, deviceScaleFactor: 1, mobile: false })
  await click('[data-g=def-clear]')
  await until(`document.querySelector('#gs-local-msg').textContent.includes('已清除')`, 'cleanup xss dir')

  // Bot 卡片：alert / bindings 纯文本，地址脱敏 *** 原样展示
  await until(`document.querySelector('#gs-bot-alert')`, 'bot alert')
  assert.match(await text('#gs-bot-alert'), /同一个 Token 已配置了其他 API 反代 <img src=x/)
  assert.match(await text('#gs-bot'), /已绑定 0 个外部账号/)
  assert.match(await evaluate(`document.querySelector('#bt-tg-api').value`), /key=\*\*\*/)
  await noImg()

  // 已有群时，建群 / 加群 / 凭证备份默认收起，不堆在资源列表底部；通过顶部操作按钮按需展开
  assert.equal(await evaluate(`document.querySelector('#g-manage').classList.contains('hidden')`), true)
  // 建群：backup_required → 备份引导弹窗（口令 < 8 拒绝，合格后导出）
  await click('[data-g=panel][data-panel=create]')
  await until(`!document.querySelector('#g-panel-create').classList.contains('hidden')`, 'open create panel')
  await setValue('#gc-name', '新群')
  await setValue('#gc-nick', '群主')
  await click('[data-g=create]')
  await until(`document.querySelector('#gbg-pass')`, 'backup guide dialog')
  assert.match(await text('#g-dlg'), /请立即备份群主凭证/)
  await setValue('#gbg-pass', 'short')
  await click('#g-dlg [data-g=guide-export]')
  await until(`document.querySelector('#g-dlg-msg').textContent.includes('至少 8 个字符')`, 'guide short pass')
  await setValue('#gbg-pass', 'longpassword1')
  await click('#g-dlg [data-g=guide-export]')
  await until(`document.querySelector('#gbg-text').value.startsWith('{"format"')`, 'guide exported')
  assert.deepEqual(lastCall('POST', '/groups/backup/export').body, { passphrase: 'longpassword1' })
  await click('#g-dlg [data-g=dlg-close]')
  await dlgClosed('guide closed')

  // P0-05：建群口令读取后立即清空；默认 Relay 变化后绝不把旧口令跨源发送
  assert.equal(lastCall('POST', '/groups').body.create_token, undefined)
  await click('[data-g=panel][data-panel=create]')
  await until(`!document.querySelector('#g-panel-create').classList.contains('hidden')`, 'reopen create panel 2')
  await setValue('#gc-name', '新群2')
  await setValue('#gc-nick', '群主')
  await setValue('#gc-token', 'tokenA')
  await click('[data-g=create]')
  await until(`document.querySelector('#gbg-pass')`, 'backup guide dialog 2')
  assert.equal(lastCall('POST', '/groups').body.create_token, 'tokenA')        // 同一 Relay：正常发送
  // P0-05 ⑥：口令与已核验的 Relay 地址一并提交，后端固定只向该 origin 发送，杜绝检查到提交间的跨源窗口
  assert.equal(lastCall('POST', '/groups').body.relay, state.settings.relay_url)
  assert.ok(lastCall('POST', '/groups').body.relay && lastCall('POST', '/groups').body.create_token)
  assert.equal(await evaluate(`document.querySelector('#gc-token').value`), '')  // 读取后立即清空
  await click('#g-dlg [data-g=dlg-close]')
  await dlgClosed('guide closed 2')
  // 默认 Relay 在别处被改（表单记录的 origin 已过期）：提交前拦截，旧口令不发送
  const savedRelay = state.settings.relay_url
  state.settings.relay_url = 'https://relay-b.example.com'
  await click('[data-g=panel][data-panel=create]')
  await until(`!document.querySelector('#g-panel-create').classList.contains('hidden')`, 'reopen create panel 3')
  await setValue('#gc-name', '新群3')
  await setValue('#gc-nick', '群主')
  await setValue('#gc-token', 'tokenA')
  await click('[data-g=create]')
  await until(`document.querySelector('#gc-msg').textContent.includes('默认 Relay 已变更')`, 'stale relay blocks token')
  assert.equal(lastCall('POST', '/groups').body.name, '新群2')                 // 没有发出新的建群请求
  assert.equal(await evaluate(`document.querySelector('#gc-token').value`), '')
  assert.equal(await evaluate(`document.querySelector('#gc-msg').classList.contains('warn')`), true)
  // 设置页保存新的默认 Relay → RUGroups.relayChanged 立即清空口令并提示重填
  await setValue('#gc-token', 'tokenB')
  await evaluate(`RUGroups.relayChanged('https://relay-c.example.com')`)
  assert.equal(await evaluate(`document.querySelector('#gc-token').value`), '')
  assert.match(await text('#gc-msg'), /建群口令已清空/)
  state.settings.relay_url = savedRelay
  await evaluate(`RUGroups.relayChanged(${JSON.stringify(savedRelay)})`)
  await setValue('#gc-name', '')

  // 入群：key_warning 必须醒目告警，不能当普通成功
  await click('[data-g=panel][data-panel=join]')
  await until(`!document.querySelector('#g-panel-join').classList.contains('hidden')`, 'open join panel')
  await setValue('#gj-text', 'https://relay.example.com/g/gB2#i=x&k=y')
  await setValue('#gj-nick', '新人')
  await click('[data-g=join]')
  await until(`document.querySelector('#gj-msg').textContent.includes('群密钥校验异常')`, 'join key warning')
  assert.match(await text('#gj-msg'), /群密钥校验异常：群资料无法用邀请里的群密钥解密 <img src=x/)
  assert.equal(await evaluate(`document.querySelector('#gj-msg').classList.contains('err')`), true)
  // 导入备份：results[].key_warning 汇总告警
  await click('[data-g=panel][data-panel=backup]')
  await until(`!document.querySelector('#g-panel-backup').classList.contains('hidden')`, 'open backup panel')
  await evaluate(`document.querySelector('#gb-pass').value = 'longpassword1'`)
  await evaluate(`document.querySelector('#gb-text').value = '{"format":"dc115g-backup-v1"}'`)
  await click('[data-g=backup-import]')
  await until(`document.querySelector('#gb-msg').textContent.includes('密钥校验异常')`, 'import key warning')
  assert.match(await text('#gb-msg'), /1 个群密钥校验异常：影视群（密钥指纹不一致 <img src=x/)
  assert.equal(await evaluate(`document.querySelector('#gb-msg').classList.contains('err')`), true)
  await click('#g-panel-backup [data-g=panel-close]')
  await until(`document.querySelector('#g-manage').classList.contains('hidden')`, 'close backup panel')
  // 2.1：待审批群「检查审批结果」→ /refresh 带回 key_warning：先醒目告警（toast + 群提示栏），再刷新群列表
  await click('[data-gid="gC3"]')
  await until(`document.querySelector('#g-body [data-g=refresh]')`, 'pending group refresh button')
  state.refreshResult = { group_id: 'gC3', status: 'active', key_warning: '群资料无法用本机群密钥解密 ' + XSS }
  const rfMark = await evaluate(`window.__msgs.length`)
  await click('#g-body [data-g=refresh]')
  await until(`document.querySelector('#g-msg').textContent.includes('群密钥校验异常')`, 'refresh key warning')
  assert(lastCall('POST', '/groups/gC3/refresh'))
  assert.match(await text('#g-msg'), /群密钥校验异常：群资料无法用本机群密钥解密 <img src=x/)
  assert.equal(await evaluate(`document.querySelector('#g-msg').classList.contains('err')`), true)
  assert(await evaluate(`window.__msgs.slice(${rfMark}).some(m => m.type === 'plugin.toast' && JSON.stringify(m.payload || {}).includes('群密钥校验异常'))`))
  state.refreshResult = null
  await noImg()
  await shot('groups-tab')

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

  // ── 右键：发布到群组（多选群、连载置灰提示、逐个发布、失败重试） ──
  const groupMark = calls.length                    // 群组 Tab 里「群内直接发布」也发过 POST /groups/gA1/posts：只统计这之后的
  await open('/ui/share.html')
  await until(`document.querySelector('#sel-list').textContent.includes('已选 2 项')`, 'group selection')
  await click('#mode-group')
  await until(`document.querySelectorAll('input[name="g-pick"]').length === 3`, 'group list')
  assert.equal(await evaluate(`document.querySelector('#link-mode').classList.contains('hidden')`), true)
  assert.equal(await evaluate(`document.querySelector('input[name="g-pick"][value="gC3"]').disabled`), true)
  assert.equal(await evaluate(`document.querySelectorAll('input[name="g-pick"]:checked').length`), 0)
  assert.equal(await evaluate(`document.querySelector('#g-publish').disabled`), true)
  assert.equal(await evaluate(`document.querySelector('#g-series-hint').classList.contains('hidden')`), false)
  assert.match(await text('#group-list'), /<img src=x/)
  assert.match(await text('#group-list'), /等待群主审核/)
  await evaluate(`['gA1', 'gB2'].forEach(v => { const el = document.querySelector('input[name="g-pick"][value="' + v + '"]'); el.checked = true; el.dispatchEvent(new Event('change', { bubbles: true })) })`)
  assert.equal(await evaluate(`document.querySelector('#g-publish').disabled`), false)
  await setValue('#g-title', '纪录片合集')
  await setValue('#g-desc', '4K 版本')
  await setValue('#g-tags', '纪录片, 4K，纪录片 自然 ' + '\u{1F600}'.repeat(33) + ' ' + '\u{1F600}'.repeat(32))   // P2-05
  await evaluate(`document.querySelector('#g-series').checked = true`)
  await click('#g-publish')
  await until(`!document.querySelector('#group-result').classList.contains('hidden')`, 'group publish result')
  const groupPosts = () => calls.slice(groupMark).filter(c => c.method === 'POST' && /^\/groups\/\w+\/posts$/.test(c.path))
  assert.deepEqual(groupPosts().map(c => c.path), ['/groups/gA1/posts', '/groups/gB2/posts'])   // 逐个群顺序发布
  const gbody = groupPosts()[0].body
  assert.deepEqual(gbody.items.map(i => [i.id, i.is_dir, i.parent_id]), [['10', true, '0'], ['11', false, '0']])
  assert.equal(gbody.drive_id, 1)
  assert.equal(gbody.parent_id, '0')
  assert.equal(gbody.title, '纪录片合集')
  assert.equal(gbody.description, '4K 版本')
  assert.deepEqual(gbody.tags, ['纪录片', '4K', '自然', '\u{1F600}'.repeat(32)])   // P2-05：码点截断后去重
  assert.equal(gbody.is_series, true)
  assert.equal(await text('#g-res-badge'), '部分成功')
  assert.equal(await evaluate(`document.querySelectorAll('#g-res-list .res-row').length`), 2)
  assert.match(await text('#g-res-list'), /#7/)
  assert.match(await text('#g-res-meta'), /连载 · 手动同步/)
  // 2.1 契约：文件数 / 总大小只在响应的 card 里（假后端已与 rapid_group_posts.publish 一致，不再给顶层字段）
  assert.match(await text('#g-res-meta'), /3 个文件/)
  assert.match(await text('#g-res-meta'), /439 KB/)
  assert.match(await text('#g-res-skipped'), /缺少 SHA1/)
  assert.equal(await evaluate(`document.querySelector('#g-retry').classList.contains('hidden')`), false)
  await click('#g-retry')
  await until(`document.querySelector('#g-res-badge').textContent === '已发布'`, 'group retry')
  assert.deepEqual(groupPosts().map(c => c.path).slice(2), ['/groups/gB2/posts'])   // 只重试失败的群
  assert.equal(await evaluate(`document.querySelector('#g-retry').classList.contains('hidden')`), true)
  assert.equal(await evaluate(`document.querySelectorAll('#app img').length`), 0)
  await shot('share-group-result')
  await click('#g-done')
  await until(`window.__msgs.some(m => m.type === 'plugin.close')`, 'group share close')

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

  // ── 20,000 条大清单 TreeSelect 虚拟滚动验证（等动画帧后校验滚动切片真实文本 + 末行可达） ──
  const vtreeStats = await evaluate(`(async () => {
    const raf = () => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))
    const box = document.createElement('div')
    box.style.height = '320px'
    box.style.overflow = 'auto'
    document.body.appendChild(box)
    const items = []
    for (let i = 0; i < 20000; i++) {
      const dir = 'Dir' + String(i % 20).padStart(2, '0')
      items.push({ id: String(i + 1), path: dir + '/file_' + i + '.mkv', size: 1000 })
    }
    const t0 = performance.now()
    let changes = 0
    const ts = window.RU.TreeSelect(box, items, ['EmptyA'], () => { changes++ })
    const buildMs = performance.now() - t0
    const mountedInitial = box.querySelectorAll('.node').length
    const firstRowInitial = box.querySelector('.node') ? box.querySelector('.node').textContent : ''
    const countAll = ts.selectedFileCount()
    const emptyAll = ts.selectedEmptyCount()
    const sizeAll = ts.selectedSize()
    // 取消勾选第一个目录 Dir00（含 1000 个文件）
    const firstDirCb = box.querySelector('input[data-dir="Dir00"]')
    firstDirCb.click()
    const countAfterUncheck = ts.selectedFileCount()
    const sizeAfterUncheck = ts.selectedSize()
    // 滚动到中部并等两帧 rAF，验证虚拟切片真正渲染了对应中部行且 DOM 仍受控
    box.scrollTop = 28 * 5000
    box.dispatchEvent(new Event('scroll'))
    await raf()
    const mountedAfterScroll = box.querySelectorAll('.node').length
    const firstRowMid = box.querySelector('.node') ? box.querySelector('.node').textContent : ''
    // 滚动到末尾并等两帧 rAF，验证末行（EmptyA 或最后目录文件）正确挂载
    box.scrollTop = box.scrollHeight
    box.dispatchEvent(new Event('scroll'))
    await raf()
    const nodesEnd = Array.from(box.querySelectorAll('.node')).map(n => n.textContent)
    const mountedEnd = nodesEnd.length
    const endHasEmptyOrTail = nodesEnd.some(t => t.includes('EmptyA') || t.includes('file_199'))
    ts.destroy()
    const mountedAfterDestroy = box.querySelectorAll('.node').length
    box.remove()
    return {
      buildMs, mountedInitial, mountedAfterScroll, mountedEnd, mountedAfterDestroy,
      firstRowInitial, firstRowMid, endHasEmptyOrTail,
      countAll, emptyAll, sizeAll, countAfterUncheck, sizeAfterUncheck, changes,
    }
  })()`)
  assert(vtreeStats.mountedInitial > 0 && vtreeStats.mountedInitial < 100, 'expected virtualized DOM < 100, got ' + vtreeStats.mountedInitial)
  assert(vtreeStats.mountedAfterScroll > 0 && vtreeStats.mountedAfterScroll < 100, 'expected scrolled virtualized DOM < 100, got ' + vtreeStats.mountedAfterScroll)
  assert(vtreeStats.mountedEnd > 0 && vtreeStats.mountedEnd < 100, 'expected tail virtualized DOM < 100, got ' + vtreeStats.mountedEnd)
  assert.notEqual(vtreeStats.firstRowMid, vtreeStats.firstRowInitial, 'expected scrolled slice content to advance')
  assert.equal(vtreeStats.endHasEmptyOrTail, true, 'expected tail row rendered after scrolling to bottom')
  assert.equal(vtreeStats.mountedAfterDestroy, 0)
  assert.equal(vtreeStats.countAll, 20000)
  assert.equal(vtreeStats.emptyAll, 1)
  assert.equal(vtreeStats.sizeAll, 20000000)
  assert.equal(vtreeStats.countAfterUncheck, 19000)
  assert.equal(vtreeStats.sizeAfterUncheck, 19000000)
  assert(vtreeStats.changes >= 1)

  // ── P1-8：ReceiveForm 旧预览响应晚到不覆盖新输入 ──
  const releaseStalePreview = hold('POST', '/receive/preview')
  const raceBefore = await evaluate(`(() => {
    const host = document.createElement('div')
    host.id = 'rf-race-host'
    document.body.appendChild(host)
    const form = window.RU.ReceiveForm(host)
    const ta = host.querySelector('.rf-text')
    const pwd = host.querySelector('.rf-pwd')
    pwd.value = 'pw'
    ta.value = 'dc115://aB3k9Xm2Qp7Z#AAECAwQFBgcICQoLDA0ODw'
    form.parse()
    // 请求在途时用户修改输入
    ta.value = '115://b.mkv|20|' + 'b'.repeat(40)
    ta.dispatchEvent(new Event('input'))
    return { parseBtnUnlocked: !host.querySelector('.rf-parse').disabled }
  })()`)
  assert.equal(raceBefore.parseBtnUnlocked, true)
  releaseStalePreview()
  await new Promise(r => setTimeout(r, 80))
  const raceAfter = await evaluate(`(() => {
    const host = document.querySelector('#rf-race-host')
    const previewHidden = host.querySelector('.rf-preview').classList.contains('hidden')
    host.remove()
    return { previewHidden }
  })()`)
  assert.equal(raceAfter.previewHidden, true)

  assert.equal(await evaluate('window.__xss === undefined'), true)
  assert.deepEqual(errors, [])
  console.log('PASS: index tabs (shares/pause/XSS, receive password+tree+picker+task, settings, export), share page (multi-select, relay setup, create, codes, close), share group mode (multi-group pick, series hint, sequential publish, retry failed, close), groups tab (alerts, claim seed, series sync, auto-sync gate, my seeds pause/remove), import page (fixed target, progress, close), mobile width')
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
