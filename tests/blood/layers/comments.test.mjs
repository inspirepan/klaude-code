import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { comments, ratchet } from '../../../scripts/comments.mjs'

function found(file, body) {
  return comments(file, body).map(({ line, text }) => [line, text])
}

test('Blood retains data inside raw, triple and interpolated strings', () => {
  const sample = [
    'let a = r##"https://t.example/#" // data"##',
    'let b = """',
    '// template',
    '"""',
    'let c = "${f({key: "// data"} /* expression */)}" // tail',
    'let char = \'/\'',
    '/// doc',
  ]
  assert.deepEqual(found('a.blood', sample.join('\n')), [[5, '/* expression */'], [5, '// tail'], [7, '/// doc']])
  assert.throws(() => comments('bad.blood', '"open'), /unterminated/)
  assert.throws(() => comments('bad.blood', 'r#"open'), /unterminated/)
})

test('C, CSS and markup distinguish strings and multi-line comments', () => {
  assert.deepEqual(found('a.c', '#include <a>\nchar *p = "\\"//"; /* x\ny */ // z'), [[2, '/* x\ny */'], [3, '// z']])
  assert.deepEqual(found('a.css', 'a{content:"/* text */";color:red/**/blue;}'), [[1, '/**/']])
  assert.deepEqual(found('a.html', '<b title="<!-- text -->"><!-- x --></b>'), [[1, '<!-- x -->']])
})

test('JavaScript, JSX and TypeScript handle comment-like syntax', () => {
  assert.deepEqual(found('a.mjs', 'const r = /\\/\\//; // inline'), [[1, '// inline']])
  assert.deepEqual(found('a.ts', 'let s: string = "//";\n/* istanbul ignore next */'), [[2, '/* istanbul ignore next */']])
  assert.deepEqual(found('a.tsx', 'const a = <p>// text{/* x */}</p>'), [[1, '/* x */']])
})

test('shell comments exclude interpreter, expansions, arguments and heredocs', () => {
  const script = [
    '#!/bin/sh', 'echo $# ${path##*/} a#b "# quote" \\# # note',
    "cat <<'HERE'", '# fixture', 'HERE', 'echo x;# last',
  ]
  assert.deepEqual(found('scripts/tool', script.join('\n')), [[2, '# note'], [6, '# last']])
  assert.deepEqual(found('a.sh', '#!/bin/sh # note'), [[1, '#!/bin/sh # note']])
  assert.deepEqual(found('Makefile', 'X=a# var\n\tprintf "#data" # cmd'), [[1, '# var'], [2, '# cmd']])
  assert.deepEqual(found('.gitignore', '\\#keep\n# drop'), [[2, '# drop']])
})

test('YAML block scalars are data, inline and standalone comments are counted', () => {
  const yaml = 'a: "#text" # x\nb: |\n  # body\n# y'
  assert.deepEqual(found('a.yml', yaml), [[1, '# x'], [4, '# y']])
  assert.throws(() => comments('a.json', '{/* invalid */}'))
})

test('ratchet permits moved lines, rejects replacements, copies and moves between files', () => {
  const old = comments('one.blood', '// old\n// old')
  const key = old[0].key
  const inventory = { [key]: 2 }
  assert.deepEqual(ratchet(old, inventory), { added: [], remaining: inventory, stale: [] })
  const next = ratchet(comments('one.blood', '\n\n// old'), inventory)
  assert.deepEqual(next, { added: [], remaining: { [key]: 1 }, stale: [key] })
  for (const change of [old, comments('two.blood', '// old'), comments('one.blood', '// new')]) {
    assert.equal(ratchet(change, next.remaining).added.length, 1)
  }
  assert.deepEqual(ratchet([], next.remaining).remaining, {})
  assert.deepEqual(ratchet(old, {}).remaining, {})
})

test('the checked-in ratchet has reached zero', () => {
  const file = new URL('../../../scripts/comment-baseline.json', import.meta.url)
  assert.deepEqual(JSON.parse(readFileSync(file, 'utf8')), {})
})
