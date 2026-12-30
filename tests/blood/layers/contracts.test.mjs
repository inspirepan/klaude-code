import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, join } from 'node:path'
import { test } from 'node:test'

const require = createRequire(new URL('../../../web/package.json', import.meta.url))
const ts = require('typescript')
const yaml = require('yaml')
const read = path => readFileSync(path, 'utf8')
const metadataOf = file => yaml.parse(read(file).split(/^---\s*$/m)[1])

test('project instructions stay within the measured budget and skills stay opt-in', () => {
  const files = execFileSync('git', ['ls-files', '-co', '--exclude-standard', '-z'], { encoding: 'utf8' })
  const paths = files.split('\0').filter(path => path && existsSync(path))
  const rules = paths.filter(p => /(^|\/)(AGENTS?(\.override)?\.md|CLAUDE\.md|\.cursorrules|\.cursor\/rules\/.*)$/.test(p))
  assert.ok(rules.every(p => p === 'AGENTS.md'), rules.join(', '))
  assert.ok(rules.reduce((bytes, p) => bytes + Buffer.byteLength(read(p)), 0) <= 28)
  const skills = paths.filter(p => /(^|\/)(\.agents|\.claude|\.klaude|\.config\/agents)\/skills\/.*\/SKILL\.md$/.test(p))
  assert.ok(skills.includes('.claude/skills/delete-comment/SKILL.md'))
  for (const file of skills) {
    const metadata = metadataOf(file)
    assert.equal(metadata.name, file.split('/').at(-2))
    assert.equal(metadata['disable-model-invocation'], true, file)
    if (metadata.name === 'delete-comment') assert.equal(metadata.metadata?.['klaude-command'], 'true')
    assert.ok(metadata.description.trim())
  }
})

function checkAdapter(name, source) {
  const ast = ts.createSourceFile(name, source, ts.ScriptTarget.Latest)
  function visit(node) {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) {
      if (node.moduleSpecifier) assert.match(node.moduleSpecifier.text, /^(\.\/|\.\.\/(contract|trajectory)\/)[\w/-]+\.ts$/, name)
    }
    if (ts.isIdentifier(node)) assert.doesNotMatch(node.text, /^(window|document|fetch|XMLHttpRequest|WebSocket|localStorage|sessionStorage|navigator|require)$/, name)
    assert.notEqual(node.kind, ts.SyntaxKind.ImportKeyword, name)
    ts.forEachChild(node, visit)
  }
  visit(ast)
}

test('ledger adapters have no direct dependencies on the browser, network or UI framework', () => {
  for (const file of readdirSync('web/src/adapter', { recursive: true })) {
    if (/\.[tj]sx?$/.test(file) && !file.includes('.test.')) checkAdapter(file, read('web/src/adapter/' + file))
  }
  for (const code of ['fetch("/")', 'window.open("/")', 'import React from "react"', 'import("./side-effect.ts")']) {
    assert.throws(() => checkAdapter('adapter.ts', code), assert.AssertionError)
  }
})

const assets = readdirSync('assets', { recursive: true }).filter(path => path.endsWith('.md'))
const { SCHEMAS, PROFILES, BUNDLES } = Object.fromEntries(
  [...read('blood/prompts/declarations.blood').matchAll(/const PROMPT_(SCHEMAS|PROFILES|BUNDLES): str = r##"([\s\S]*?)"##/g)]
    .map(([, key, json]) => [key, JSON.parse(json)]),
)

test('tool and agent declarations agree with the packaged prompts', () => {
  const resources = PROFILES.map(p => p.prompt_file)
  for (const [name, schema] of Object.entries(SCHEMAS)) {
    assert.equal(name, schema.name)
    assert.equal(schema.input_schema.type, 'object', name)
    assert.ok(schema.resource || schema.description?.trim(), name)
    resources.push(schema.resource)
  }
  assert.deepEqual(SCHEMAS.Agent.input_schema.properties.type.enum.toSorted(), PROFILES.map(p => p.name).sort())
  assert.deepEqual(resources.filter(Boolean).sort(), assets.filter(p => /^(tool|prompts\/sub_agents)\//.test(p)).sort())
  for (const path of assets) {
    const text = read(join('assets', path))
    assert.ok(text.trim(), path)
    assert.doesNotMatch(text, /src\/klaude_code\/|pdfplumber/, path)
  }
})

test('built-in skills have discoverable names and reachable references', () => {
  const root = 'assets/skill/builtin_skills'
  assert.deepEqual(BUNDLES.toSorted(), readdirSync(root).sort())
  for (const name of BUNDLES) {
    const dir = join(root, name)
    const path = join(dir, 'SKILL.md')
    const metadata = metadataOf(path)
    assert.equal(metadata.name, name)
    assert.ok(metadata.description.trim(), name)
    const links = checkLinks(path)
    for (const file of readdirSync(dir, { recursive: true })) {
      if (file.startsWith('references/') && file.endsWith('.md')) assert.ok(links.has(file), file)
    }
  }
})

function checkLinks(path) {
  const links = new Set()
  for (const [, link] of read(path).matchAll(/\]\((?!https?:|#)([^)#]+)[^)]*\)/g)) {
    assert.ok(existsSync(join(dirname(path), link)), path + ' → ' + link)
    links.add(link)
  }
  return links
}

test('current documentation links resolve', () => {
  for (const path of ['README.md', 'docs/configuration.md', 'THIRD_PARTY_NOTICES.md',
    'docs/adr/0001-native-runtime.md', 'docs/tasks/blood-port/progress.md']) {
    checkLinks(path)
  }
})
