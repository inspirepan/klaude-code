import type { HTMLAttributes } from 'react'
import type {
  ConversationPromptSnapshot, ImageAttachmentRef, SubAgentLink, TrajectoryDiscarded,
} from '../contract/index.ts'
import type { TrajectoryTranslate } from './locales.ts'

export type TrajectoryCellKind =
  | 'system'
  | 'user'
  | 'context'
  | 'compacted'
  | 'message'
  | 'tool'
  | 'rewind'
  | 'btw'

export interface AssistantMetricDetail {
  timingRecorded: boolean
  stepStartTime: number | null
  firstTokenTime: number | null
  completedTime: number | null
  usageProvided: boolean
  outputTokens: number | null
}

export interface TrajectorySourceBlock {
  type: string
  content: string
  attachment?: ImageAttachmentRef
  callId?: string
  toolName?: string
}

export interface TrajectoryCellProps extends HTMLAttributes<HTMLDivElement> {
  index: number
  recordId?: string
  kind: TrajectoryCellKind
  text: string
  previewMarkdown?: string
  opensTurn?: boolean
  sourceSeq?: number
  messageSource?: unknown
  requestOnly?: boolean
  inputDetail?: string
  promptDetail?: ConversationPromptSnapshot
  previousPromptDetail?: ConversationPromptSnapshot
  outputDetail?: string
  thinkingDetail?: string
  sourceBlocks?: readonly TrajectorySourceBlock[]
  outputBlocks?: readonly TrajectorySourceBlock[]
  schemaDetail?: string
  assistantMetrics?: AssistantMetricDetail
  result?: string
  resultPreviewMarkdown?: string
  callId?: string
  isError?: boolean
  isRunning?: boolean
  timeSeconds: number | null
  startedAt?: number | null
  input?: number
  cacheRead?: number
  cacheWrite?: number
  output?: number
  think?: number
  selected?: boolean
  lineIndex?: number
  discarded?: TrajectoryDiscarded
  auto?: true
  subAgent?: SubAgentLink
}

export function trajectoryRecordId(cell: TrajectoryCellProps): string {
  if (cell.recordId !== undefined) return cell.recordId
  if (cell.callId !== undefined) return `${cell.kind}\u0000call\u0000${cell.callId}`
  if (cell.sourceSeq !== undefined) return `${cell.kind}\u0000seq\u0000${cell.sourceSeq}`
  return `${cell.kind}\u0000index\u0000${cell.index}`
}

export function formatDurationMillis(
  milliseconds: number | null,
  t: TrajectoryTranslate,
): string {
  if (milliseconds === null || !Number.isFinite(milliseconds)) return '—'
  const integer = String(Math.round(milliseconds))
  return t('unit.milliseconds', {
    value: integer.replace(/\B(?=(\d{3})+(?!\d))/g, ','),
  })
}

export function formatElapsedSeconds(
  seconds: number | null,
  t: TrajectoryTranslate,
): string {
  return formatDurationMillis(seconds === null ? null : seconds * 1000, t)
}
