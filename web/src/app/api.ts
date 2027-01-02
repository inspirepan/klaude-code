import type {
  HistoryPage, SessionChildren, SessionListRow, SessionMeta, SessionSearchResult,
  SessionSwarm, SpawnedChild, SystemContext,
} from '../adapter/index.ts'
import { decodeSessionSwarm } from '../adapter/index.ts'

export const HISTORY_PAGE_LIMIT = 500

async function getJson<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, {
    headers: { accept: 'application/json' },
    ...(signal === undefined ? {} : { signal }),
  })
  if (!response.ok) {
    throw new Error(`${response.status} ${response.statusText}: ${path}`)
  }
  return await response.json() as T
}

export function fetchSessionMeta(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionMeta> {
  return getJson<SessionMeta>(
    `/api/web/sessions/${encodeURIComponent(sessionId)}/meta`,
    signal,
  )
}

export interface HistoryQuery {
  readonly beforeLine?: number
  readonly afterLine?: number
  readonly limit?: number
}

export function fetchHistoryPage(
  sessionId: string,
  query: HistoryQuery = {},
  signal?: AbortSignal,
): Promise<HistoryPage> {
  const params = new URLSearchParams()
  if (query.beforeLine !== undefined) params.set('before_line', String(query.beforeLine))
  if (query.afterLine !== undefined) params.set('after_line', String(query.afterLine))
  params.set('limit', String(query.limit ?? HISTORY_PAGE_LIMIT))
  return getJson<HistoryPage>(
    `/api/web/sessions/${encodeURIComponent(sessionId)}/history?${params.toString()}`,
    signal,
  )
}

export const SEARCH_LIMIT = 500

export function searchSession(
  sessionId: string,
  query: string,
  options: { readonly limit?: number, readonly signal?: AbortSignal } = {},
): Promise<SessionSearchResult> {
  const params = new URLSearchParams({
    q: query,
    limit: String(options.limit ?? SEARCH_LIMIT),
  })
  return getJson<SessionSearchResult>(
    `/api/web/sessions/${encodeURIComponent(sessionId)}/search?${params.toString()}`,
    options.signal,
  )
}

export const SESSION_LIST_LIMIT = 500

export async function fetchSessions(
  limit = SESSION_LIST_LIMIT,
  signal?: AbortSignal,
): Promise<readonly SessionListRow[]> {
  const page = await getJson<{ sessions?: readonly SessionListRow[] }>(
    `/api/web/sessions?include_children=1&include_archived=1&limit=${limit}`,
    signal,
  )
  return page.sessions ?? []
}

export async function fetchSessionChildren(
  sessionId: string,
  signal?: AbortSignal,
): Promise<readonly SpawnedChild[]> {
  const payload = await getJson<SessionChildren>(
    `/api/web/sessions/${encodeURIComponent(sessionId)}/children`,
    signal,
  )
  return payload.children ?? []
}

export async function fetchSessionSwarm(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionSwarm> {
  const payload = await getJson<unknown>(
    `/api/web/sessions/${encodeURIComponent(sessionId)}/swarm`,
    signal,
  )
  return decodeSessionSwarm(payload)
}

const systemContextCache = new Map<string, Promise<SystemContext>>()

export function fetchSystemContext(sessionId: string): Promise<SystemContext> {
  const cached = systemContextCache.get(sessionId)
  if (cached !== undefined) return cached
  const pending = getJson<SystemContext>(
    `/api/web/sessions/${encodeURIComponent(sessionId)}/system-context`,
  ).catch((error: unknown): SystemContext => ({
    available: false,
    reason: error instanceof Error ? error.message : String(error),
  }))
  systemContextCache.set(sessionId, pending)
  return pending
}
