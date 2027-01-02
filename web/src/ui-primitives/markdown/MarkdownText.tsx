import { memo, useMemo } from 'react'
import type { ReactNode } from 'react'
import { parseGfmWithMath } from './parse.ts'
import {
  collectReferenceTargets, createReferenceTargets, renderBlocks, renderFootnoteSection,
  wrapBlockChildren,
} from './render.tsx'
import type { MarkdownLabels, MarkdownRenderContext } from './render.tsx'
import 'katex/dist/katex.min.css'
import css from './MarkdownText.module.css'

export type { MarkdownCodeLabels, MarkdownLabels } from './render.tsx'

function renderSettled(text: string, labels: MarkdownLabels): ReactNode[] {
  const root = parseGfmWithMath(text)
  const targets = createReferenceTargets()
  collectReferenceTargets(root.children, targets)
  const context: MarkdownRenderContext = {
    labels,
    targets,
    footnoteOrder: [],
    footnoteCounts: new Map(),
  }
  const blocks = wrapBlockChildren(renderBlocks(root.children, context), false)
  const section = renderFootnoteSection(context)
  return section === null ? blocks : [...blocks, '\n', section]
}

export const MarkdownText = memo(function MarkdownText({ text, labels }: {
  text: string
  labels: MarkdownLabels
}) {
  const children = useMemo(() => renderSettled(text, labels), [text, labels])
  return <div className={css.markdown}>{children}</div>
})
