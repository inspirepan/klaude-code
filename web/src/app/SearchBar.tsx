import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { SessionSearchResult } from '../adapter/index.ts'
import type { TrajectoryTranslate } from '../locale.ts'
import { HISTORY_PAGE_LIMIT, searchSession } from './api.ts'
import {
  MAX_JUMP_PAGES, createSearchRunner, pagesToReachLine, partitionSearchMatches,
  type SearchJumpOutcome, type SearchRunner,
} from './search.ts'
import css from './SearchBar.module.css'

export interface SearchBarProps {
  readonly sessionId: string
  readonly query: string
  readonly firstLoadedLine: number | null
  readonly hasMore: boolean
  readonly onLoadUntilLine: (line: number) => Promise<SearchJumpOutcome>
  readonly t: TrajectoryTranslate
}

export function SearchBar({
  sessionId, query, firstLoadedLine, hasMore, onLoadUntilLine, t,
}: SearchBarProps) {
  const [result, setResult] = useState<SessionSearchResult | null>(null)
  const [loading, setLoading] = useState(false)
  const [capped, setCapped] = useState(false)
  const runnerRef = useRef<SearchRunner | null>(null)

  useEffect(() => {
    setResult(null)
    const runner = createSearchRunner<SessionSearchResult>({
      run: (text, signal) => searchSession(sessionId, text, { signal }),
      onResult: (_text, value) => { setResult(value) },
    })
    runnerRef.current = runner
    return () => {
      runner.dispose()
      runnerRef.current = null
    }
  }, [sessionId])

  const trimmed = query.trim()
  const wanted = hasMore ? trimmed : ''
  useEffect(() => {
    runnerRef.current?.request(wanted)
  }, [sessionId, wanted])

  const partition = useMemo(
    () => partitionSearchMatches(result?.matches ?? [], firstLoadedLine),
    [firstLoadedLine, result],
  )
  const target = partition.earliestUnloadedLine
  const pages = target === null
    ? 0
    : pagesToReachLine(firstLoadedLine, target, HISTORY_PAGE_LIMIT)

  const jump = useCallback(async () => {
    if (target === null) return
    setCapped(false)
    setLoading(true)
    try {
      const outcome = await onLoadUntilLine(target)
      setCapped(!outcome.reached)
    } finally {
      setLoading(false)
    }
  }, [onLoadUntilLine, target])

  if (trimmed === '' || !hasMore || result === null || result.query !== trimmed) return null
  if (partition.unloaded.length === 0) return null

  return (
    <div className={css.bar} aria-label={t('klaude.search.aria')}>
      <span className={css.text} role="status" aria-live="polite">
        {loading
          ? t('klaude.search.loading', { line: firstLoadedLine ?? 0 })
          : t('klaude.search.unloaded', {
            count: partition.unloaded.length,
            total: result.total,
          })}
      </span>
      {pages > 1 && !loading && (
        <span className={css.note}>{t('klaude.search.pages', { pages })}</span>
      )}
      {result.truncated && !loading && (
        <span className={css.note}>
          {t('klaude.search.truncated', { limit: result.matches.length })}
        </span>
      )}
      {capped && !loading && (
        <span className={css.note}>{t('klaude.search.capped', { pages: MAX_JUMP_PAGES })}</span>
      )}
      <span className={css.spacer} />
      <button
        type="button"
        className={css.action}
        disabled={loading}
        onClick={() => { void jump() }}
      >
        {capped ? t('klaude.search.more') : t('klaude.search.jump')}
      </button>
    </div>
  )
}
