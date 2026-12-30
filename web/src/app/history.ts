import type { HistoryPage, HistoryRow } from '../adapter/index.ts'

export interface HistoryPageQuery {
  readonly beforeLine?: number
  readonly afterLine?: number
  readonly limit?: number
}

export type HistoryPageFetcher = (query: HistoryPageQuery) => Promise<HistoryPage>

export interface LoadedWindow {
  readonly rows: readonly HistoryRow[]
  readonly hasMore: boolean
  readonly nextBeforeLine: number | null
}

export interface HistoryMergeResult {
  readonly window: LoadedWindow
  readonly landed: readonly HistoryRow[]
  readonly refreshed: boolean
}

const MARKER_TYPES = new Set(['CompactionEntry', 'RetractEntry', 'RewindEntry'])

const MAX_LIMIT = 2000

const MAX_TAIL_PAGES = 8

function lastLine(rows: readonly HistoryRow[]): number | null {
  const last = rows[rows.length - 1]
  return last === undefined ? null : last.line_index
}

export function hasStatusMarker(rows: readonly HistoryRow[]): boolean {
  return rows.some(row => row.entry !== null && MARKER_TYPES.has(row.entry.type))
}

export async function refreshRowStatuses(
  rows: readonly HistoryRow[],
  fetchPage: HistoryPageFetcher,
): Promise<readonly HistoryRow[]> {
  const earliest = rows[0]?.line_index
  if (earliest === undefined) return rows
  const fresh = rows.slice()
  let remaining = rows.length
  while (remaining > 0) {
    const beforeLine = rows[remaining - 1]!.line_index + 1
    const page = await fetchPage({ beforeLine, limit: Math.min(beforeLine - earliest, MAX_LIMIT) })
    const previous = remaining
    for (let i = page.rows.length - 1; i >= 0 && remaining > 0; i--) {
      const update = page.rows[i]!
      const original = rows[remaining - 1]!
      if (update.line_index !== original.line_index) continue
      remaining--
      const { status, dropped_by } = update
      if (status !== original.status || dropped_by !== original.dropped_by) {
        fresh[remaining] = { ...original, status, dropped_by }
      }
    }
    if (remaining === previous || (remaining > 0 && !page.has_more)) {
      throw new Error(`Incomplete history refresh before line ${beforeLine}`)
    }
  }
  return fresh
}

export async function mergeHistoryTail(
  window: LoadedWindow,
  fetchPage: HistoryPageFetcher,
  limit = 500,
): Promise<HistoryMergeResult> {
  const anchorLine = lastLine(window.rows)
  if (anchorLine === null) {
    const page = await fetchPage({ limit })
    return {
      window: { rows: page.rows, hasMore: page.has_more, nextBeforeLine: page.next_before_line },
      landed: page.rows,
      refreshed: false,
    }
  }

  const landed: HistoryRow[] = []
  let anchor = anchorLine
  for (let page = 0; page < MAX_TAIL_PAGES; page += 1) {
    const result = await fetchPage({ afterLine: anchor, limit })
    const last = result.rows[result.rows.length - 1]
    if (last === undefined) break
    landed.push(...result.rows)
    anchor = last.line_index
    if (!result.has_more) break
  }
  if (landed.length === 0) return { window, landed, refreshed: false }

  let rows: readonly HistoryRow[] = [...window.rows, ...landed]
  const refreshed = hasStatusMarker(landed)
  if (refreshed) rows = await refreshRowStatuses(rows, fetchPage)
  return {
    window: { rows, hasMore: window.hasMore, nextBeforeLine: window.nextBeforeLine },
    landed,
    refreshed,
  }
}
