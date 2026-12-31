import assert from 'node:assert/strict'
import { mkdtempDisposableSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import { run } from '../../../scripts/builtin-models.mjs'

const source = `provider_list:
- provider_name: gateway
  protocol: openai
  api_key: \${SOME_KEY}
  model_list:
  - &old
    model_name: old
    model_alias: [ custom ]
    model_id: existing
    context_limit: 400000 # local override

- provider_name: second
  protocol: openai
  model_list:
  - *old
`

function fixture(t) {
  const dir = mkdtempDisposableSync(join(tmpdir(), 'klaude-catalog-'))
  t.after(() => dir.remove())
  const path = join(dir.path, 'builtin_config.yaml')
  const catalog = join(dir.path, 'catalog.json')
  const model = {
    name: 'New: Model', type: 'chat', api: { 'chat-completions': { base_url: 'https://example.test' } },
    capabilities: { tools: { supported: true }, reasoning: { effort: ['low', 'unknown'] } },
    modalities: { input: ['text'], output: ['text'] }, limit: { context: 900000, output: 32000 },
    cost: { text: { input: { price: 1, cache: { read: 0.2, write: { '5m': 2, '1h': 3 } } }, output: { price: 5 } } },
  }
  const models = {
    existing: { ...model, id: 'existing' }, first: { ...model, id: 'first' }, second: { ...model, id: 'second' },
    unsupported: { ...model, id: 'unsupported', api: { messages: {} } },
    obsolete: { ...model, id: 'obsolete', status: 'deprecated' },
    plain: { ...model, id: 'plain', capabilities: {} },
  }
  writeFileSync(path, source)
  writeFileSync(catalog, JSON.stringify({ gateway: { models } }))
  return { invoke: (...args) => run(['gateway', '--catalog', catalog, ...args], path), read: () => readFileSync(path, 'utf8') }
}

test('listing and preview preserve local limits and filter incompatible models', t => {
  const { invoke, read } = fixture(t)
  const list = invoke()
  assert.match(list, /saved\texisting\t900000\/32000\t400000\/default/)
  assert.doesNotMatch(list, /unsupported|plain|obsolete/)
  assert.match(invoke('first'), /Preview only/)
  assert.equal(read(), source)
})

test('only explicit selections are inserted without changing YAML anchors or credentials', t => {
  const { invoke, read } = fixture(t)
  invoke('first', '--name', 'custom-name', '--write')
  const saved = read()
  assert.equal(saved.replace(/\n\n  - model_name: custom-name[\s\S]*?(?=\n\n- provider_name: second)/, ''), source)
  assert.match(saved, /model_id: first/)
  assert.match(saved, /supports_vision: false/)
  assert.match(saved, /cache_write_1h: 3/)
  assert.doesNotMatch(saved, /example.test|unknown|model_id: second/)
  assert.throws(() => invoke('first', '--write'), /already configured/)
  assert.equal(read(), saved)
})

test('empty, invalid or conflicting selections do not partially update YAML', t => {
  const { invoke, read } = fixture(t)
  assert.throws(() => invoke('--write'), /explicit/)
  assert.throws(() => invoke('first', 'unsupported', '--write'), /compatible/)
  assert.throws(() => invoke('first', '--name', 'custom', '--write'), /already used/)
  assert.equal(read(), source)
  invoke('first', 'second', 'first', '--write')
  assert.deepEqual(read().match(/model_id: (first|second)/g), ['model_id: first', 'model_id: second'])
})
