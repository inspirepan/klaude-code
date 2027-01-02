import { readArray, readNumber, readRecord, readString } from './json.ts'
import type {
  SessionSwarm, SwarmBoardKind, SwarmBoardPost, SwarmMember, SwarmMemberState, SwarmWorkspaceMode,
} from './wire.ts'

export { formatSwarmToolCall } from '../trajectory/swarm-tool.ts'

export const EMPTY_SESSION_SWARM: SessionSwarm = {
  active: false,
  title: '',
  goal: '',
  monitor_interval_s: 0,
  members: [],
  posts: [],
}

export interface SwarmStateCounts {
  readonly working: number
  readonly waiting: number
  readonly stopped: number
  readonly killed: number
  readonly total: number
}

function memberState(value: unknown): SwarmMemberState {
  switch (readString(value)) {
    case 'working':
    case 'waiting':
    case 'stopped':
    case 'killed':
      return value as SwarmMemberState
    default:
      return 'stopped'
  }
}

function workspaceMode(value: unknown): SwarmWorkspaceMode {
  switch (readString(value)) {
    case 'inherit':
    case 'share':
    case 'branch':
      return value as SwarmWorkspaceMode
    default:
      return 'inherit'
  }
}

function boardKind(value: unknown): SwarmBoardKind {
  switch (readString(value)) {
    case 'brief':
    case 'post':
    case 'system':
    case 'monitor':
      return value as SwarmBoardKind
    default:
      return 'post'
  }
}

function decodeMember(raw: unknown): SwarmMember | null {
  const record = readRecord(raw)
  if (record === undefined) return null
  const name = readString(record.name) ?? ''
  if (name === '') return null
  return {
    name,
    session_id: readString(record.session_id) ?? '',
    owner: readString(record.owner) ?? '',
    model: readString(record.model) ?? '',
    workspace: workspaceMode(record.workspace),
    work_dir: readString(record.work_dir) ?? '',
    worktree_root: readString(record.worktree_root) ?? '',
    worktree_path: readString(record.worktree_path) ?? '',
    worktree_base: readString(record.worktree_base) ?? '',
    state: memberState(record.state),
    brief: readString(record.brief) ?? '',
    created_at: readString(record.created_at) ?? '',
    updated_at: readString(record.updated_at) ?? '',
  }
}

function decodePost(raw: unknown): SwarmBoardPost | null {
  const record = readRecord(raw)
  if (record === undefined) return null
  const id = readNumber(record.id)
  if (id === undefined || id < 0) return null
  const mentions = readArray(record.mentions)
    .flatMap(item => typeof item === 'string' && item !== '' ? [item] : [])
  return {
    id: Math.trunc(id),
    sender: readString(record.sender) ?? '',
    sender_session_id: readString(record.sender_session_id) ?? '',
    mentions,
    kind: boardKind(record.kind),
    body: readString(record.body) ?? '',
    created_at: readString(record.created_at) ?? '',
  }
}

export function decodeSessionSwarm(raw: unknown): SessionSwarm {
  const record = readRecord(raw)
  if (record === undefined) return EMPTY_SESSION_SWARM
  const members = readArray(record.members)
    .flatMap((item) => {
      const member = decodeMember(item)
      return member === null ? [] : [member]
    })
  const posts = readArray(record.posts)
    .flatMap((item) => {
      const post = decodePost(item)
      return post === null ? [] : [post]
    })
  const interval = readNumber(record.monitor_interval_s)
  return {
    active: record.active === true,
    title: readString(record.title) ?? '',
    goal: readString(record.goal) ?? '',
    monitor_interval_s: interval !== undefined && interval > 0 ? Math.trunc(interval) : 0,
    members,
    posts,
  }
}

export function hasSwarmData(swarm: SessionSwarm | null | undefined): boolean {
  if (swarm === null || swarm === undefined) return false
  return swarm.active || swarm.members.length > 0 || swarm.posts.length > 0
}

export function countSwarmStates(members: readonly SwarmMember[]): SwarmStateCounts {
  let working = 0
  let waiting = 0
  let stopped = 0
  let killed = 0
  for (const member of members) {
    switch (member.state) {
      case 'working': working += 1; break
      case 'waiting': waiting += 1; break
      case 'stopped': stopped += 1; break
      case 'killed': killed += 1; break
    }
  }
  return { working, waiting, stopped, killed, total: members.length }
}
