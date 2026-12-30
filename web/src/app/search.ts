import type { SessionSearchMatch } from '../adapter/index.ts'

export const SEARCH_DEBOUNCE_MS = 300

export const MAX_JUMP_PAGES = 20

export interface SearchRunner {
  request: (query: string) => void
  dispose: () => void
}

export interface SearchRunnerOptions<T> {
  readonly delayMs?: number
  readonly run: (query: string, signal: AbortSignal) => Promise<T>
  readonly onResult: (query: string, result: T | null) => void
}

export function createSearchRunner<T>(options: SearchRunnerOptions<T>): SearchRunner {
  const delay = options.delayMs ?? SEARCH_DEBOUNCE_MS
  let current: string | null = null
  let timer: ReturnType<typeof setTimeout> | null = null
  let inFlight: AbortController | null = null
  let disposed = false

  const cancel = (): void => {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
    if (inFlight !== null) {
      inFlight.abort()
      inFlight = null
    }
  }

  return {
    request(query: string): void {
      if (disposed || query === current) return
      current = query
      cancel()
      if (query === '') {
        options.onResult(query, null)
        return
      }
      timer = setTimeout(() => {
        timer = null
        const controller = new AbortController()
        inFlight = controller
        void options.run(query, controller.signal).then(
          (result) => {
            if (disposed || current !== query) return
            inFlight = null
            options.onResult(query, result)
          },
          () => {
            if (disposed || current !== query) return
            inFlight = null
            options.onResult(query, null)
          },
        )
      }, delay)
    },
    dispose(): void {
      disposed = true
      cancel()
    },
  }
}

export interface SearchJumpOutcome {
  readonly reached: boolean
  readonly pages: number
}

export interface JumpWindow {
  readonly rows: readonly { readonly line_index: number }[]
  readonly hasMore: boolean
}

export interface JumpWalk {
  readonly targetLine: number
  readonly window: () => JumpWindow
  readonly loadOlder: () => Promise<unknown>
  readonly maxPages?: number
}

export async function walkToLine(walk: JumpWalk): Promise<SearchJumpOutcome> {
  const cap = walk.maxPages ?? MAX_JUMP_PAGES
  const firstLine = (): number | undefined => walk.window().rows[0]?.line_index
  let pages = 0
  while (pages < cap) {
    const first = firstLine()
    if (first !== undefined && first <= walk.targetLine) break
    if (!walk.window().hasMore) break
    await walk.loadOlder()
    pages += 1
    if (firstLine() === first) break
  }
  const reached = (firstLine() ?? Number.POSITIVE_INFINITY) <= walk.targetLine
  return { reached, pages }
}

export interface SearchPartition {
  readonly unloaded: readonly SessionSearchMatch[]
  readonly loaded: readonly SessionSearchMatch[]
  readonly earliestUnloadedLine: number | null
}

export function partitionSearchMatches(
  matches: readonly SessionSearchMatch[],
  firstLoadedLine: number | null,
): SearchPartition {
  const unloaded = firstLoadedLine === null
    ? matches
    : matches.filter(match => match.line_index < firstLoadedLine)
  const loaded = firstLoadedLine === null
    ? []
    : matches.filter(match => match.line_index >= firstLoadedLine)
  return {
    unloaded,
    loaded,
    earliestUnloadedLine: unloaded[0]?.line_index ?? null,
  }
}

export function pagesToReachLine(
  firstLoadedLine: number | null,
  targetLine: number,
  pageLimit: number,
): number {
  if (firstLoadedLine === null || pageLimit <= 0) return 0
  const missing = firstLoadedLine - targetLine
  if (missing <= 0) return 0
  return Math.ceil(missing / pageLimit)
}
