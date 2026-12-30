import type { ContentBlock, ImageAttachmentRef, MessageId } from './types.ts'
import type { ContextProvenanceView, KnownContextForm } from './context-provenance.ts'

export interface AssistantRequestConfig {
  provider: string
  model: string
  purpose?: string
  thinking?: string
  reasoningEffort?: string
  temperature?: number
  maxTokens?: number
  stop?: readonly string[]
}

export interface AssistantProvenanceView {
  provider: string
  model: string
}

export type AssistantBlock =
  | { kind: 'text'; text: string }
  | { kind: 'reasoning'; text: string }
  | { kind: 'image'; attachment: ImageAttachmentRef }
  | { kind: 'tool-call'; callId: string; name: string; argsRaw: string }
  | { kind: 'other'; block: unknown }

export interface UserMessageNode {
  kind: 'user'
  seq: number
  time: number
  content: readonly ContentBlock[]
  source: unknown
}

export interface AssistantTiming {
  stepStartTime: number | null
  firstTokenTime: number | null
  completedTime: number
}

export interface AssistantMessageNode {
  kind: 'assistant'
  seq: number
  messageId?: MessageId
  time: number
  turn: number
  step: number
  blocks: readonly AssistantBlock[]
  usage?: unknown
  provenance?: AssistantProvenanceView
  requestConfig?: AssistantRequestConfig
  timing?: AssistantTiming
  interrupted?: true
}

export interface SteeringMessageNode {
  kind: 'steering'
  messageId: MessageId
  seq: number
  time: number
  content: readonly ContentBlock[]
  source: unknown
}

export interface ContextMessageNode {
  kind: 'context'
  seq: number
  time: number
  content: readonly ContentBlock[]
  source: unknown
  provenance: ContextProvenanceView
  form: KnownContextForm | null
}

export interface ToolResultNode {
  kind: 'tool-result'
  seq: number
  time: number
  callId: string
  parentCallId?: string
  call: { name: string; argsRaw: string } | null
  callTime: number | null
  content: readonly ContentBlock[]
  isError: boolean
  error?: { name: string; code: string }
  meta?: unknown
  subCalls: readonly ToolCallBlock[]
}

export interface CompactionSummaryNode {
  kind: 'compaction'
  seq: number
  time: number
  summary: string | null
  summaryEventSeq: number | null
  shadowedItemCount: number | null
  shadowedTokenCount: number | null
}

export type ConversationNode =
  | UserMessageNode
  | AssistantMessageNode
  | SteeringMessageNode
  | ContextMessageNode
  | ToolResultNode
  | CompactionSummaryNode

export interface RunningToolCall {
  callId: string
  parentCallId?: string
  name: string
  argsRaw: string
  turn: number
  step: number
  time: number
  subCalls: readonly ToolCallBlock[]
}

export type ToolCallBlock = RunningToolCall | ToolResultNode

export interface PartialAssistant {
  turn: number
  step: number
  blocks: readonly AssistantBlock[]
}
