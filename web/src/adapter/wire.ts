export type HistoryRowStatus =
  | 'active'
  | 'retracted'
  | 'compacted'
  | 'rewound'
  | 'unknown'
  | 'sidecar'

export interface RawEntry {
  readonly type: string
  readonly data: Record<string, unknown>
}

export interface HistoryRow {
  readonly line_index: number
  readonly status: HistoryRowStatus
  readonly dropped_by: number | null
  readonly turn_index?: number | null
  readonly step_index?: number | null
  readonly auto?: boolean | null
  readonly entry: RawEntry | null
}

export interface HistoryPage {
  readonly session_id: string
  readonly line_count: number
  readonly turn_count?: number
  readonly rows: readonly HistoryRow[]
  readonly has_more: boolean
  readonly next_before_line: number | null
}

export interface SessionMeta {
  readonly session_id: string
  readonly title: string | null
  readonly work_dir: string | null
  readonly model: string | null
  readonly parent_session_id: string | null
  readonly created_at: number | null
  readonly updated_at: number | null
  readonly state: SessionState
  readonly status: SessionStatus
  readonly line_count: number
}

export type SessionState = 'needs_you' | 'working' | 'idle'

export interface SessionStatus {
  readonly category: SessionState
  readonly execution: 'none' | 'queued' | 'running' | 'waiting_agents'
  readonly attention: readonly {
    readonly kind: 'needs_input' | 'error' | 'paused'
    readonly code: string
    readonly source_session_id: string
    readonly request_id?: string | null
    readonly message?: string | null
  }[]
  readonly control: { readonly paused: boolean; readonly reason: string | null }
  readonly continuation: {
    readonly automatic: boolean
    readonly triggers: readonly ('queue' | 'agent_result')[]
    readonly blocked_by: readonly string[]
  }
  readonly last_turn: {
    readonly id: string
    readonly result: 'succeeded' | 'failed' | 'interrupted'
    readonly reason?: string | null
  } | null
  readonly owned: { readonly active_agents: number; readonly active_shells: number }
}

export interface SessionListRow {
  readonly id: string
  readonly name?: string | null
  readonly group?: string | null
  readonly agent_type?: string | null
  readonly spawn_kind?: string | null
  readonly parent_session_id?: string | null
  readonly state: SessionState
  readonly status: SessionStatus
  readonly model?: string | null
  readonly work_dir?: string | null
  readonly title?: string | null
  readonly created_at?: number | null
  readonly updated_at?: number | null
  readonly archived?: boolean
  readonly messages_count?: number | null
  readonly activity?: string | null
}

export interface SpawnedChild {
  readonly session_id: string
  readonly sub_agent_type: string
  readonly sub_agent_desc: string
  readonly model: string | null
  readonly created_at: string
  readonly line_index: number
}

export interface SessionChildren {
  readonly session_id: string
  readonly children: readonly SpawnedChild[]
}

export interface SystemContextTool {
  readonly name: string
  readonly description: string
  readonly parameters: Record<string, unknown>
}

export interface SystemContextModel {
  readonly provider?: string | null
  readonly protocol?: string | null
  readonly model?: string | null
  readonly model_config_name?: string | null
  readonly effort?: string | null
  readonly max_tokens?: number | null
  readonly context_limit?: number | null
  readonly temperature?: number | null
  readonly verbosity?: string | null
  readonly thinking?: Record<string, unknown> | null
  readonly fast_mode?: boolean | null
  readonly cache_retention?: string | null
  readonly supports_vision?: boolean | null
}

export interface SystemContext {
  readonly available: boolean
  readonly source?: 'rebuilt' | null
  readonly system_prompt?: string | null
  readonly tools?: readonly SystemContextTool[] | null
  readonly model?: SystemContextModel | null
  readonly reason?: string | null
}

export interface SessionSearchMatch {
  readonly line_index: number
  readonly turn_index: number
  readonly kind: string
  readonly status: HistoryRowStatus
  readonly snippet: string
}

export interface SessionSearchResult {
  readonly session_id: string
  readonly query: string
  readonly terms: readonly string[]
  readonly matches: readonly SessionSearchMatch[]
  readonly total: number
  readonly truncated: boolean
}

export type SwarmMemberState = 'working' | 'waiting' | 'stopped' | 'killed'

export type SwarmWorkspaceMode = 'inherit' | 'share' | 'branch'

export type SwarmBoardKind = 'brief' | 'post' | 'system' | 'monitor'

export interface SwarmMember {
  readonly name: string
  readonly session_id: string
  readonly owner: string
  readonly model: string
  readonly workspace: SwarmWorkspaceMode
  readonly work_dir: string
  readonly worktree_root: string
  readonly worktree_path: string
  readonly worktree_base: string
  readonly state: SwarmMemberState
  readonly brief: string
  readonly created_at: string
  readonly updated_at: string
}

export interface SwarmBoardPost {
  readonly id: number
  readonly sender: string
  readonly sender_session_id: string
  readonly mentions: readonly string[]
  readonly kind: SwarmBoardKind
  readonly body: string
  readonly created_at: string
}

export interface SessionSwarm {
  readonly active: boolean
  readonly title: string
  readonly goal: string
  readonly monitor_interval_s: number
  readonly members: readonly SwarmMember[]
  readonly posts: readonly SwarmBoardPost[]
}
