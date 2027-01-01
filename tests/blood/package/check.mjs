import assert from 'node:assert/strict'
import { execFileSync, spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, renameSync,
  rmSync, writeFileSync,
} from 'node:fs'
import { join, relative, resolve } from 'node:path'

import { frozenPackages } from '../packages.mjs'
import { withWebServer } from '../web/server.mjs'

const root = resolve(import.meta.dirname, '../../..')
const assets = resolve(process.env.KLAUDE_ASSETS || join(root, 'assets'))
const version = readFileSync(join(root, 'blood/package.blood'), 'utf8').match(/\bversion: "([^"]+)"/)[1]
const tmp = realpathSync(mkdtempSync('/tmp/klaude-pkg-'))
const rebuild = process.argv[2] === '--build'
const binary = rebuild ? join(tmp, 'native output') : resolve(process.argv[2] ?? join(root, 'build/klaude'))
const home = join(tmp, 'home')
const cwd = join(tmp, 'outside checkout')
const prefix = join(tmp, 'local prefix')
const unpacked = join(tmp, '解压目录')
const dist = join(tmp, 'dist')
const pack = join(root, 'scripts/blood-package')
const buildEnv = { HOME: home, TMPDIR: tmp, PATH: process.env.PATH, KLAUDE_ASSETS: assets }
if (process.env.BLOOD) buildEnv.BLOOD = process.env.BLOOD.includes('/') ? resolve(process.env.BLOOD) : process.env.BLOOD
const run = (cmd, args, env = buildEnv, timeout = 30000) => execFileSync(cmd, args, {
  cwd, env, input: '', encoding: 'utf8', timeout,
}).trim()
const runtime = { HOME: home, PATH: join(unpacked, 'bin'), TMPDIR: tmp }
const cli = join(unpacked, 'bin/klaude')
const share = join(unpacked, 'share/klaude-code')

function reject(cmd, args, env, message) {
  const result = spawnSync(cmd, args, { cwd, env, input: '', encoding: 'utf8', timeout: 30000 })
  assert.notEqual(result.status, 0)
  assert.match(result.stderr, message)
}

function checkBuild() {
  const checkout = join(tmp, 'source tree')
  const bootstrap = join(checkout, 'scripts/blood-bootstrap')
  const build = join(checkout, 'scripts/blood-build')
  const lock = join(checkout, 'blood/package.lock')
  mkdirSync(join(checkout, 'scripts'), { recursive: true })
  cpSync(join(root, 'blood'), join(checkout, 'blood'), { recursive: true })
  for (const script of [build, bootstrap]) cpSync(join(root, relative(checkout, script)), script)

  const env = {
    HOME: home, PATH: buildEnv.PATH, TMPDIR: tmp,
    BLOOD: buildEnv.BLOOD || join(root, 'build/toolchain/blood'),
    BLOOD_CACHE_DIR: join(tmp, 'cache'),
    ...frozenPackages,
  }
  const original = readFileSync(lock, 'utf8')
  const args = ['--offline', '-o', binary]
  run(build, args, env, 300000)
  assert.equal(readFileSync(lock, 'utf8'), original)
  const previous = readFileSync(binary)
  reject(bootstrap, ['--offline'], { ...env, BLOOD: '', BLOOD_ARCHIVE: lock }, /SHA-256 mismatch/)
  reject(build, args, { ...env, BLOOD_CACHE_DIR: join(checkout, 'blood/cache') }, /inside checkout/)
  writeFileSync(lock, original.replace(/blake3:[0-9a-f]{64}/, 'blake3:' + '0'.repeat(64)))
  reject(build, args, env, /package.lock/)
  assert.deepEqual(readFileSync(binary), previous)
  console.log('Verified offline build, compiler archive pin, cache location, package lock and failure recovery')
}

function files(dir) {
  const result = []
  for (const entry of readdirSync(dir, { recursive: true, withFileTypes: true })) {
    assert(entry.isDirectory() || entry.isFile(), entry.name)
    if (entry.isFile()) result.push(relative(dir, join(entry.parentPath, entry.name)))
  }
  return result.sort()
}

function checkArchive() {
  const platform = run(join(root, 'scripts/blood-bootstrap'), ['--platform'])
  if (platform.startsWith('linux-')) {
    assert.doesNotMatch(run('readelf', ['--dynamic', '--version-info', binary]), /GLIBC_ABI_DT_RELR|\(RELR\)/)
  }
  const name = `klaude-code-${version}-${platform}.tar.gz`
  const args = ['--binary', binary, '--output-dir', dist]
  run(pack, args)
  const archive = join(dist, name)
  const digest = () => createHash('sha256').update(readFileSync(archive)).digest('hex')
  const hash = digest()
  assert.equal(readFileSync(archive + '.sha256', 'utf8'), `${hash}  ${name}\n`)
  run('tar', ['-xzf', archive, '-C', unpacked])
  run(pack, ['--binary', binary, '--prefix', prefix])
  const installed = join(prefix, 'bin/klaude')
  const models = ['models', '--all', '--json']
  assert.equal(run(installed, models, { ...runtime, PATH: join(prefix, 'bin') }), run(cli, models, runtime))
  assert.deepEqual(files(prefix), files(unpacked))
  assert.deepEqual(readFileSync(cli), readFileSync(binary))
  for (const path of ['LICENSE', 'THIRD_PARTY_NOTICES.md', 'web/LICENSE.deepseek-harness', 'web/src/theme/fonts/OFL-PaperMono.txt']) {
    const name = path.split('/').at(-1)
    assert.deepEqual(readFileSync(join(share, 'licenses', name)), readFileSync(join(root, path)))
  }
  for (const path of files(unpacked)) {
    const bytes = readFileSync(join(unpacked, path))
    assert.deepEqual(bytes, readFileSync(join(prefix, path)), path)
    if (path === 'bin/klaude') continue
    assert.match(path, /^share\/klaude-code\/(config|help|licenses|prompts|server|skill|tool)\//)
    assert.doesNotMatch(path, /(?:\.py[co]?|\.map|\.blood|\/AGENTS\.md|\/\.[^/]+)$/i)
    if (!path.startsWith('share/klaude-code/licenses/')) {
      assert.deepEqual(bytes, readFileSync(join(assets, relative(share, join(unpacked, path)))), path)
    }
  }
  for (const path of ['help', 'skill/builtin_skills', 'server/web', 'prompts', 'tool']) {
    assert.deepEqual(files(join(share, path)), files(join(assets, path)))
  }
  const declarations = readFileSync(join(root, 'blood/prompts/declarations.blood'), 'utf8')
  for (const [, path] of declarations.matchAll(/"(?:resource|prompt_file)":\s*"([^"]+\.md)"/g)) {
    assert(existsSync(join(share, path)), path)
  }
  const copy = join(prefix, 'share/klaude-code')
  const env = { ...buildEnv, KLAUDE_ASSETS: copy }
  writeFileSync(join(copy, 'tool/unrelated.py'), '')
  writeFileSync(join(copy, 'server/web/assets/debug.js.map'), '{}')
  run(pack, args, env)
  assert.equal(digest(), hash)
  const web = join(copy, 'server/web')
  const entry = readFileSync(join(web, 'index.html'), 'utf8').match(/src="\/(assets\/[^"]+\.js)"/)[1]
  renameSync(join(web, entry), join(tmp, 'removed.js'))
  reject(pack, args, env, /missing Web \.js entry/)
  renameSync(join(tmp, 'removed.js'), join(web, entry))
  renameSync(join(copy, 'tool/file/read_tool.md'), join(tmp, 'removed.md'))
  reject(pack, args, env, /read_tool\.md/)
  assert.equal(digest(), hash)
}

function checkRuntime() {
  assert.equal(run(cli, ['--version'], runtime), `klaude-code ${version}`)
  assert(JSON.parse(run(cli, ['models', '--all', '--json'], runtime)).models.length > 0)
  assert.match(run(cli, ['--skill'], runtime), /klaude run/)
  run(cli, ['acp'], runtime)
  const skills = join(home, '.klaude/skills')
  for (const path of files(join(share, 'skill/builtin_skills'))) {
    assert.deepEqual(readFileSync(join(skills, path)), readFileSync(join(share, 'skill/builtin_skills', path)))
  }
  assert(!existsSync(join(skills, 'klaude-config')))
  const edited = join(skills, 'klaude-visuals/SKILL.md')
  const deleted = join(skills, 'klaude-session-logs')
  writeFileSync(edited, 'local change')
  renameSync(deleted, join(tmp, 'removed skill'))
  run(cli, ['acp'], runtime)
  assert.equal(readFileSync(edited, 'utf8'), 'local change')
  assert(!existsSync(deleted))
}

async function checkWeb() {
  const dir = join(home, '.klaude/projects', cwd.slice(1).replaceAll('/', '-'), 'sessions/saved')
  mkdirSync(dir, { recursive: true })
  writeFileSync(join(dir, 'meta.json'), JSON.stringify({
    id: 'saved', work_dir: cwd, model_name: 'test-model', created_at: 1, updated_at: 2,
  }))
  writeFileSync(join(dir, 'events.jsonl'), '')
  await withWebServer(cli, { env: runtime, cwd }, async origin => {
    async function get(path) {
      const response = await fetch(origin + path, { signal: AbortSignal.timeout(5000) })
      assert.equal(response.status, 200, path)
      return response
    }
    const web = join(assets, 'server/web')
    for (const path of files(web)) {
      const response = await get(path === 'index.html' ? '/' : '/' + path)
      assert.deepEqual(Buffer.from(await response.arrayBuffer()), readFileSync(join(web, path)), path)
    }
    const context = await (await get('/api/web/sessions/saved/system-context')).json()
    const prompt = readFileSync(join(assets, 'prompts/system/base-system-prompt.md'), 'utf8').trim()
    assert(context.system_prompt.includes(prompt))
    const read = readFileSync(join(assets, 'tool/file/read_tool.md'), 'utf8')
      .replaceAll('${line_cap}', '2000')
      .replaceAll('${char_limit_per_line}', '2000')
      .replaceAll('${max_chars}', '50000')
    assert.equal(context.tools.find(tool => tool.name === 'Read').description.trim(), read.trim())
    console.log(`Verified release archive, prefix, models, skills, prompts, tools and ${files(web).length} Web files`)
  })
}

try {
  for (const dir of [home, cwd, unpacked]) mkdirSync(dir)
  if (rebuild) checkBuild()
  checkArchive()
  checkRuntime()
  await checkWeb()
} finally {
  rmSync(tmp, { recursive: true, force: true })
}
