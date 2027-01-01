import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, realpathSync, rmSync,
  symlinkSync, writeFileSync,
} from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

import { frozenPackages } from '../packages.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const root = resolve(here, '../../..')
const stage = realpathSync(mkdtempSync(join(tmpdir(), 'klaude-upgrade-')))
const home = join(stage, 'home')
const tools = join(stage, 'mock')
const source = join(stage, 'src')
const prefix = join(stage, 'test prefix 测试')
const exe = join(prefix, 'bin/klaude')
const config = 'share/klaude-code/config/assets/builtin_config.yaml'
const bundle = join(stage, 'bundle')
const read = path => readFileSync(path, 'utf8')
const digest = path => createHash('sha256').update(readFileSync(path)).digest('hex')
const put = (path, value, mode = 0o644) => {
  mkdirSync(dirname(path), { recursive: true })
  writeFileSync(path, value, { mode })
}
const buildEnv = {
  HOME: home, TMPDIR: stage, PATH: '/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin',
  BLOOD_CACHE_DIR: join(stage, 'cache'), ...frozenPackages, COPYFILE_DISABLE: '1',
  BLOOD_TOOLCHAIN: 'local', BLOOD_TOOLCHAIN_AUTO: '0',
}
const proxy = { HTTPS_PROXY: 'http://localhost:9123', NO_PROXY: 'localhost' }
const env = { HOME: home, PATH: tools, ...proxy, KLAUDE_ASSETS: join(prefix, 'share/klaude-code'), TAR_OPTIONS: '--help' }
const run = (cmd, args, environment, expected = 0, cwd = stage) => {
  const p = spawnSync(cmd, args, { encoding: 'utf8', env: environment, cwd, timeout: 120_000 })
  if (p.error) throw p.error
  assert.equal(p.status, expected, `${cmd} ${args.join(' ')}\n${p.stdout}\n${p.stderr}`)
  return p.stdout + p.stderr
}
const build = output => run(process.env.BLOOD || join(root, 'build/toolchain/blood'),
  ['build', '--frozen', process.env.PROFILE || '--dev', '-o', output], buildEnv, 0, source)
const program = (...args) => run(exe, args, env)
const requestLog = join(home, 'requests')
const requests = () => read(requestLog).trim().split('\n').filter(Boolean)
const repo = 'inspirepan/klaude-code'
const api = `https://api.github.com/repos/${repo}`
const latest = `${api}/releases/latest`
const meta = data => put(join(home, 'latest'), JSON.stringify(data))
const platform = `${process.platform === 'darwin' ? 'macos' : 'linux'}-${process.arch === 'arm64' ? 'arm64' : 'x86_64'}`
const release = version => {
  const name = `klaude-code-${version}-${platform}.tar.gz`
  const base = `https://github.com/${repo}/releases/download/v${version}`
  return { tag_name: `v${version}`, assets: [name, name + '.sha256'].map(name =>
    ({ name, state: 'uploaded', browser_download_url: `${base}/${name}` })) }
}

try {
  mkdirSync(home)
  mkdirSync(source)
  for (const part of ['common', 'upgrade', 'package.lock']) {
    cpSync(join(root, 'blood', part), join(source, part), { recursive: true })
  }
  put(join(source, 'package.blood'), read(join(root, 'blood/package.blood')).replace(
    /^        common: Link .*$/m, '        common: Link { c_sources: ["common/proxy.c"], libs: [] }'))
  cpSync(join(here, 'driver.blood'), join(source, 'driver.blood'))

  put(join(tools, 'curl'), `#!/bin/sh
set -eu
[ "$1" = "--disable" ]
[ "$HTTPS_PROXY" = "http://localhost:9123" ]
[ "$NO_PROXY" = "localhost" ]
out=
while [ "$#" -gt 1 ]; do
    if [ "$1" = "--output" ]; then shift; out=$1; fi
    shift
done
printf '%s\\n' "$1" >> "$HOME/requests"
name=\${1##*/}
if [ ! -f "$HOME/$name" ]; then printf '404' >&2; exit 22; fi
if [ -n "$out" ]; then exec /bin/cp "$HOME/$name" "$out"; fi
exec /bin/cat "$HOME/$name"
`, 0o755)
  put(join(tools, 'git'), `#!/bin/sh
set -eu
printf '%s\\n' "$*" >> "$HOME/git-log"
[ "$#" -eq 4 ] && [ "$1" = "-C" ] && [ "$3" = rev-list ] && [ "$4" = HEAD ] || exit 93
[ "$GIT_TERMINAL_PROMPT" = 0 ] && [ "$GIT_NO_LAZY_FETCH" = 1 ]
exec /bin/cat "$HOME/history"
`, 0o755)
  symlinkSync('/usr/bin/tar', join(tools, 'tar'))
  symlinkSync('/usr/bin/gzip', join(tools, 'gzip'))
  put(requestLog, '')
  put(join(prefix, config), 'old config')
  put(join(prefix, 'share/klaude-code/obsolete'), 'obsolete')
  put(join(prefix, 'share/unrelated'), 'leave me')
  put(join(prefix, 'bin/unrelated'), 'leave me')
  if (process.argv[2]) cpSync(resolve(process.argv[2]), exe)
  else build(exe)
  const installed = program('--version').trim().match(/^klaude-code (\d+\.\d+\.\d+)$/)[1]
  const next = `${Number(installed.split('.')[0]) + 1}.0.0`
  for (const path of ['common/system.blood', 'package.blood']) {
    const file = join(source, path)
    const parts = read(file).split(JSON.stringify(installed))
    assert.equal(parts.length, 2, `Expected one version literal in ${path}`)
    put(file, parts.join(JSON.stringify(next)))
  }
  const nextExe = join(bundle, 'bin/klaude')
  mkdirSync(dirname(nextExe), { recursive: true })
  build(nextExe)
  assert.equal(run(nextExe, ['--version'], env).trim(), `klaude-code ${next}`)
  put(join(bundle, config), 'new config')
  put(join(bundle, 'share/klaude-code/server/web/index.html'), 'new web')
  const info = release(next)
  const [pkg, sha] = info.assets
  const archive = join(home, pkg.name)
  const checksum = join(home, sha.name)
  const pack = () => {
    run('/usr/bin/tar', ['-czf', archive, '-C', bundle, 'bin', 'share'], buildEnv)
    put(checksum, `${digest(archive)}  ${pkg.name}\n`)
  }
  const original = digest(exe)
  const unchanged = () => {
    assert.equal(digest(exe), original)
    assert.equal(read(join(prefix, config)), 'old config')
    assert.equal(read(join(prefix, 'share/klaude-code/obsolete')), 'obsolete')
    assert.deepEqual(readdirSync(prefix).sort(), ['bin', 'share'])
  }
  const reject = (pattern, args = ['upgrade']) => {
    assert.match(run(exe, args, env, 1), pattern)
    unchanged()
  }

  assert.match(program('upgrade', '--help'), /--check/)
  assert.match(run(exe, ['update', '--bad'], env, 2), /Usage/)
  assert.deepEqual(requests(), [])
  const toolsRoot = join(stage, 'uv tools')
  const venv = join(toolsRoot, 'klaude-code')
  const managed = join(venv, 'libexec/klaude-code')
  const managedExe = join(managed, 'bin/klaude')
  const pypi = 'https://pypi.org/pypi/klaude-code/json'
  cpSync(prefix, managed, { recursive: true })
  const wheelRun = (args, code = 0) => run(managedExe, args, { HOME: home, PATH: tools, ...proxy }, code)
  const index = (version, name = 'klaude-code') => put(join(home, 'json'), JSON.stringify({ info: { name, version } }))
  const log = join(home, 'uv-log')
  put(log, '')
  put(join(tools, 'uv'), `#!/bin/sh
printf '%s\\n' "$*" >> "$HOME/uv-log"
case "$*" in
  "tool dir") exec /bin/cat "$HOME/tool-dir" ;;
  "tool upgrade klaude-code") [ ! -e "$HOME/uv-fail" ] ;;
  *) exit 91 ;;
esac
`, 0o755)
  index(next, 'another-project')
  assert.match(wheelRun(['upgrade'], 1), /Invalid PyPI response/)
  index(installed)
  assert.match(wheelRun(['upgrade']), /Status: up to date/)
  index(next)
  assert.match(wheelRun(['upgrade', '--check']), /pipx upgrade klaude-code/)
  assert.match(wheelRun(['upgrade'], 1), /package manager/)
  put(join(venv, 'uv-receipt.toml'), '[tool]\n')
  assert.match(wheelRun(['update', '--check']), /uv tool upgrade klaude-code/)
  assert.equal(read(log), '')
  put(join(home, 'tool-dir'), join(stage, 'different tools'))
  assert.match(wheelRun(['upgrade'], 1), /outside the active uv tool directory/)
  assert.equal(read(log), 'tool dir\n')
  put(join(home, 'tool-dir'), toolsRoot + '\n')
  wheelRun(['upgrade'])
  assert.equal(read(log), 'tool dir\ntool dir\ntool upgrade klaude-code\n')
  put(join(home, 'uv-fail'), '')
  assert.match(wheelRun(['upgrade'], 1), /uv tool upgrade klaude-code failed/)
  assert.deepEqual(requests(), Array(8).fill(pypi))
  assert.equal(digest(managedExe), original)
  assert.equal(read(join(managed, config)), 'old config')
  put(requestLog, '')
  reject(/Checking GitHub for a native release.*HTTP 404/, ['upgrade', '--check'])
  put(join(home, 'latest'), '<invalid>')
  reject(/Invalid GitHub release response/, ['upgrade', '--check'])
  put(requestLog, '')
  meta(info)
  for (const alias of ['upgrade', 'update']) {
    assert.match(program(alias, '--check'), /Status: update available/)
    unchanged()
  }
  assert.deepEqual(requests(), [latest, latest])
  for (const version of [installed, '0.0.1']) {
    meta(release(version))
    assert.match(program('upgrade'), /Status: up to date/)
    unchanged()
  }
  assert(requests().every(url => url === latest))
  meta({ ...info, assets: [{ name: 'klaude_code.whl' }] })
  reject(/missing the native release asset/, ['upgrade', '--check'])
  meta({ ...info, assets: [pkg] })
  reject(/missing the native release asset.*\.sha256/)
  meta({ ...info, assets: [pkg, { ...sha, browser_download_url: 'https://untrusted.example/sum' }] })
  reject(/Unexpected download URL/)
  assert(requests().every(url => url === latest))
  meta(info)
  reject(/Downloading the SHA-256 file/)
  put(checksum, `${'0'.repeat(64)}  ${pkg.name}\n`)
  reject(/Downloading klaude-code/)
  pack()
  put(checksum, `${'0'.repeat(64)}  ${pkg.name}\n`)
  reject(/SHA-256 mismatch/)

  const valid = readFileSync(nextExe)
  put(nextExe, '#!/bin/sh\necho ran > "$HOME/script-ran"\n')
  pack()
  reject(/Expected a native Klaude executable/)
  assert(!existsSync(join(home, 'script-ran')))
  put(nextExe, readFileSync(exe))
  pack()
  reject(/version check failed/)
  put(nextExe, valid)
  symlinkSync(join(home, 'outside'), join(bundle, 'share/klaude-code/link'))
  pack()
  reject(/link or special file/)
  rmSync(join(bundle, 'share/klaude-code/link'))
  rmSync(join(bundle, config))
  pack()
  reject(/missing bin\/klaude or bundled assets/)
  put(join(bundle, config), 'new config')
  pack()
  put(join(prefix, 'bin/reject-version'), '')
  reject(/Restored the previous version/)
  rmSync(join(prefix, 'bin/reject-version'))
  assert.equal(program('--version').trim(), `klaude-code ${installed}`)

  const checkout = join(stage, 'local checkout')
  const dev = join(checkout, 'build/klaude')
  mkdirSync(join(checkout, '.git'), { recursive: true })
  mkdirSync(dirname(dev))
  cpSync(exe, dev)
  put(join(checkout, 'local changes'), 'local edits')
  put(requestLog, '')
  assert.match(run(dev, ['upgrade'], env, 1), /rebuild/)
  assert.deepEqual(requests(), [])
  assert(!existsSync(join(home, 'git-log')))
  const head = 'a'.repeat(40)
  const parent = 'b'.repeat(40)
  put(join(home, 'history'), `${head}\n${parent}\n`)
  for (const sha of [head, parent, 'c'.repeat(40)]) {
    put(join(home, 'main'), JSON.stringify({ object: { sha } }))
    const result = run(dev, ['update', '--check'], env)
    assert.match(result, /origin\/main:/)
    assert.match(result, sha === head || sha === parent ? /up to date/ : /update available/)
  }
  rmSync(join(home, 'main'))
  assert.match(run(dev, ['upgrade', '--check'], env, 1), /Checking origin\/main failed/)
  assert(requests().every(url => url === `${api}/git/ref/heads/main`))
  assert.deepEqual(read(join(home, 'git-log')).trim().split('\n'), Array(4).fill(`-C ${checkout} rev-list HEAD`))
  assert.equal(read(join(checkout, 'local changes')), 'local edits')
  assert.equal(digest(dev), original)
  unchanged()

  put(requestLog, '')
  assert.match(program('update'), /Update complete/)
  assert.deepEqual(requests(), [latest, sha.browser_download_url, pkg.browser_download_url])
  assert.equal(program('--version').trim(), `klaude-code ${next}`)
  assert.equal(digest(exe), digest(nextExe))
  assert.equal(read(join(prefix, config)), 'new config')
  assert(!existsSync(join(prefix, 'share/klaude-code/obsolete')))
  assert.equal(read(join(prefix, 'share/unrelated')), 'leave me')
  assert.equal(read(join(prefix, 'bin/unrelated')), 'leave me')
  assert.deepEqual(readdirSync(prefix).sort(), ['bin', 'share'])
  assert.match(program('upgrade', '--check'), /Status: up to date/)
  console.log(`Offline upgrade smoke passed (${platform}, ${installed} -> ${next}, including rollback)`)
} finally {
  rmSync(stage, { recursive: true, force: true })
}
