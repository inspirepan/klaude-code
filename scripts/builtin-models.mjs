import { deepStrictEqual } from 'node:assert'
import { execFileSync } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'

const builtin = new URL('../assets/config/assets/builtin_config.yaml', import.meta.url)
const catalogURL = 'https://models.dev/experimental/v2.0/api.json'
const sources = new Map([
  ['moonshot-cn', 'moonshotai-cn'], ['moonshot-ai', 'moonshotai'], ['aws-bedrock', 'amazon-bedrock'],
])
const protocols = {
  openai: 'chat-completions', openrouter: 'chat-completions', anthropic: 'messages',
  google: 'generate-content', responses: 'responses', bedrock: 'converse', chatgpt_oauth: 'responses',
}
const efforts = new Set(['minimal', 'low', 'medium', 'high', 'xhigh', 'max'])
const usage = 'node scripts/builtin-models.mjs PROVIDER [MODEL_ID ...] [--name SELECTOR] [--source PROVIDER] [--catalog FILE] [--write]'

function yamlLibrary() {
  const require = createRequire(import.meta.url)
  const paths = ['.', '../web/'].map(path => fileURLToPath(new URL(path, import.meta.url)))
  try {
    return require(require.resolve('yaml', { paths }))
  } catch {
    throw new Error('Install the YAML parser with npm install --prefix scripts --no-save --no-package-lock --ignore-scripts yaml@2.9.1')
  }
}

function eligible(model, api) {
  return model.type === 'chat' && model.status !== 'deprecated' && model.api?.[api]
    && model.capabilities?.tools?.supported === true
    && model.modalities?.input?.includes('text') && model.modalities?.output?.includes('text')
}

function baseCost(text) {
  const cache = text?.input?.cache
  const rates = {
    input: text?.input?.price, output: text?.output?.price, cache_read: cache?.read,
    cache_write: cache?.write?.['5m'] ?? cache?.write, cache_write_1h: cache?.write?.['1h'],
  }
  const cost = Object.fromEntries(Object.entries(rates).filter(([, v]) => Number.isFinite(v) && v >= 0))
  if (cost.input != null && cost.output != null) return cost
}

function newModel(model, name) {
  if (!/^[a-z0-9][a-z0-9._:/+-]*$/i.test(name)) throw new Error('Choose a simple selector with --name')
  const { id, limit: { context, output } = {} } = model
  if (!Number.isSafeInteger(context) || context <= 0) throw new Error(`Missing context limit for ${id}`)
  const row = { model_name: name, model_label: model.name, model_id: id }
  if (Number.isSafeInteger(output) && output > 0 && output < context) row.max_tokens = output
  else console.error(`${id}: review output limit, leaving Klaude's default`)
  row.context_limit = context
  row.supports_vision = model.modalities.input.some(m => m === 'image' || m.startsWith('image/'))
  const levels = model.capabilities.reasoning?.effort?.filter(level => efforts.has(level))
  if (levels?.length) row.supported_efforts = levels
  const cost = baseCost(model.cost?.text)
  if (cost) row.cost = cost
  return row
}

function list(models, rows) {
  const configured = new Map(rows.map(row => [row.model_id, row]))
  const lines = ['Status\tModel ID\tCatalog context/output\tLocal context/output']
  for (const id of [...models.keys()].sort()) {
    const { context, output } = models.get(id).limit ?? {}
    const row = configured.get(id)
    const local = row ? `${row.context_limit}/${row.max_tokens ?? 'default'}` : ''
    lines.push([row ? 'saved' : 'new', id, `${context ?? '?'}/${output ?? '?'}`, local].join('\t'))
  }
  return lines.join('\n')
}

export function run(args, path = builtin) {
  const { values, positionals: [provider, ...ids] } = parseArgs({
    args, allowPositionals: true,
    options: {
      catalog: { type: 'string' }, source: { type: 'string' }, name: { type: 'string' },
      write: { type: 'boolean' }, help: { type: 'boolean' },
    },
  })
  if (values.help) return usage + '\nOmit IDs to list candidates. Specify IDs to preview. Add --write to apply.'
  if (values.write && !ids.length) throw new Error('--write requires an explicit model ID')
  if (values.name != null && ids.length !== 1) throw new Error('--name requires exactly one ID')

  const yaml = yamlLibrary()
  const original = readFileSync(path, 'utf8')
  const doc = yaml.parseDocument(original, { merge: true })
  if (doc.errors.length) throw doc.errors[0]
  const config = doc.toJS()
  const providers = config.provider_list
  const index = providers.findIndex(p => p.provider_name === provider)
  if (index < 0) throw new Error(usage + '\nProviders: ' + providers.map(p => p.provider_name).join(', '))
  const { protocol, model_list: rows } = providers[index]
  const upstream = values.source ?? sources.get(provider) ?? provider
  const catalog = JSON.parse(values.catalog ? readFileSync(values.catalog, 'utf8')
    : execFileSync('curl', ['-qfsS', '--max-time', '30', catalogURL], { maxBuffer: 64 * 1024 * 1024 }))
  if (!catalog[upstream]?.models) throw new Error(`No catalog for ${upstream}. Use --source only for a verified compatible provider.`)
  if (values.source) console.error('Check model access and limits on the target provider.')
  const models = new Map(Object.values(catalog[upstream].models)
    .filter(m => eligible(m, protocols[protocol])).map(m => [m.id, m]))
  if (!ids.length) return list(models, rows)

  const names = new Set(rows.flatMap(row => [row.model_name, ...(row.model_alias ?? [])]))
  const additions = []
  for (const id of new Set(ids)) {
    if (!models.has(id)) throw new Error(`No compatible tool-calling chat model ${id} for ${provider}`)
    if (rows.some(row => row.model_id === id)) throw new Error(`${id} is already configured. Review custom settings manually.`)
    const name = values.name ?? id
    if (names.has(name)) throw new Error(`Selector already used: ${name}. Choose another --name.`)
    names.add(name)
    additions.push(newModel(models.get(id), name))
  }
  const at = doc.getIn(['provider_list', index, 'model_list']).range[1]
  const block = additions.map(row => yaml.stringify([row], { lineWidth: 0 }).trimEnd().replace(/^/gm, '  ')).join('\n\n')
  const result = original.slice(0, at) + '\n' + block + '\n' + original.slice(at)
  rows.push(...additions)
  deepStrictEqual(yaml.parse(result, { merge: true }), config, 'Unexpected changes to existing configuration')
  if (values.write) writeFileSync(path, result)
  const status = values.write ? 'Added' : 'Preview only. Repeat with --write to add'
  return `${status} to ${provider}:\n${block}\nReview base prices, tiers, peak rates, effort defaults and routing.`
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  try {
    console.log(run(process.argv.slice(2)))
  } catch (error) {
    console.error('builtin-models:', error.message)
    process.exitCode = 1
  }
}
