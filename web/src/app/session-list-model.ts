import type { SessionListRow, SessionState, SessionStatus, SpawnedChild } from '../adapter/index.ts'
import { relativeTime } from '../ui-primitives/relative-time.ts'

export const SESSION_STATES: readonly SessionState[] = ['needs_you', 'working', 'idle']

export function rowState(row: SessionListRow): SessionState {
  return row.status.category
}

export function isWorkingState(state: SessionState): boolean {
  return state === 'working'
}

export function statusLabel(status: SessionStatus): string {
  return [
    status.category,
    ...(status.execution === 'none' ? [] : [status.execution]),
    ...new Set(status.attention.map(reason => reason.kind)),
  ].join(' · ')
}

export function workDirName(path: string | null | undefined): string | null {
  if (path === null || path === undefined || path === '') return null
  const parts = path.split('/').filter(part => part !== '')
  return parts[parts.length - 1] ?? path
}

export function rowTitle(row: SessionListRow): string {
  const title = row.title ?? row.name ?? ''
  return title.trim() === '' ? row.id.slice(0, 8) : title
}

function text(value: string | null | undefined): string | null {
  if (value === null || value === undefined) return null
  const trimmed = value.trim()
  return trimmed === '' ? null : trimmed
}

export function messagesCount(row: SessionListRow): number | null {
  const value = row.messages_count
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return null
  return Math.trunc(value)
}

export interface RowLabel {
  readonly badge: string | null
  readonly title: string
}

export function rowLabel(row: SessionListRow, spawn?: SpawnedChild | null): RowLabel {
  const agentType = text(spawn?.sub_agent_type) ?? text(row.agent_type)
  return {
    badge: text(row.parent_session_id) !== null && agentType !== 'main' ? agentType : null,
    title: text(spawn?.sub_agent_desc) ?? rowTitle(row),
  }
}

export function relativeUpdated(
  updatedAt: number | null | undefined,
  now: number,
): string {
  if (typeof updatedAt !== 'number' || !Number.isFinite(updatedAt)) return ''
  const bucket = relativeTime(updatedAt * 1000, now)
  switch (bucket.unit) {
    case 'now': return 'now'
    case 'minutes': return `${bucket.n}min`
    case 'hours': return `${bucket.n}h`
    case 'days': return `${bucket.n}d`
    case 'months': return `${bucket.n}mo`
    case 'years': return `${bucket.n}y`
  }
}

export function filterSessionRows(
  rows: readonly SessionListRow[],
  query: string,
): readonly SessionListRow[] {
  const terms = query.toLowerCase().split(/\s+/).filter(term => term !== '')
  if (terms.length === 0) return rows
  return rows.filter((row) => {
    const haystack = [
      row.title ?? '', row.name ?? '', row.work_dir ?? '', row.model ?? '', row.id,
      row.status.category, row.status.execution, ...row.status.attention.map(item => item.kind),
    ].join('\0').toLowerCase()
    return terms.every(term => haystack.includes(term))
  })
}

export interface SessionTreeNode {
  readonly row: SessionListRow
  readonly depth: number
  readonly children: readonly SessionTreeNode[]
  readonly orphanParent: string | null
  readonly descendants: number
}

function byUpdatedDesc(left: SessionListRow, right: SessionListRow): number {
  const delta = (right.updated_at ?? 0) - (left.updated_at ?? 0)
  return delta !== 0 ? delta : left.id.localeCompare(right.id)
}

export function buildSessionTree(
  rows: readonly SessionListRow[],
): readonly SessionTreeNode[] {
  const present = new Set(rows.map(row => row.id))
  const childrenOf = new Map<string, SessionListRow[]>()
  const roots: SessionListRow[] = []
  for (const row of rows) {
    const parent = row.parent_session_id ?? null
    if (parent !== null && parent !== row.id && present.has(parent)) {
      const bucket = childrenOf.get(parent)
      if (bucket === undefined) childrenOf.set(parent, [row])
      else bucket.push(row)
      continue
    }
    roots.push(row)
  }

  const visited = new Set<string>()
  const build = (row: SessionListRow, depth: number): SessionTreeNode => {
    visited.add(row.id)
    const parent = row.parent_session_id ?? null
    const kids = (childrenOf.get(row.id) ?? [])
      .filter(child => !visited.has(child.id))
      .sort(byUpdatedDesc)
      .map(child => build(child, depth + 1))
    return {
      row,
      depth,
      children: kids,
      orphanParent: depth === 0 && parent !== null && parent !== row.id ? parent : null,
      descendants: kids.reduce((total, kid) => total + 1 + kid.descendants, 0),
    }
  }
  const nodes = roots.sort(byUpdatedDesc).map(row => build(row, 0))
  const stranded = rows.filter(row => !visited.has(row.id)).sort(byUpdatedDesc)
  for (const row of stranded) {
    if (visited.has(row.id)) continue
    nodes.push(build(row, 0))
  }
  return stranded.length === 0
    ? nodes
    : nodes.sort((left, right) => byUpdatedDesc(left.row, right.row))
}

export function flattenSessionTree(
  nodes: readonly SessionTreeNode[],
  expanded: ReadonlySet<string>,
): readonly SessionTreeNode[] {
  const flat: SessionTreeNode[] = []
  const walk = (node: SessionTreeNode) => {
    flat.push(node)
    if (node.children.length === 0 || !expanded.has(node.row.id)) return
    for (const child of node.children) walk(child)
  }
  for (const node of nodes) walk(node)
  return flat
}
