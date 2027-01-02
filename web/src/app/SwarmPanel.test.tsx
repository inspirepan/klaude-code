import { afterEach, beforeAll, beforeEach, expect, it } from 'vitest'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { EMPTY_SESSION_SWARM, decodeSessionSwarm } from '../adapter/index.ts'
import type { SessionSwarm } from '../adapter/index.ts'
import { t } from '../locale.ts'
import { SwarmPanel } from './SwarmPanel.tsx'

let host: HTMLDivElement
let root: Root

beforeAll(() => {
  ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
})

beforeEach(() => {
  host = document.createElement('div')
  document.body.append(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => { root.unmount() })
  host.remove()
})

function renderPanel(swarm: SessionSwarm | null, knownSessionIds?: ReadonlySet<string>): void {
  act(() => {
    root.render(
      <SwarmPanel
        swarm={swarm}
        {...(knownSessionIds === undefined ? {} : { knownSessionIds })}
        t={t}
      />,
    )
  })
}

const POPULATED_SWARM = decodeSessionSwarm({
  active: true,
  title: 'Swarm feature rollout',
  goal: 'Deliver backend, TUI, and web viewer',
  monitor_interval_s: 90,
  members: [
    {
      name: 'core-runtime',
      session_id: 'sess-core',
      owner: 'coordinator',
      model: 'opus@anthropic',
      workspace: 'share',
      state: 'working',
      brief: 'Implement runtime orchestration',
      created_at: '2027-01-02T09:00:00Z',
      updated_at: '2027-01-02T09:02:00Z',
    },
    {
      name: 'web-viewer',
      session_id: 'sess-web-missing',
      owner: 'coordinator',
      model: 'sonnet@anthropic',
      workspace: 'branch',
      state: 'waiting',
      brief: 'Build SwarmPanel UI',
    },
    {
      name: 'verifier',
      session_id: '',
      owner: 'core-runtime',
      model: 'haiku@anthropic',
      workspace: 'inherit',
      state: 'stopped',
      brief: 'Check tests',
    },
    {
      name: 'old-helper',
      session_id: 'sess-old',
      owner: 'core-runtime',
      model: 'sonnet@anthropic',
      workspace: 'share',
      state: 'killed',
      brief: 'Completed helper',
    },
  ],
  posts: [
    {
      id: 1,
      sender: 'coordinator',
      sender_session_id: 'sess-root',
      mentions: ['core-runtime', 'web-viewer'],
      kind: 'brief',
      body: '@core-runtime @web-viewer start phase 1',
      created_at: '2027-01-02T09:00:00Z',
    },
    {
      id: 2,
      sender: 'core-runtime',
      sender_session_id: 'sess-core',
      mentions: ['coordinator'],
      kind: 'post',
      body: '@coordinator [done] runtime tests pass',
      created_at: '2027-01-02T09:05:00Z',
    },
  ],
})

it('renders nothing when swarm is null or empty', () => {
  renderPanel(null)
  expect(host.innerHTML).toBe('')
  renderPanel(EMPTY_SESSION_SWARM)
  expect(host.innerHTML).toBe('')
})

it('renders swarm title, goal, status counts, members, links, and board posts', () => {
  renderPanel(POPULATED_SWARM, new Set(['sess-core']))

  const panel = host.querySelector('section[aria-label="Swarm 面板"]')
  expect(panel).not.toBeNull()
  expect(panel?.textContent).toContain('Swarm feature rollout')
  expect(panel?.textContent).toContain('Deliver backend, TUI, and web viewer')
  expect(panel?.textContent).toContain('working 1')
  expect(panel?.textContent).toContain('waiting 1')
  expect(panel?.textContent).toContain('stopped 1')
  expect(panel?.textContent).toContain('killed 1')
  expect(panel?.textContent).toContain('监控 90s')

  const links = [...host.querySelectorAll<HTMLAnchorElement>('a')]
  expect(links.some(link => link.getAttribute('href') === '#/s/sess-core' && link.textContent === 'core-runtime')).toBe(true)
  expect(links.some(link => link.getAttribute('href')?.includes('sess-web-missing') === true)).toBe(false)

  expect(panel?.textContent).toContain('opus@anthropic')
  expect(panel?.textContent).toContain('share')
  expect(panel?.textContent).toContain('branch')
  expect(panel?.textContent).toContain('inherit')
  expect(panel?.textContent).toContain('Implement runtime orchestration')
  expect(panel?.textContent).toContain('由 core-runtime 创建')

  expect(panel?.textContent).toContain('#1')
  expect(panel?.textContent).toContain('#2')
  expect(panel?.textContent).toContain('@core-runtime')
  expect(panel?.textContent).toContain('@web-viewer')
  expect(panel?.textContent).toContain('brief')
  expect(panel?.textContent).toContain('@coordinator [done] runtime tests pass')
})

it('collapses and re-expands when clicking the summary bar', () => {
  renderPanel(POPULATED_SWARM, new Set(['sess-core']))
  const toggle = host.querySelector<HTMLButtonElement>('button[aria-expanded]')
  expect(toggle?.getAttribute('aria-expanded')).toBe('true')
  expect(host.textContent).toContain('Deliver backend, TUI, and web viewer')

  act(() => { toggle?.click() })
  expect(toggle?.getAttribute('aria-expanded')).toBe('false')
  expect(host.textContent).not.toContain('Deliver backend, TUI, and web viewer')

  act(() => { toggle?.click() })
  expect(toggle?.getAttribute('aria-expanded')).toBe('true')
  expect(host.textContent).toContain('Deliver backend, TUI, and web viewer')
})

it('still renders historical inactive swarms that have members or posts', () => {
  renderPanel({ ...POPULATED_SWARM, active: false, members: [] })
  expect(host.textContent).toContain('已结束')
  expect(host.textContent).toContain('暂无成员')
  expect(host.textContent).toContain('#1')
})
