import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { once } from 'node:events'
import {
  appendFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync,
  renameSync, rmSync, statSync, symlinkSync, truncateSync, utimesSync, writeFileSync,
} from 'node:fs'
import { request } from 'node:http'
import { createConnection } from 'node:net'
import { join, resolve } from 'node:path'
import { withWebServer } from './server.mjs'
import { setTimeout as delay } from 'node:timers/promises'

import * as api from '../../../web/src/app/api.ts'
import { mergeHistoryTail } from '../../../web/src/app/history.ts'
import { applyTrajectoryAnnotations, buildTrajectorySnapshot, localImageUrl, nodeSeq } from '../../../web/src/adapter/index.ts'
import { t } from '../../../web/src/locale.ts'
import { deriveTrajectoryLayout } from '../../../web/src/trajectory/layout.ts'

const binary = realpathSync(process.argv[2] ?? 'build/klaude')
const assets = resolve(import.meta.dirname, '../../../assets')
const home = realpathSync(mkdtempSync('/tmp/klaude-web-'))
const work = join(home, 'project space 中文')
const projects = join(home, '.klaude/projects', work.slice(1).replaceAll('/', '-'), 'sessions')
const sid = 'saved-会话'
const dir = join(projects, sid)
const events = join(dir, 'events.jsonl')
const opened = join(home, 'opened')
const browser = join(home, 'fake browser')
const secret = 'fake-web-provider-credential'
const env = {
  HOME: home, PATH: home, BROWSER: `"${browser}" %s`, KLAUDE_ASSETS: assets,
  OPENAI_API_KEY: secret, AWS_SECRET_ACCESS_KEY: secret,
}
const entry = (type, data) => JSON.stringify({ type, data }) + '\n'
const message = (type, text) => entry(type, { parts: [{ type: 'text', text }] })
const meta = {
  id: sid, work_dir: work, title: 'first', created_at: 1, updated_at: 2,
  model_config_name: 'visible', model_name: 'test-model', api_key: secret,
  model_thinking: { reasoning_effort: 'high', headers: { Authorization: secret } },
  runtime: { active_turn: { id: 'turn-id', started: true } },
}
function writeMeta(value) {
  const folder = join(projects, value.id)
  mkdirSync(folder, { recursive: true })
  writeFileSync(join(folder, 'meta.json'), JSON.stringify(value))
}

function withServer(options, verify) {
  const settings = { ...options, cwd: options.cwd ?? home, env: { ...env, ...options.env }, secret }
  return withWebServer(binary, settings, async origin => {
    const nativeFetch = globalThis.fetch
    globalThis.fetch = (path, init) => nativeFetch(new URL(path, origin), {
      signal: AbortSignal.timeout(10000), ...init,
    })
    try {
      await verify(origin)
    } finally {
      globalThis.fetch = nativeFetch
    }
  })
}

function raw(origin, path, headers = {}, method = 'GET') {
  return new Promise((accept, reject) => {
    const req = request(origin, { path, method, headers, agent: false, signal: AbortSignal.timeout(10000) }, res => {
      const chunks = []
      res.on('data', part => chunks.push(part))
      res.on('end', () => accept({ status: res.statusCode, headers: res.headers, body: Buffer.concat(chunks) }))
      res.on('error', reject)
    })
    req.on('error', reject)
    req.end()
  })
}

async function checkClient() {
  const page = query => api.fetchHistoryPage(sid, query)
  const [list, info, start, context] = await Promise.all([
    api.fetchSessions(), api.fetchSessionMeta(sid), page({ limit: 2 }), api.fetchSystemContext(sid),
  ])
  assert.deepEqual(list.map(row => row.id), ['child', sid])
  assert.equal(info.state, 'working')
  assert.equal(info.model, 'visible')
  assert.equal(info.line_count, 3)
  assert.equal(context.source, 'rebuilt')
  assert.equal(context.model.thinking.reasoning_effort, 'high')
  assert(context.tools.some(tool => tool.name === 'Read'))
  const agentDescription = context.tools.find(tool => tool.name === 'Agent').description
  assert(agentDescription.includes('klaude://models'))
  assert(!agentDescription.includes('visible-test-model'))
  assert(!JSON.stringify({ list, info, start, context }).includes(secret))
  assert.equal(start.next_before_line, 1)
  assert.equal(start.rows[0].step_index, 1)
  const older = await page({ beforeLine: start.next_before_line })
  assert.equal(older.rows[0].turn_index, 1)
  const initial = { rows: [...older.rows, ...start.rows], hasMore: false, nextBeforeLine: 0 }

  const spawnRow = { session_id: 'child', sub_agent_type: 'finder', sub_agent_desc: 'first' }
  appendFileSync(events, [
    entry('RetractEntry', { retracted_line: 2, retracted_text: 'undo 我' }),
    entry('SpawnSubAgentEntry', spawnRow),
    entry('SpawnSubAgentEntry', { ...spawnRow, sub_agent_desc: 'duplicate' }),
    message('UserMessage', 'next'),
    entry('CompactionEntry', { first_kept_index: 5, first_kept_line: 6, summary: 'summary' }),
    entry('LLMRequestEntry', { kind: 'cache_warm', request_id: 'warm', options: { api_key: secret, model_id: 'test-model' } }),
  ].join(''))
  const [tail, children, search] = await Promise.all([
    mergeHistoryTail(initial, page, 2), api.fetchSessionChildren(sid), api.searchSession(sid, '我 UNDO'),
  ])
  assert.equal(tail.landed.length, 6)
  assert(tail.refreshed)
  assert.equal(tail.window.rows[0].status, 'compacted')
  assert.equal(tail.window.rows[2].status, 'retracted')
  assert.equal(tail.window.rows[2].dropped_by, 3)
  assert.equal(tail.window.rows[6].turn_index, 3)
  assert.equal(tail.window.rows[8].entry.data.options.model_id, 'test-model')
  assert(!JSON.stringify(tail).includes(secret))
  assert.equal(search.matches[0].status, 'retracted')
  assert.equal(children.length, 1)
  assert.equal(children[0].sub_agent_desc, 'first')
  const snapshot = buildTrajectorySnapshot(tail.window.rows, { sessionId: sid, systemContext: context, translate: t })
  const layout = deriveTrajectoryLayout({ ...snapshot, nodes: snapshot.eventNodes }, t)
  const turns = applyTrajectoryAnnotations(layout, snapshot.annotations)
  assert(turns.some(turn => turn.turn === 3))
  assert.deepEqual(snapshot.annotations.bySeq.get(nodeSeq(2)).discarded, { status: 'retracted', droppedBy: 3 })
  assert.equal((await mergeHistoryTail(tail.window, page)).landed.length, 0)
  appendFileSync(events, Buffer.from([0xff, 10, 123]))
  assert.deepEqual((await page({ afterLine: 8 })).rows.map(row => row.entry), [null])
  appendFileSync(events, message('AssistantMessage', 'finished').slice(1))
  const completed = await page({ afterLine: 9 })
  assert.equal(completed.rows.length, 1)
  assert.equal(completed.rows[0].entry.data.parts[0].text, 'finished')
  assert.equal(completed.rows[0].step_index, 1)
  writeFileSync(events, message('UserMessage', 'truncated'))
  assert.equal((await page({})).line_count, 1)
  writeFileSync(events, message('UserMessage', 'overwritten') + message('AssistantMessage', 'different'))
  assert.equal((await page({})).rows[0].entry.data.parts[0].text, 'overwritten')
  writeFileSync(events + '.new', message('UserMessage', 'rewritten').trimEnd())
  renameSync(events + '.new', events)
  assert.equal((await page({})).line_count, 1)
  appendFileSync(events, '\n' + message('AssistantMessage', 'ok'))
  assert.equal((await page({})).line_count, 2)
  writeFileSync(events, message('UserMessage', 'rewritten'))
  writeMeta({ ...meta, title: 'other', runtime: { error: { message: 'retry' } } })
  assert.equal((await api.fetchSessionMeta(sid)).state, 'needs_you')
  assert.equal((await api.fetchSessions()).at(-1).title, 'other')
  writeMeta({ ...meta, id: 'live', updated_at: 4 })
  assert.equal((await api.fetchSessionMeta('live')).line_count, 0)
  writeMeta({ ...meta, id: 'live', deleted_at: 5 })
  await assert.rejects(api.fetchSessionMeta('live'), /404/)
  writeMeta({ ...meta, id: 'renamed' })
  await api.fetchSessionMeta('renamed')
  writeFileSync(join(projects, 'renamed/meta.json'), JSON.stringify({ ...meta, id: 'replacement' }))
  await assert.rejects(api.fetchSessionMeta('renamed'), /404/)
  assert.equal((await api.fetchSessionMeta('replacement')).session_id, 'replacement')
}

async function checkLongHistory() {
  const page = query => api.fetchHistoryPage('long', query)
  writeMeta({ ...meta, id: 'long' })
  const file = join(projects, 'long/events.jsonl')
  const reply = message('AssistantMessage', 'reply')
  writeFileSync(file, message('UserMessage', '撤回首条') + reply + (message('UserMessage', 'next') + reply).repeat(3999))
  const rows = []
  for (let beforeLine = 8000; beforeLine > 0; beforeLine -= 2000) {
    rows.unshift(...(await page({ beforeLine, limit: 2000 })).rows)
  }
  assert.equal(rows.length, 8000)
  assert.equal(rows[0].status, 'active')
  appendFileSync(file, entry('RetractEntry', { retracted_line: 0, retracted_text: '撤回首条' }))
  const { window } = await mergeHistoryTail({ rows, hasMore: false, nextBeforeLine: 0 }, page)
  assert.equal(window.rows[0].status, 'retracted')
  assert.equal(window.rows[0].dropped_by, 8000)
  assert.equal(window.rows[1], rows[1])
  assert.equal((await mergeHistoryTail(window, page)).window, window)
}

async function checkAssets(origin) {
  const dist = join(assets, 'server/web')
  const paths = ['/favicon.svg', '/', ...readdirSync(join(dist, 'assets')).map(name => '/assets/' + name)]
  for (let i = 0; i < paths.length; i += 8) {
    await Promise.all(paths.slice(i, i + 8).map(async path => {
      const response = await raw(origin, path)
      assert.equal(response.status, 200, path)
      assert.deepEqual(response.body, readFileSync(join(dist, path === '/' ? 'index.html' : path)))
      const cache = path === '/' ? 'no-store' : path === '/favicon.svg' ? 'no-cache' : 'public, max-age=31536000, immutable'
      assert.equal(response.headers['cache-control'], cache)
    }))
  }
  console.log('Matched static files:', paths.length)
  const spec = await (await fetch('/openapi.json')).json()
  assert.equal(Object.keys(spec.paths).length, 7)
  for (const [path, marker] of [
    ['/docs', /SwaggerUIBundle\(\{\s*url: '\/openapi\.json'/],
    ['/redoc', /<redoc spec-url="\/openapi\.json">/],
    ['/docs/oauth2-redirect', /window\.opener\.swaggerUIRedirectOauth2/],
  ]) {
    const response = await fetch(path)
    assert.equal(response.status, 200)
    const html = await response.text()
    assert.match(html, marker)
    assert.doesNotMatch(html, /<!--/)
  }
  assert.equal((await raw(origin, '/assets/%2e%2e/index.html')).status, 404)
  assert.equal((await raw(origin, '/assets/%2Fetc%2Fpasswd')).status, 404)
  assert.equal((await raw(origin, '/api/web/sessions', { Host: 'localhost.evil:123' })).status, 421)
  assert.equal((await raw(origin, '/api/web/sessions', { Host: 'localhost' })).status, 200)
  assert.equal((await raw(origin, '/api/web/sessions', {}, 'POST')).status, 405)
}

async function checkSwarm(origin) {
  const empty = await api.fetchSessionSwarm(sid)
  assert.equal(empty.active, false)
  assert.deepEqual(empty.members, [])
  assert.deepEqual(empty.posts, [])
  const encoded = encodeURIComponent(sid)
  assert.equal((await raw(origin, '/api/web/sessions/missing/swarm')).status, 404)
  assert.equal((await raw(origin, '/api/sessions/missing/swarm')).status, 404)
  assert.equal((await raw(origin, `/api/web/sessions/${encoded}/swarm`, {}, 'POST')).status, 405)

  writeFileSync(join(dir, 'swarm.json'), JSON.stringify({
    active: true,
    title: 'Web Swarm E2E',
    goal: 'Verify web API',
    coordinator_id: sid,
    monitor_interval_s: 30,
    api_key: secret,
    members: [{
      name: 'alpha',
      session_id: 'child',
      owner: 'coordinator',
      model: 'visible',
      workspace: 'share',
      work_dir: work,
      worktree_root: work,
      worktree_path: join(work, '.wt-alpha'),
      worktree_base: 'abc123',
      state: 'waiting',
      brief: 'Verify UI',
      created_at: '2027-01-02T09:00:00Z',
      updated_at: '2027-01-02T09:01:00Z',
      secret_token: secret,
    }],
  }))
  writeFileSync(join(dir, 'swarm-board.json'), JSON.stringify([{
    id: 1,
    sender: 'coordinator',
    sender_session_id: sid,
    mentions: ['alpha'],
    kind: 'brief',
    body: '@alpha Verify UI',
    created_at: '2027-01-02T09:00:00Z',
    secret_token: secret,
  }]))

  const viaWeb = await api.fetchSessionSwarm(sid)
  const aliasRes = await fetch(`/api/sessions/${encoded}/swarm`)
  assert.equal(aliasRes.status, 200)
  const viaAlias = await aliasRes.json()
  assert.equal(viaWeb.active, true)
  assert.equal(viaWeb.title, 'Web Swarm E2E')
  assert.equal(viaWeb.goal, 'Verify web API')
  assert.equal(viaWeb.monitor_interval_s, 30)
  assert.equal(viaWeb.members.length, 1)
  assert.equal(viaWeb.members[0].name, 'alpha')
  assert.equal(viaWeb.members[0].state, 'waiting')
  assert.equal(viaWeb.posts.length, 1)
  assert.equal(viaWeb.posts[0].id, 1)
  assert.deepEqual(viaWeb.posts[0].mentions, ['alpha'])
  assert.deepEqual(viaAlias, viaWeb)
  assert(!JSON.stringify({ viaWeb, viaAlias }).includes(secret))
}

async function checkFiles(origin) {
  const file = (path, headers) => raw(origin, localImageUrl(sid, path), headers)
  const bytes = Buffer.from([0, 1, 2, 3, 4, 5, 255])
  for (const path of [join(work, 'space 文.PNG'), join(dir, 'images/frozen.jpg'), join(home, 'paste.webp')]) {
    writeFileSync(path, bytes)
    const res = await file(path)
    assert.equal(res.status, 200)
    assert.deepEqual(res.body, bytes)
    assert.equal(res.headers['x-content-type-options'], 'nosniff')
    assert.equal(res.headers['cache-control'], 'private, max-age=60')
  }
  const modified = new Date('1994-11-06T08:49:37Z')
  utimesSync(join(work, 'space 文.PNG'), modified, modified)
  const partial = await file('space 文.PNG', { Range: 'bytes=2-4' })
  assert.deepEqual(partial.body, bytes.subarray(2, 5))
  assert.equal(partial.status, 206)
  assert.equal(partial.headers['content-range'], 'bytes 2-4/7')
  assert.equal(partial.headers['last-modified'], modified.toUTCString())
  for (const validator of [partial.headers['last-modified'], partial.headers.etag]) {
    const resumed = await file('space 文.PNG', { Range: 'bytes=2-4', 'If-Range': validator })
    assert.equal(resumed.status, 206)
    assert.deepEqual(resumed.body, partial.body)
  }
  assert.equal((await file('space 文.PNG', { Range: 'bytes=20-' })).status, 416)
  assert.equal((await file('space 文.PNG', { Range: 'bytes=-8' })).status, 416)
  assert.equal((await file('space 文.PNG', { Range: 'bytes=bad' })).status, 400)
  assert.equal((await file('space 文.PNG', { Range: 'bytes=0-1', 'If-Range': 'stale' })).status, 200)
  const merged = await file('space 文.PNG', { Range: 'bytes=2-4,0-2' })
  assert.deepEqual(merged.body, bytes.subarray(0, 5))
  const multi = await file('space 文.PNG', { Range: 'bytes=0-1,-2' })
  assert.equal(multi.status, 206)
  assert.match(multi.headers['content-type'], /^multipart\/byteranges; boundary=/)
  assert.equal(Number(multi.headers['content-length']), multi.body.length)
  assert(multi.body.includes('Content-Range: bytes 0-1/7'))
  assert(multi.body.includes('Content-Range: bytes 5-6/7'))
  assert.equal((await file('file.svg')).status, 415)
  assert.equal((await file('image.png\0read')).status, 400)
  assert.equal((await file('/etc/outside.png')).status, 403)
  assert.equal((await file('missing.png')).status, 404)
  symlinkSync('/etc/passwd', join(work, 'link.jpg'))
  assert.equal((await file('link.jpg')).status, 403)
  writeFileSync(join(work, 'large.gif'), '')
  truncateSync(join(work, 'large.gif'), 25 * 1024 * 1024 + 1)
  assert.equal((await file('large.gif')).status, 413)
  truncateSync(join(work, 'large.gif'), 25 * 1024 * 1024)
  const { hostname, port } = new URL(origin)
  const slow = createConnection({ host: hostname, port: Number(port) })
  try {
    slow.write(`GET ${localImageUrl(sid, 'large.gif')} HTTP/1.1\r\nHost: localhost\r\n\r\n`)
    await once(slow, 'readable', { signal: AbortSignal.timeout(5000) })
    assert(slow.read().toString().startsWith('HTTP/1.1 200 OK'))
    assert.equal((await api.fetchSessionMeta(sid)).line_count, 1)
  } finally {
    slow.destroy()
  }
  assert.equal((await raw(origin, '/')).status, 200)
}

async function exercise(origin) {
  const { hostname, port } = new URL(origin)
  const idle = createConnection({ host: hostname, port: Number(port) })
  await once(idle, 'connect')
  try {
    idle.write('GET /api/web/sessions HTTP/1.1\r\nHos')
    await checkClient()
    idle.write('t: localhost\r\n\r\n')
    const [part] = await once(idle, 'data', { signal: AbortSignal.timeout(3000) })
    assert(part.toString().startsWith('HTTP/1.1 200 OK'))
  } finally {
    idle.destroy()
  }
  await checkAssets(origin)
  await checkSwarm(origin)
  await checkFiles(origin)
  await checkLongHistory()
  assert(!existsSync(opened))
  const conflict = spawnSync(binary, ['web', '--port', port, '--no-open'], { env, timeout: 3000, cwd: home })
  assert.equal(conflict.status, 1)
}

try {
  mkdirSync(work)
  writeFileSync(browser, '#!/bin/sh\nprintf "%s" "$1" > "$HOME/opened"\n', { mode: 0o700 })
  writeMeta(meta)
  writeMeta({ ...meta, id: 'child', parent_session_id: sid, archived: true, updated_at: 3 })
  mkdirSync(join(dir, 'images'))
  writeFileSync(events, message('UserMessage', 'first') + message('AssistantMessage', 'reply') + message('UserMessage', 'undo 我'))
  writeFileSync(join(home, '.klaude/klaude-config.yaml'), `provider_list:
- provider_name: web-test
  protocol: openai
  base_url: https://test.invalid/${secret}
  api_key: ${secret}
  model_list:
  - model_name: visible-test-model
    model_id: fake-id
`)
  await withServer({ args: ['--no-open'] }, exercise)
  await withServer({
    args: ['--no-open'], cwd: resolve(assets, '..'), env: { KLAUDE_ASSETS: '' },
  }, async origin => {
    assert.equal((await raw(origin, '/')).status, 200)
    assert(!existsSync(opened))
  })
  const missing = join(home, 'missing')
  mkdirSync(join(missing, 'server/web/assets'), { recursive: true })
  symlinkSync(join(home, '.klaude/klaude-config.yaml'), join(missing, 'server/web/assets/key.txt'))
  await withServer({ args: [], env: { KLAUDE_ASSETS: missing } }, async origin => {
    const result = await raw(origin, '/')
    assert.equal(result.status, 503)
    assert(result.body.includes('make install'))
    assert(result.body.includes('make web'))
    assert.equal((await raw(origin, '/assets/key.txt')).status, 404)
    for (let i = 0; !existsSync(opened) && i < 40; i++) await delay(25)
    assert.equal(readFileSync(opened, 'utf8'), origin)
  })
  assert.deepEqual(readdirSync(join(home, '.klaude')).sort(), ['klaude-config.yaml', 'projects'])
  assert(statSync(events).isFile())
  console.log('Web client, disk polling, static files, loopback, image limits and browser command passed.')
} finally {
  rmSync(home, { recursive: true, force: true })
}
