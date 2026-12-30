import type { ContentBlock, ToolSchema } from './types.ts'
import type {
  AssistantProvenanceView, AssistantRequestConfig, AssistantTiming,
} from './records.ts'

export type {
  AssistantProvenanceView, AssistantRequestConfig,
} from './records.ts'

export interface ConversationPromptSnapshot {
  config: AssistantRequestConfig
  system: string
  tools: readonly ToolSchema[]
  caveat?: string
}

export interface RequestPromptChange {
  seq: number
  time: number
  kind: 'initial' | 'system' | 'tools' | 'system-and-tools'
  previous?: ConversationPromptSnapshot
}

export interface RequestPromptInspection {
  prompt: ConversationPromptSnapshot
  change?: RequestPromptChange
}

interface RequestViewBase {
  startSeq: number
  startedAt: number
  completedAt: number | null
  status: 'running' | 'complete' | 'error'
  error?: string
  errorCode?: string
  provenance?: AssistantProvenanceView
  requestConfig?: AssistantRequestConfig
  usage?: unknown
  timing?: AssistantTiming
  resultSeq?: number
}

interface AssistantRequestView extends RequestViewBase {
  purpose: 'assistant'
  turn: number
  step: number
  prompt?: ConversationPromptSnapshot
  promptChange?: RequestPromptChange
  retry?: number
  maxRetries?: number
  retryDelayMs?: number
}

interface CompactionRequestView extends RequestViewBase {
  purpose: 'compaction'
  turn: number | null
  step: 0
  replacementSeq?: number
  summary?: readonly ContentBlock[]
  rawOutput?: readonly ContentBlock[]
}

export type RequestView = AssistantRequestView | CompactionRequestView

export interface RequestInspectionSnapshot {
  requests: readonly RequestView[]
  callSchemas: ReadonlyMap<string, ToolSchema>
}
