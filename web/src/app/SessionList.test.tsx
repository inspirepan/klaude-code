import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { SessionList, resetSessionListCache } from './SessionList.tsx'
import { sessionStatus } from '../adapter/fixtures.ts'

const PARENT = 'parent01abcdef'
const CHILD = 'child001abcdef'
const T0 = 1_800_000_000

const SESSIONS = [
  {
    id: PARENT,
    title: 'fix the loader',
    agent_type: 'main',
    work_dir: '/w/klaude-code',
    model: 'opus',
    state: 'idle',
    status: sessionStatus(),
    updated_at: T0,
    messages_count: 198,
  },
  {
    id: CHILD,
    parent_session_id: PARENT,
    agent_type: 'code-reviewer',
    spawn_kind: 'subagent',
    state: 'idle',
    status: sessionStatus(),
    updated_at: T0 - 10,
    messages_count: 12,
  },
]

const CHILDREN = [
  {
    session_id: CHILD,
    sub_agent_type: 'code-reviewer',
    sub_agent_desc: 'review the loader change',
    model: 'sonnet',
    created_at: '2026-08-30T10:00:00',
    line_index: 3,
  },
]

let host: HTMLDivElement
let root: Root
let fetchMock: ReturnType<typeof vi.fn>
let childrenAnswer: () => Promise<Response>
let sessions: typeof SESSIONS

function answer(payload: unknown): Response {
  return { ok: true, status: 200, statusText: 'OK', json: () => Promise.resolve(payload) } as Response
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  resetSessionListCache()
  vi.useFakeTimers()
  sessions = SESSIONS
  childrenAnswer = () => Promise.resolve(answer({ session_id: PARENT, children: CHILDREN }))
  fetchMock = vi.fn((input: unknown) => {
    const url = String(input)
    if (url.startsWith('/api/web/sessions?')) return Promise.resolve(answer({ sessions: [...sessions] }))
    if (url.endsWith('/children')) return childrenAnswer()
    return Promise.reject(new Error(`unexpected request: ${url}`))
  })
  vi.stubGlobal('fetch', fetchMock)
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => { root.unmount() })
  host.remove()
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

async function mount(): Promise<void> {
  act(() => { root.render(<SessionList />) })
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
}

function rows(): HTMLLIElement[] {
  return [...host.querySelectorAll('li')]
}

async function expandParent(): Promise<void> {
  const toggle = host.querySelector<HTMLButtonElement>('button[aria-label="Expand sub-agent sessions"]')
  expect(toggle).not.toBeNull()
  act(() => { toggle?.click() })
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
}

function childrenCalls(): string[] {
  return fetchMock.mock.calls.map(call => String(call[0])).filter(url => url.endsWith('/children'))
}

async function poll(): Promise<void> {
  await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
}

function addChild(): void {
  const second = { ...CHILDREN[0], session_id: 'other-child', sub_agent_desc: 'check the schema' }
  sessions = [...SESSIONS, { ...SESSIONS[1]!, id: second.session_id }]
  childrenAnswer = async () => answer({ session_id: PARENT, children: [...CHILDREN, second] })
}

it.each([true, false])('refreshes changed child IDs once, collapsed=%s', async (collapse) => {
  await mount()
  await expandParent()
  if (collapse) act(() => { host.querySelector<HTMLButtonElement>('button[aria-expanded=true]')?.click() })
  addChild()
  await poll()
  if (collapse) {
    expect(childrenCalls()).toHaveLength(1)
    await expandParent()
  }
  expect(childrenCalls()).toHaveLength(2)
  expect(host.textContent).toContain('check the schema')
  sessions = [...sessions].reverse()
  await poll()
  expect(childrenCalls()).toHaveLength(2)
})

it('retries failed lookups on the next list update', async () => {
  await mount()
  childrenAnswer = async () => { throw new Error('offline') }
  await expandParent()
  childrenAnswer = async () => answer({ session_id: PARENT, children: CHILDREN })
  await poll()
  expect(host.textContent).toContain('review the loader change')
  expect(childrenCalls()).toHaveLength(2)
})

it('aborts an unfinished lookup on collapse and can load the same set on re-open', async () => {
  await mount()
  const pending = Promise.withResolvers<Response>()
  childrenAnswer = () => pending.promise
  await expandParent()
  const request = fetchMock.mock.calls.find(call => String(call[0]).endsWith('/children'))
  const init = request?.[1] as RequestInit
  expect(init.signal?.aborted).toBe(false)
  act(() => { host.querySelector<HTMLButtonElement>('button[aria-expanded=true]')?.click() })
  expect(init.signal?.aborted).toBe(true)
  childrenAnswer = async () => answer({ session_id: PARENT, children: CHILDREN })
  await expandParent()
  await act(async () => { pending.resolve(answer({ session_id: PARENT, children: [] })) })
  expect(host.textContent).toContain('review the loader change')
  expect(childrenCalls()).toHaveLength(2)
})

it('ignores late responses for superseded sibling sets', async () => {
  await mount()
  const deferred = Promise.withResolvers<Response>()
  childrenAnswer = () => deferred.promise
  await expandParent()
  await poll()
  expect(childrenCalls()).toHaveLength(1)
  addChild()
  await poll()
  await act(async () => { deferred.resolve(answer({ session_id: PARENT, children: CHILDREN })) })
  expect(host.textContent).toContain('check the schema')
  expect(childrenCalls()).toHaveLength(2)
})

it('shows every row its message count, and nothing for an unknown one', async () => {
  await mount()

  expect(rows()).toHaveLength(1)
  expect(rows()[0]?.textContent).toContain('198 条')

  await expandParent()
  expect(rows()[1]?.textContent).toContain('12 条')
})

it('asks for the children only once the parent is open', async () => {
  await mount()
  expect(childrenCalls()).toEqual([])

  await expandParent()
  expect(childrenCalls()).toEqual([`/api/web/sessions/${PARENT}/children`])

  await act(async () => { await vi.advanceTimersByTimeAsync(11_000) })
  expect(childrenCalls()).toHaveLength(1)
})

it('labels a child row with its type and the description the parent gave', async () => {
  await mount()
  await expandParent()

  const child = rows()[1]
  expect(child?.textContent).toContain('code-reviewer')
  expect(child?.textContent).toContain('review the loader change')
  expect(child?.querySelector('a')?.getAttribute('href')).toBe(`#/s/${CHILD}`)
  expect(rows()[0]?.textContent).not.toContain('main')
})

it('falls back to the short id when the children request fails', async () => {
  childrenAnswer = () => Promise.reject(new Error('Failed to fetch'))
  await mount()
  await expandParent()

  const child = rows()[1]
  expect(child?.textContent).toContain(CHILD.slice(0, 8))
  expect(child?.textContent).not.toContain('review the loader change')
  expect(child?.textContent).toContain('code-reviewer')
})
