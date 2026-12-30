import { createRoot } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { expect, it, vi } from 'vitest'
import { CodeBlock } from './CodeBlock.tsx'
import { grammarLoadCount, highlightLines, subscribeGrammarLoaded } from './highlight.ts'

it.each(['jsx', 'tsx'])('loads %s once and repaints both final and streaming blocks', async (lang) => {
  const code = 'const view = <button disabled={true}>Go</button>'
  const count = grammarLoadCount()
  expect(highlightLines(code, lang)).toBeUndefined()
  const ready = Promise.withResolvers<void>()
  const unsubscribe = subscribeGrammarLoaded(() => ready.resolve())
  const host = document.createElement('div')
  const root = createRoot(host)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  try {
    act(() => root.render(<>{[false, true].map(streaming =>
      <CodeBlock key={String(streaming)} code={code} lang={lang} streaming={streaming} copyLabel="copy" copiedLabel="done" />,
    )}</>))
    expect(host.querySelectorAll('pre.shiki')).toHaveLength(0)
    await act(async () => { await ready.promise })
    expect(grammarLoadCount()).toBe(count + 1)
    const blocks = host.querySelectorAll('pre.shiki')
    expect(blocks).toHaveLength(2)
    for (const block of blocks) {
      expect(block.textContent).toBe(code)
      const tokens = [...block.querySelectorAll('.line > span')].map(token => token.textContent?.trim())
      expect(tokens).toEqual(expect.arrayContaining(['button', 'disabled', 'true']))
      expect(tokens.filter(token => token === 'button')).toHaveLength(2)
    }
    expect(highlightLines(code, lang.toUpperCase())).not.toEqual(highlightLines(code, 'ts'))
  } finally {
    unsubscribe()
    act(() => root.unmount())
    vi.unstubAllGlobals()
  }
})
