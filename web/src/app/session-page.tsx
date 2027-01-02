import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { SessionMeta, SessionSwarm, SystemContext, TrajectoryLineFocus } from '../adapter/index.ts'
import { buildTrajectorySnapshot, hasSwarmData } from '../adapter/index.ts'
import { TrajectoryView } from '../trajectory/TrajectoryView.tsx'
import type { TrajectoryOpenState, TrajectorySessionState } from '../trajectory/TrajectoryView.tsx'
import { t } from '../locale.ts'
import {
  SESSION_LIST_LIMIT, fetchHistoryPage, fetchSessionMeta, fetchSessionSwarm, fetchSessions,
  fetchSystemContext,
} from './api.ts'
import { useActualDuration } from './duration.ts'
import type { LoadedWindow } from './history.ts'
import { mergeHistoryTail } from './history.ts'
import { renderImages } from './render-images.tsx'
import { SearchBar } from './SearchBar.tsx'
import { SwarmPanel } from './SwarmPanel.tsx'
import { walkToLine, type SearchJumpOutcome } from './search.ts'
import { statusLabel } from './session-list-model.ts'
import css from './session-page.module.css'

const EMPTY_PAGE: LoadedWindow = { rows: [], hasMore: false, nextBeforeLine: null }

const HISTORY_POLL_MS = 2_000

function baseName(path: string | null): string | null {
  if (path === null || path === '') return null
  const parts = path.split('/').filter(part => part !== '')
  return parts[parts.length - 1] ?? path
}

export function SessionPage({ sessionId }: { sessionId: string }) {
  const [meta, setMeta] = useState<SessionMeta | null>(null)
  const [page, setPage] = useState<LoadedWindow>(EMPTY_PAGE)
  const [openState, setOpenState] = useState<TrajectoryOpenState>('loading')
  const [failure, setFailure] = useState<string | null>(null)
  const [loadingOlder, setLoadingOlder] = useState(false)
  const [actualDuration, setActualDuration] = useActualDuration()
  const [systemContext, setSystemContext] = useState<SystemContext | undefined>(undefined)
  const [swarm, setSwarm] = useState<SessionSwarm | null>(null)
  const [knownSessionIds, setKnownSessionIds] = useState<ReadonlySet<string>>(() => new Set())
  const [searchQuery, setSearchQuery] = useState('')
  const [focusLine, setFocusLine] = useState<TrajectoryLineFocus | null>(null)

  const pageRef = useRef<LoadedWindow>(EMPTY_PAGE)
  const queueRef = useRef<Promise<unknown>>(Promise.resolve())
  const readyRef = useRef(false)
  const sessionIdRef = useRef(sessionId)
  sessionIdRef.current = sessionId

  const enqueue = useCallback(<T,>(job: () => Promise<T>): Promise<T> => {
    const next = queueRef.current.then(job, job)
    queueRef.current = next.then(() => undefined, () => undefined)
    return next
  }, [])

  const commit = useCallback((window: LoadedWindow) => {
    pageRef.current = window
    setPage(window)
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    setMeta(null)
    setSwarm(null)
    commit(EMPTY_PAGE)
    setFailure(null)
    setOpenState('loading')
    setFocusLine(null)
    readyRef.current = false
    void (async () => {
      try {
        const [sessionMeta, history, sessionSwarm] = await Promise.all([
          fetchSessionMeta(sessionId, controller.signal),
          fetchHistoryPage(sessionId, {}, controller.signal),
          fetchSessionSwarm(sessionId, controller.signal).catch(() => null),
        ])
        if (controller.signal.aborted) return
        setMeta(sessionMeta)
        setSwarm(sessionSwarm)
        commit({
          rows: history.rows,
          hasMore: history.has_more,
          nextBeforeLine: history.next_before_line,
        })
        readyRef.current = true
        setOpenState('open')
      } catch (error) {
        if (controller.signal.aborted) return
        setFailure(error instanceof Error ? error.message : String(error))
        setOpenState('error')
      }
    })()
    return () => { controller.abort() }
  }, [commit, sessionId])

  useEffect(() => {
    let live = true
    setSystemContext(undefined)
    void fetchSystemContext(sessionId).then((context) => {
      if (live) setSystemContext(context)
    })
    return () => { live = false }
  }, [sessionId])

  const loadOlder = useCallback(async (): Promise<boolean> => enqueue(async () => {
    const window = pageRef.current
    const before = window.nextBeforeLine
    if (before === null || !window.hasMore) return false
    setLoadingOlder(true)
    try {
      const older = await fetchHistoryPage(sessionId, { beforeLine: before })
      if (sessionIdRef.current !== sessionId) return false
      commit({
        rows: [...older.rows, ...pageRef.current.rows],
        hasMore: older.has_more,
        nextBeforeLine: older.next_before_line,
      })
      return older.has_more
    } catch (error) {
      setFailure(error instanceof Error ? error.message : String(error))
      return false
    } finally {
      setLoadingOlder(false)
    }
  }), [commit, enqueue, sessionId])

  const loadUntilLine = useCallback((line: number): Promise<SearchJumpOutcome> => {
    setFocusLine({ line })
    return walkToLine({ targetLine: line, window: () => pageRef.current, loadOlder })
  }, [loadOlder])

  const pullTail = useCallback((signal?: AbortSignal) => {
    return enqueue(async () => {
      if (!readyRef.current || signal?.aborted) return
      try {
        const result = await mergeHistoryTail(
          pageRef.current,
          query => fetchHistoryPage(sessionId, query, signal),
        )
        if (signal?.aborted || sessionIdRef.current !== sessionId) return
        if (result.landed.length === 0 && !result.refreshed) return
        commit(result.window)
      } catch (error) {
        if (signal?.aborted || sessionIdRef.current !== sessionId) return
        setFailure(error instanceof Error ? error.message : String(error))
      }
    })
  }, [commit, enqueue, sessionId])

  const memberSessionKey = useMemo(
    () => (swarm?.members ?? [])
      .map(member => member.session_id)
      .filter(id => id !== '')
      .sort()
      .join('\u0000'),
    [swarm?.members],
  )

  useEffect(() => {
    if (!hasSwarmData(swarm) || memberSessionKey === '') return
    const controller = new AbortController()
    void fetchSessions(SESSION_LIST_LIMIT, controller.signal)
      .then((rows) => {
        if (controller.signal.aborted) return
        setKnownSessionIds(new Set(rows.map(row => row.id)))
      })
      .catch(() => undefined)
    return () => { controller.abort() }
  }, [memberSessionKey, swarm?.active])

  useEffect(() => {
    let active = true
    let pending = false
    let controller: AbortController | null = null
    const poll = async () => {
      if (pending || document.hidden || !readyRef.current) return
      pending = true
      controller = new AbortController()
      const { signal } = controller
      try {
        const [fresh, freshSwarm] = await Promise.all([
          fetchSessionMeta(sessionId, signal),
          fetchSessionSwarm(sessionId, signal).catch(() => null),
          pullTail(signal),
        ])
        if (active && !signal.aborted && sessionIdRef.current === sessionId) {
          setMeta(fresh)
          if (freshSwarm !== null) setSwarm(freshSwarm)
        }
      } catch {
      } finally {
        pending = false
      }
    }
    const timer = setInterval(() => { void poll() }, HISTORY_POLL_MS)
    return () => {
      active = false
      controller?.abort()
      clearInterval(timer)
    }
  }, [pullTail, sessionId])

  const landed = useMemo(
    () => buildTrajectorySnapshot(page.rows, { sessionId, systemContext, translate: t }),
    [page.rows, sessionId, systemContext],
  )
  const snapshot = landed
  const session: TrajectorySessionState = {
    openState,
    loadingOlder,
    hasMore: page.hasMore,
  }
  const directory = baseName(meta?.work_dir ?? null)
  const status = meta?.status ?? null
  const parent = meta?.parent_session_id ?? null

  return (
    <div className={css.page}>
      <header className={css.header}>
        <a className={css.back} href="#/" title={t('klaude.sessionPage.back')} aria-label={t('klaude.sessionPage.back')}>‹ {t('klaude.sessionPage.backShort')}</a>
        <h1 className={css.title}>{meta?.title ?? sessionId}</h1>
        {directory !== null && <span className={css.badge}>{directory}</span>}
        {meta?.model != null && meta.model !== '' && (
          <span className={css.meta}>{meta.model}</span>
        )}
        {status !== null && (
          <span className={css.state} data-state={status.category}>{statusLabel(status)}</span>
        )}
        {parent !== null && parent !== '' && (
          <a className={css.parent} href={`#/s/${parent}`}>↑ parent</a>
        )}
        <span className={css.spacer} />
        <span className={css.meta}>{page.rows.length} / {meta?.line_count ?? '?'} lines</span>
      </header>
      {failure !== null && <p className={css.failure}>{failure}</p>}
      <SearchBar
        sessionId={sessionId}
        query={searchQuery}
        firstLoadedLine={page.rows[0]?.line_index ?? null}
        hasMore={page.hasMore}
        onLoadUntilLine={loadUntilLine}
        t={t}
      />
      <SwarmPanel swarm={swarm} knownSessionIds={knownSessionIds} t={t} />
      <div className={css.body}>
        <TrajectoryView
          snapshot={snapshot}
          session={session}
          actualDuration={actualDuration}
          setActualDuration={setActualDuration}
          loadOlder={loadOlder}
          renderImages={renderImages}
          t={t}
          onSearchQueryChange={setSearchQuery}
          focusRecordLine={focusLine}
        />
      </div>
    </div>
  )
}
