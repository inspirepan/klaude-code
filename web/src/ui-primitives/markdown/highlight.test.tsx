import { createRoot } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { expect, it, vi } from 'vitest'
import { CodeBlock } from './CodeBlock.tsx'
import { grammarLoadCount, highlightToHtml, subscribeGrammarLoaded } from './highlight.ts'

it.each(['jsx', 'tsx'])('loads %s once and repaints code blocks', async (lang) => {
  const code = 'const view = <button disabled={true}>Go</button>'
  const count = grammarLoadCount()
  expect(highlightToHtml(code, lang)).toBeUndefined()
  const ready = Promise.withResolvers<void>()
  const unsubscribe = subscribeGrammarLoaded(() => ready.resolve())
  const host = document.createElement('div')
  const root = createRoot(host)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  try {
    act(() => root.render(
      <CodeBlock code={code} lang={lang} copyLabel="copy" copiedLabel="done" />,
    ))
    expect(host.querySelectorAll('pre.shiki')).toHaveLength(0)
    await act(async () => { await ready.promise })
    expect(grammarLoadCount()).toBe(count + 1)
    const block = host.querySelector('pre.shiki')
    expect(block).not.toBeNull()
    expect(block?.textContent).toBe(code)
    const tokens = [...(block?.querySelectorAll('.line > span') ?? [])]
      .map(token => token.textContent?.trim())
    expect(tokens).toEqual(expect.arrayContaining(['button', 'disabled', 'true']))
    expect(tokens.filter(token => token === 'button')).toHaveLength(2)
    expect(highlightToHtml(code, lang.toUpperCase())).not.toBe(highlightToHtml(code, 'ts'))
  } finally {
    unsubscribe()
    act(() => root.unmount())
    vi.unstubAllGlobals()
  }
})
