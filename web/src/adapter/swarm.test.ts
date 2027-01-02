import { describe, expect, it } from 'vitest'
import {
  EMPTY_SESSION_SWARM, buildTrajectorySnapshot, countSwarmStates, decodeSessionSwarm,
  formatSwarmToolCall, hasSwarmData,
} from './index.ts'
import { row, stamp, usage } from './fixtures.ts'
import { deriveTrajectoryLayout } from '../trajectory/layout.ts'
import { t } from '../locale.ts'

describe('decodeSessionSwarm', () => {
  it('returns empty defaults for null, primitives, and arrays', () => {
    expect(decodeSessionSwarm(null)).toEqual(EMPTY_SESSION_SWARM)
    expect(decodeSessionSwarm('invalid')).toEqual(EMPTY_SESSION_SWARM)
    expect(decodeSessionSwarm([])).toEqual(EMPTY_SESSION_SWARM)
  })

  it('normalizes valid swarm state, members, and board posts', () => {
    const swarm = decodeSessionSwarm({
      active: true,
      title: 'Swarm viewer',
      goal: 'Ship panel and API',
      monitor_interval_s: 45,
      members: [
        {
          name: 'worker-1',
          session_id: 'child-1',
          owner: 'coordinator',
          model: 'sonnet@anthropic',
          workspace: 'share',
          work_dir: '/repo',
          worktree_root: '/repo',
          worktree_path: '/repo/.wt/worker-1',
          worktree_base: 'deadbeef',
          state: 'working',
          brief: 'Implement backend',
          created_at: '2027-01-02T09:00:00Z',
          updated_at: '2027-01-02T09:05:00Z',
        },
        {
          name: 'worker-2',
          session_id: 'child-2',
          owner: 'worker-1',
          model: '',
          workspace: 'unknown-mode',
          state: 'mystery-state',
          brief: 'Verify UI',
        },
        { name: '' },
      ],
      posts: [
        {
          id: 1,
          sender: 'coordinator',
          sender_session_id: 'root',
          mentions: ['worker-1', 42, ''],
          kind: 'brief',
          body: '@worker-1 go',
          created_at: '2027-01-02T09:00:00Z',
        },
        {
          id: 2,
          sender: 'worker-1',
          mentions: ['coordinator'],
          kind: 'unexpected',
          body: '@coordinator done',
        },
        { id: -1, body: 'drop' },
      ],
    })

    expect(swarm.active).toBe(true)
    expect(swarm.title).toBe('Swarm viewer')
    expect(swarm.goal).toBe('Ship panel and API')
    expect(swarm.monitor_interval_s).toBe(45)
    expect(swarm.members).toHaveLength(2)
    expect(swarm.members[0]?.workspace).toBe('share')
    expect(swarm.members[0]?.state).toBe('working')
    expect(swarm.members[1]?.workspace).toBe('inherit')
    expect(swarm.members[1]?.state).toBe('stopped')
    expect(swarm.posts).toHaveLength(2)
    expect(swarm.posts[0]?.mentions).toEqual(['worker-1'])
    expect(swarm.posts[0]?.kind).toBe('brief')
    expect(swarm.posts[1]?.kind).toBe('post')
  })
})

describe('hasSwarmData and countSwarmStates', () => {
  it('detects when any swarm data is present', () => {
    expect(hasSwarmData(null)).toBe(false)
    expect(hasSwarmData(EMPTY_SESSION_SWARM)).toBe(false)
    expect(hasSwarmData({ ...EMPTY_SESSION_SWARM, active: true })).toBe(true)
    expect(hasSwarmData({
      ...EMPTY_SESSION_SWARM,
      members: [decodeSessionSwarm({ members: [{ name: 'w1', state: 'waiting' }] }).members[0]!],
    })).toBe(true)
    expect(hasSwarmData({
      ...EMPTY_SESSION_SWARM,
      posts: [decodeSessionSwarm({ posts: [{ id: 1, sender: 'c', body: 'hi' }] }).posts[0]!],
    })).toBe(true)
  })

  it('counts all four member states accurately', () => {
    const swarm = decodeSessionSwarm({
      members: [
        { name: 'a', state: 'working' },
        { name: 'b', state: 'working' },
        { name: 'c', state: 'waiting' },
        { name: 'd', state: 'stopped' },
        { name: 'e', state: 'killed' },
      ],
    })
    expect(countSwarmStates(swarm.members)).toEqual({
      working: 2,
      waiting: 1,
      stopped: 1,
      killed: 1,
      total: 5,
    })
  })
})

describe('formatSwarmToolCall', () => {
  it('formats each Swarm action concisely', () => {
    expect(formatSwarmToolCall(JSON.stringify({
      action: 'add',
      name: 'web-viewer',
      model: 'sonnet@anthropic',
      workspace: 'share',
      brief: 'Build the web UI\nand tests',
    }))).toBe('add web-viewer (sonnet@anthropic, share) — Build the web UI and tests')

    expect(formatSwarmToolCall(JSON.stringify({
      action: 'add',
      name: 'reviewer',
      n: 3,
      fork: 'coordinator',
    }))).toBe('add reviewer ×3 (fork:coordinator)')

    expect(formatSwarmToolCall(JSON.stringify({
      action: 'add',
      name: 'worker',
      tasks: ['a', 'b'],
    }))).toBe('add worker ×2')

    expect(formatSwarmToolCall(JSON.stringify({
      action: 'post',
      body: '@worker-1 please check the failing test',
    }))).toBe('post — @worker-1 please check the failing test')

    expect(formatSwarmToolCall(JSON.stringify({
      action: 'board',
      after: 5,
      limit: 20,
    }))).toBe('board after #5 limit 20')

    expect(formatSwarmToolCall(JSON.stringify({ action: 'status' }))).toBe('status')
    expect(formatSwarmToolCall(JSON.stringify({ action: 'models', all: true }))).toBe('models (all)')
    expect(formatSwarmToolCall(JSON.stringify({ action: 'models' }))).toBe('models')
    expect(formatSwarmToolCall(JSON.stringify({
      action: 'model',
      name: 'worker-1',
      model: 'opus@anthropic',
    }))).toBe('model worker-1 → opus@anthropic')
    expect(formatSwarmToolCall(JSON.stringify({
      action: 'model',
      model: 'sonnet',
    }))).toBe('model self → sonnet')
    expect(formatSwarmToolCall(JSON.stringify({ action: 'kill', name: 'worker-1' }))).toBe('kill worker-1')
    expect(formatSwarmToolCall(JSON.stringify({
      action: 'title',
      title: 'Swarm rollout',
      goal: 'Ship v1',
    }))).toBe('title "Swarm rollout" — Ship v1')
    expect(formatSwarmToolCall(JSON.stringify({ action: 'monitor', interval_s: 120 }))).toBe('monitor 120s')
    expect(formatSwarmToolCall(JSON.stringify({ action: 'monitor', interval_s: 0 }))).toBe('monitor off')
    expect(formatSwarmToolCall('{not-json')).toBeNull()
    expect(formatSwarmToolCall('{}')).toBeNull()
  })

  it('formats Swarm tool calls in trajectory layout while keeping raw inputDetail', () => {
    const rawArgs = JSON.stringify({
      action: 'add',
      name: 'worker_1',
      model: 'sonnet@anthropic',
      workspace: 'share',
      brief: 'Implement endpoint',
    })
    const snapshot = buildTrajectorySnapshot([
      row(0, 'UserMessage', {
        created_at: stamp(0),
        parts: [{ type: 'text', text: '/swarm build it' }],
      }),
      row(1, 'AssistantMessage', {
        created_at: stamp(1_000),
        parts: [
          { type: 'tool_call', call_id: 'call_swarm', tool_name: 'Swarm', arguments_json: rawArgs },
          { type: 'tool_call', call_id: 'call_bad', tool_name: 'Swarm', arguments_json: '{bad' },
        ],
        usage: usage({ created_at: stamp(500) }),
        stop_reason: 'tool_use',
      }),
    ], { sessionId: 'sess1' })
    const turns = deriveTrajectoryLayout({
      nodes: snapshot.eventNodes,
      eventLocations: snapshot.eventLocations,
      partial: null,
      runningCalls: [],
      requests: snapshot.requests,
    }, t)
    const tools = turns.flatMap(turn => turn.groups.flatMap(group =>
      group.cells.filter(cell => cell.kind === 'tool')))
    expect(tools[0]?.text).toBe('Swarm · add worker_1 (sonnet@anthropic, share) — Implement endpoint')
    expect(tools[0]?.previewMarkdown).toBeUndefined()
    expect(tools[0]?.inputDetail).toBe(rawArgs)
    expect(tools[1]?.text).toBe('Swarm')
    expect(tools[1]?.previewMarkdown).toBe('{bad')
  })
})
