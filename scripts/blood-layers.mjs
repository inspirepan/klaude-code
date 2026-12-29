// The compiler resolves calls, type references and methods before reporting edges.
import { readFileSync } from 'node:fs'

const allowed = {
  common: [],
  acp: [], auth: [], config: [], files: [], flow: [], llm: [], mcp: [], net: [],
  retrieval: [], session: [], shell: [], tui: [], upgrade: [],
  context: ['config', 'session'],
  diagnostics: ['llm'],
  peer: ['session'],
  prompts: ['config', 'files'],
  tasks: ['files'],
  web: ['config', 'prompts', 'session'],
  worker: ['config', 'peer', 'prompts', 'session'],
  headless: ['config', 'peer', 'worker'],
  runtime: [
    'acp', 'auth', 'config', 'context', 'diagnostics', 'files', 'flow', 'llm',
    'mcp', 'net', 'peer', 'prompts', 'retrieval', 'session', 'shell', 'tasks',
  ],
  cli: [], // Composition root. No module may depend on it.
}

const namespaces = {
  cli: ['klaude'], config: ['cfg'], context: ['ctx'], session: ['sessions'],
  common: ['flow', 'json', 'kc', 'outputs', 'rpc', 'shell', 'strings', 'tokens'],
}

const local = dir => !dir.startsWith('.blood/pkgs/')
const violations = new Set()
const input = JSON.parse(readFileSync(0, 'utf8'))
if (process.argv.includes('--names')) {
  // A private free function is shared by files in its namespace.
  const seen = new Set()
  for (const { name, file } of input) {
    if (!local(file) || file.startsWith('/') || file.startsWith('std/')) continue
    const area = file.split('/')[0]
    const ns = name.split('.')[0]
    seen.add(area)
    if (!Object.hasOwn(allowed, area) || !(namespaces[area] ?? [area]).includes(ns)) {
      violations.add(`Unexpected namespace ${ns} in ${file}`)
    }
  }
  for (const area of Object.keys(allowed)) {
    if (!seen.has(area)) violations.add(`Missing Blood module ${area}`)
  }
} else {
  const { deps, cycles, skipped } = input
  if (skipped !== 0 || !deps.length) violations.add('Incomplete Blood dependency graph')
  for (const cycle of cycles) {
    if (cycle.some(local)) violations.add('Cycle through ' + cycle.join(' -> '))
  }
  for (const { from, to } of deps) {
    if (!local(from) || !local(to)) continue
    if (!Object.hasOwn(allowed, from) || !Object.hasOwn(allowed, to)) {
      violations.add(`Unclassified dependency ${from} -> ${to}`)
    } else if (from !== 'cli' && to !== 'common' && !allowed[from].includes(to)) {
      violations.add(`Forbidden dependency ${from} -> ${to}`)
    }
  }
}
if (violations.size) {
  console.error([...violations].join('\n'))
  process.exitCode = 1
} else {
  console.log(process.argv.includes('--names') ? 'ok: Blood namespaces' : 'ok: Blood module boundaries')
}
