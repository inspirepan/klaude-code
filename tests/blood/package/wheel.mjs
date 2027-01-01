import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { tmpdir } from 'node:os'

const root = resolve(import.meta.dirname, '../../..')
const version = readFileSync(join(root, 'blood/package.blood'), 'utf8').match(/\bversion: "([^"]+)"/)[1]
const dir = realpathSync(mkdtempSync(join(tmpdir(), 'klaude wheel 测试-')))
const home = join(dir, 'home')
const bin = join(dir, 'bin')
const tools = join(dir, 'tools')
const venv = join(tools, 'klaude-code')
const uv = (...args) => execFileSync(process.env.UV || 'uv', ['tool', ...args, '--offline', '--no-config', '--no-python-downloads'], {
  cwd: dir, encoding: 'utf8', timeout: 60000,
  env: { HOME: home, PATH: process.env.PATH, UV_CACHE_DIR: join(dir, 'cache'), UV_TOOL_BIN_DIR: bin, UV_TOOL_DIR: tools },
})
const run = (name, ...args) => execFileSync(join(bin, name), args, {
  cwd: dir, env: { HOME: home, PATH: '' }, input: '', encoding: 'utf8', timeout: 30000,
}).trim()

try {
  mkdirSync(home)
  uv('install', '--no-index', '--find-links', resolve(process.argv[2] || join(root, 'dist')), 'klaude-code==' + version)
  for (const name of ['klaude', 'klaude-code']) {
    assert.equal(run(name, '--version'), 'klaude-code ' + version)
    assert.ok(JSON.parse(run(name, 'models', '--all', '--json')).models.length)
  }
  const libs = join(venv, 'lib')
  const site = join(libs, readdirSync(libs).find(p => p.startsWith('python')), 'site-packages')
  const info = join(site, 'klaude_code-' + version + '.dist-info')
  assert.doesNotMatch(readFileSync(join(info, 'METADATA'), 'utf8'), /^Requires-Dist:/mi)
  assert.doesNotMatch(readFileSync(join(info, 'RECORD'), 'utf8'), /\.pyc?,/m)
  const share = join(venv, 'libexec/klaude-code/share/klaude-code')
  assert.deepEqual(readFileSync(join(share, 'server/web/index.html')), readFileSync(join(root, 'assets/server/web/index.html')))
  assert.match(run('klaude', '--skill'), /klaude run/)
  run('klaude-code', 'acp')
  assert.deepEqual(readFileSync(join(share, 'help/help.md')), readFileSync(join(root, 'assets/help/help.md')))
  assert(!existsSync(join(home, '.klaude/skills/klaude-config')))
  const skill = join(home, '.klaude/skills/klaude-visuals/SKILL.md')
  assert.deepEqual(readFileSync(skill), readFileSync(join(share, 'skill/builtin_skills/klaude-visuals/SKILL.md')))
  writeFileSync(skill, 'local edit')
  uv('uninstall', 'klaude-code')
  assert(!existsSync(venv))
  assert.deepEqual(readdirSync(bin), [])
  assert.equal(readFileSync(skill, 'utf8'), 'local edit')
  console.log('Verified native wheel, both commands, bundled resources and clean uninstall')
} finally {
  rmSync(dir, { recursive: true, force: true })
}
