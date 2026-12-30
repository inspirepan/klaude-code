import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { SessionListRow, SpawnedChild } from '../adapter/index.ts'
import { t } from '../locale.ts'
import { SESSION_LIST_LIMIT, fetchSessionChildren, fetchSessions } from './api.ts'
import type { SessionTreeNode } from './session-list-model.ts'
import {
  buildSessionTree, filterSessionRows, flattenSessionTree, isWorkingState, messagesCount,
  relativeUpdated, rowLabel, rowState, statusLabel, workDirName,
} from './session-list-model.ts'
import css from './SessionList.module.css'

const POLL_MS = 5000

type SpawnIndex = ReadonlyMap<string, { ids: ReadonlySet<string>; children: ReadonlyMap<string, SpawnedChild> }>

function sameChildren(previous: ReadonlySet<string> | undefined, current: ReadonlySet<string>): boolean {
  if (previous?.size !== current.size) return false
  for (const id of current) if (!previous.has(id)) return false
  return true
}

function collectParentIds(nodes: readonly SessionTreeNode[], into: Set<string>): Set<string> {
  for (const node of nodes) {
    if (node.children.length === 0) continue
    into.add(node.row.id)
    collectParentIds(node.children, into)
  }
  return into
}

function spawnFor(index: SpawnIndex, row: SessionListRow): SpawnedChild | null {
  const parent = row.parent_session_id
  if (parent === null || parent === undefined || parent === '') return null
  return index.get(parent)?.children.get(row.id) ?? null
}

function SessionRow({
  node, spawn, expanded, onToggle, now,
}: {
  readonly node: SessionTreeNode
  readonly spawn: SpawnedChild | null
  readonly expanded: boolean
  readonly onToggle: (id: string) => void
  readonly now: number
}) {
  const { row } = node
  const state = rowState(row)
  const directory = workDirName(row.work_dir)
  const hasChildren = node.children.length > 0
  const label = rowLabel(row, spawn)
  const messages = messagesCount(row)
  return (
    <li
      className={css.row}
      data-archived={row.archived === true ? 'true' : undefined}
      data-working={isWorkingState(state) ? 'true' : undefined}
      style={{ paddingLeft: `${8 + node.depth * 18}px` }}
    >
      {hasChildren
        ? (
          <button
            type="button"
            className={css.toggle}
            aria-expanded={expanded}
            aria-label={expanded ? 'Collapse sub-agent sessions' : 'Expand sub-agent sessions'}
            onClick={() => { onToggle(row.id) }}
          >
            <span className={css.chevron} data-open={expanded ? 'true' : undefined}>›</span>
          </button>
        )
        : <span className={css.toggleSpacer} />}
      <a className={css.link} href={`#/s/${row.id}`}>
        {label.badge !== null && <span className={css.agent}>{label.badge}</span>}
        <span className={css.title}>{label.title}</span>
        {directory !== null && <span className={css.dir}>{directory}</span>}
        <span className={css.state} data-state={state}>
          {isWorkingState(state) && <span className={css.dot} />}
          {statusLabel(row.status)}
        </span>
        {hasChildren && !expanded && (
          <span className={css.count}>+{node.descendants}</span>
        )}
        {node.orphanParent !== null && (
          <span className={css.orphan}>child of {node.orphanParent.slice(0, 8)}</span>
        )}
        <span className={css.spacer} />
        {row.model != null && row.model !== '' && <span className={css.model}>{row.model}</span>}
        <span
          className={css.messages}
          title={messages !== null ? t('klaude.sessionList.messagesTitle', { count: messages }) : undefined}
        >
          {messages !== null ? t('klaude.sessionList.messages', { count: messages }) : ''}
        </span>
        <span className={css.time}>{relativeUpdated(row.updated_at, now)}</span>
      </a>
      {node.orphanParent !== null && (
        <a className={css.parentLink} href={`#/s/${node.orphanParent}`} title="Open the parent session">↑</a>
      )}
    </li>
  )
}

const LIST_STORAGE_KEY = 'klaude.sessionList.rows.v2'
interface ListCache {
  rows: readonly SessionListRow[] | null
  opened: ReadonlySet<string>
  spawns: SpawnIndex
}
const listCache: ListCache = { rows: null, opened: new Set(), spawns: new Map() }

function readStoredRows(): readonly SessionListRow[] | null {
  try {
    const raw = window.sessionStorage.getItem(LIST_STORAGE_KEY)
    if (raw === null) return null
    const parsed: unknown = JSON.parse(raw)
    return Array.isArray(parsed) ? (parsed as SessionListRow[]) : null
  } catch {
    return null
  }
}

function storeRows(rows: readonly SessionListRow[]): void {
  try {
    window.sessionStorage.setItem(LIST_STORAGE_KEY, JSON.stringify(rows))
  } catch {
  }
}

export function resetSessionListCache(): void {
  listCache.rows = null
  listCache.opened = new Set()
  listCache.spawns = new Map()
  try {
    window.sessionStorage.removeItem(LIST_STORAGE_KEY)
  } catch {
  }
}

export function SessionList() {
  const initialRows = listCache.rows ?? readStoredRows()
  const [rows, setRows] = useState<readonly SessionListRow[]>(initialRows ?? [])
  const [loaded, setLoaded] = useState(initialRows !== null)
  const [stale, setStale] = useState(false)
  const [now, setNow] = useState(() => Date.now())
  const [query, setQuery] = useState('')
  const [opened, setOpened] = useState<ReadonlySet<string>>(() => listCache.opened)
  const [spawns, setSpawns] = useState<SpawnIndex>(() => listCache.spawns)
  const pending = useRef(new Map<string, { ids: ReadonlySet<string>; controller: AbortController }>())
  useEffect(() => { listCache.opened = opened }, [opened])
  useEffect(() => { listCache.spawns = spawns }, [spawns])

  useEffect(() => {
    let disposed = false
    let controller: AbortController | null = null
    let timer: ReturnType<typeof setInterval> | null = null

    const poll = () => {
      controller?.abort()
      const current = new AbortController()
      controller = current
      setNow(Date.now())
      void (async () => {
        try {
          const list = await fetchSessions(SESSION_LIST_LIMIT, current.signal)
          if (disposed || current.signal.aborted) return
          listCache.rows = list
          storeRows(list)
          setRows(list)
          setStale(false)
          setLoaded(true)
        } catch {
          if (disposed || current.signal.aborted) return
          setStale(true)
          setLoaded(true)
        }
      })()
    }
    const start = () => { if (timer === null) timer = setInterval(poll, POLL_MS) }
    const stop = () => {
      if (timer === null) return
      clearInterval(timer)
      timer = null
    }
    const onVisibility = () => {
      if (document.hidden) stop()
      else {
        poll()
        start()
      }
    }

    poll()
    if (!document.hidden) start()
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      disposed = true
      stop()
      controller?.abort()
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [])

  const filtered = useMemo(() => filterSessionRows(rows, query), [rows, query])
  const tree = useMemo(() => buildSessionTree(filtered), [filtered])
  const expanded = useMemo(
    () => (query.trim() === '' ? opened : collectParentIds(tree, new Set<string>())),
    [opened, query, tree],
  )
  const visible = useMemo(() => flattenSessionTree(tree, expanded), [tree, expanded])

  useEffect(() => {
    const siblings = new Map<string, Set<string>>()
    for (const row of rows) {
      const parent = row.parent_session_id
      if (!parent || !expanded.has(parent)) continue
      const ids = siblings.get(parent)
      if (ids) ids.add(row.id)
      else siblings.set(parent, new Set([row.id]))
    }
    for (const [parent, request] of pending.current) {
      if (sameChildren(siblings.get(parent), request.ids)) continue
      request.controller.abort()
      pending.current.delete(parent)
    }
    for (const [parent, ids] of siblings) {
      if (pending.current.has(parent) || sameChildren(spawns.get(parent)?.ids, ids)) continue
      const controller = new AbortController()
      pending.current.set(parent, { ids, controller })
      void fetchSessionChildren(parent, controller.signal).then((details) => {
        if (controller.signal.aborted) return
        const children = new Map(details.map(child => [child.session_id, child]))
        setSpawns(current => new Map(current).set(parent, { ids, children }))
      }).catch(() => undefined).finally(() => {
        if (pending.current.get(parent)?.controller === controller) pending.current.delete(parent)
      })
    }
  }, [expanded, rows, spawns])

  useEffect(() => () => {
    for (const request of pending.current.values()) request.controller.abort()
    pending.current.clear()
  }, [])

  const onToggle = useCallback((id: string) => {
    setOpened((current) => {
      const next = new Set(current)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }, [])

  return (
    <div className={css.page}>
      <header className={css.header}>
        <span className={css.brand}>klaude</span>
        <span className={css.headerCount}>
          {visible.length === filtered.length
            ? `${filtered.length} sessions`
            : `${filtered.length} sessions · ${visible.length} shown`}
        </span>
        {stale && <span className={css.stale} title="The last poll failed; showing the previous snapshot">stale</span>}
        <span className={css.spacer} />
        <input
          className={css.filter}
          type="search"
          value={query}
          spellCheck={false}
          placeholder="filter title / dir / model"
          aria-label="Filter sessions"
          onChange={(event) => { setQuery(event.target.value) }}
        />
      </header>
      <ul className={css.list}>
        {visible.map(node => (
          <SessionRow
            key={node.row.id}
            node={node}
            spawn={spawnFor(spawns, node.row)}
            expanded={expanded.has(node.row.id)}
            onToggle={onToggle}
            now={now}
          />
        ))}
      </ul>
      {loaded && visible.length === 0 && (
        <p className={css.empty}>
          {rows.length === 0 ? 'No sessions on this server.' : 'No session matches the filter.'}
        </p>
      )}
      {!loaded && <p className={css.empty}>Loading sessions…</p>}
      <footer className={css.footer}>
        <a className={css.footerLink} href="#/fixture">offline fixture trajectory</a>
      </footer>
    </div>
  )
}
