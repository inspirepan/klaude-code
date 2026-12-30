import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, lstatSync, readFileSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { basename, extname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../', import.meta.url))
const require = createRequire(new URL('../web/package.json', import.meta.url))
const baseline = new URL('./comment-baseline.json', import.meta.url)

function slashComments(source, blood, emit) {
  function quoted(i, quote) {
    for (i += quote.length; i < source.length;) {
      if (source.startsWith(quote, i)) return i + quote.length
      if (blood && quote !== "'" && source.startsWith('${', i)) i = scan(i + 2, 1)
      else i += source[i] === '\\' ? 2 : 1
    }
    throw new Error('unterminated string')
  }

  function scan(i, depth) {
    while (i < source.length) {
      if (source.startsWith('//', i)) {
        const end = source.indexOf('\n', i + 2)
        emit(i, end < 0 ? source.length : end)
        i = end < 0 ? source.length : end
      } else if (source.startsWith('/*', i)) {
        const end = source.indexOf('*/', i + 2)
        if (end < 0) throw new Error('unterminated comment')
        emit(i, end + 2)
        i = end + 2
      } else if (blood && source.startsWith('r#', i) && /^r#+"/.test(source.slice(i, i + 128))) {
        const start = source.indexOf('"', i)
        const suffix = '"' + source.slice(i + 1, start)
        const end = source.indexOf(suffix, start + 1)
        if (end < 0) throw new Error('unterminated raw string')
        i = end + suffix.length
      } else if (blood && source.startsWith('"""', i)) i = quoted(i, '"""')
      else if (source[i] === '"' || source[i] === "'") i = quoted(i, source[i])
      else {
        if (depth && source[i] === '{') depth++
        if (depth && source[i] === '}' && --depth === 0) return i + 1
        i++
      }
    }
    if (depth) throw new Error('unterminated interpolation')
  }
  scan(0, 0)
}

function hashComments(source, file, emit) {
  const ignore = file === '.gitignore'
  const make = basename(file) === 'Makefile'
  let quote = ''
  let delimiter
  for (const { 0: line, index } of source.matchAll(/^.+$/gm)) {
    if (delimiter) {
      if (line.trimStart() === delimiter) delimiter = undefined
      continue
    }
    if (ignore) {
      if (line.startsWith('#')) emit(index, index + line.length)
      continue
    }
    if (index === 0 && !make && /^#!\/(?:bin\/(?:ba)?sh|usr\/bin\/env (?:ba)?sh)$/.test(line)) continue
    const shell = !make || line.startsWith('\t')
    for (let i = 0; i < line.length; i++) {
      const c = line[i]
      if (c === '\\' && quote !== "'") i++
      else if (quote) {
        if (c === quote) quote = ''
      } else if (shell && (c === "'" || c === '"')) quote = c
      else if (shell && line.startsWith('<<', i)) {
        delimiter = /^<<-?\s*['"]?(\w+)/.exec(line.slice(i))?.[1]
      } else if (c === '#' && (!shell || i === 0 || /[\s;|&()<>]/.test(line[i - 1]))) {
        emit(index + i, index + line.length)
        break
      }
    }
  }
}

export function comments(file, source) {
  const ext = extname(file)
  const records = []
  function emit(start, end) {
    const text = source.slice(start, end).replace(/\r$/, '')
    const id = createHash('sha256').update(text).digest('hex')
    const line = source.slice(0, start).split('\n').length
    records.push({ file, line, text, key: file + ':' + id })
  }
  if (/\.[cm]?[jt]sx?$/.test(file)) {
    const plugins = []
    if (ext.includes('t')) plugins.push('typescript')
    if (ext.endsWith('x')) plugins.push('jsx')
    const ast = require('@babel/parser').parse(source, { sourceType: 'unambiguous', plugins })
    for (const { start, end } of ast.comments) emit(start, end)
  } else if (ext === '.css') {
    const scanner = require('postcss/lib/tokenize')(new (require('postcss').Input)(source))
    while (!scanner.endOfFile()) {
      const [type, , start, end] = scanner.nextToken()
      if (type === 'comment') emit(start, end + 1)
    }
  } else if (ext === '.yaml' || ext === '.yml') {
    function walk(token) {
      if (!token || typeof token !== 'object') return
      if (token.type === 'comment') emit(token.offset, token.offset + token.source.length)
      else for (const child of Object.values(token)) walk(child)
    }
    for (const token of new (require('yaml').Parser)().parse(source)) walk(token)
  } else if (ext === '.html' || ext === '.svg') {
    const { JSDOM } = require('jsdom')
    const dom = new JSDOM(source, { includeNodeLocations: true })
    const doc = dom.window.document
    const walk = doc.createTreeWalker(doc, dom.window.NodeFilter.SHOW_COMMENT)
    while (walk.nextNode()) {
      const { startOffset, endOffset } = dom.nodeLocation(walk.currentNode)
      emit(startOffset, endOffset)
    }
    dom.window.close()
  } else if (ext === '.json') JSON.parse(source)
  else if (ext === '.blood' || file === 'blood/package.lock') slashComments(source, true, emit)
  else if (['.c', '.h', '.cpp', '.hpp'].includes(ext)) slashComments(source, false, emit)
  else if (['.sh', '.bash'].includes(ext) || ['Makefile', '.gitignore'].includes(basename(file)) || source.startsWith('#!')) hashComments(source, file, emit)
  return records
}

export function ratchet(records, allowed) {
  const remaining = {}
  const added = []
  for (const record of records) {
    const key = record.key
    const count = (remaining[key] ?? 0) + 1
    if (count > (allowed[key] ?? 0)) added.push(record)
    else remaining[key] = count
  }
  const stale = Object.keys(allowed).filter(key => allowed[key] !== remaining[key])
  return { added, remaining, stale }
}

function scanTree() {
  const paths = execFileSync('git', ['ls-files', '-co', '--exclude-standard', '-z'], { cwd: root, encoding: 'utf8' })
  const records = []
  for (const file of new Set(paths.split('\0'))) {
    const path = resolve(root, file)
    if (!file || !existsSync(path) || !lstatSync(path).isFile()) continue
    if (/\.(?:md|txt|ttf|woff2?|zip)$/.test(file)) continue
    if (file.endsWith('.py')) throw new Error(file + ': Python belongs in the frozen reference')
    try {
      records.push(...comments(file, readFileSync(path, 'utf8')))
    } catch (error) {
      throw new Error(file + ': ' + error.message)
    }
  }
  return records
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const records = scanTree()
  const allowed = JSON.parse(readFileSync(baseline, 'utf8'))
  const { added, remaining, stale } = ratchet(records, allowed)
  const mode = process.argv[2]
  if (mode === '--json') console.log(JSON.stringify(records, null, 2))
  else if (added.length) {
    for (const item of added) console.error(item.file + ':' + item.line + ': new comment')
    process.exitCode = 1
  } else if (mode === '--shrink') writeFileSync(baseline, JSON.stringify(remaining, null, 2) + '\n')
  else if (stale.length) {
    console.error('Remove obsolete entries with node scripts/comments.mjs --shrink')
    process.exitCode = 1
  } else console.log('Comments remaining:', records.length)
}
