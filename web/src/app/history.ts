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

const MAX_REFRESH_PAGES = 4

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
  const end = lastLine(rows)
  if (end === null) return rows
  const fresh = new Map<number, HistoryRow>()
  let before = end + 1
  let remaining = rows.length
  for (let page = 0; page < MAX_REFRESH_PAGES && remaining > 0 && before > 0; page += 1) {
    const result = await fetchPage({ beforeLine: before, limit: Math.min(remaining, MAX_LIMIT) })
    const first = result.rows[0]
    if (first === undefined) break
    for (const row of result.rows) fresh.set(row.line_index, row)
    remaining -= result.rows.length
    before = first.line_index
    if (!result.has_more) break
  }
  if (fresh.size === 0) return rows
  return rows.map((row) => {
    const updated = fresh.get(row.line_index)
    if (updated === undefined) return row
    if (updated.status === row.status && updated.dropped_by === row.dropped_by) return row
    return { ...row, status: updated.status, dropped_by: updated.dropped_by }
  })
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
