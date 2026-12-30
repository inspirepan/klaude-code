import type { AssistantRequestConfig } from '../contract/index.ts'
import { readNumber, readRecord, readString, readTime } from './json.ts'
import { decodeUsage, type KlaudeUsage } from './usage.ts'

export type LLMRequestStatus = 'completed' | 'error' | 'interrupted'

export interface LLMRequestRecord {
  readonly requestId: string
  readonly kind: string | undefined
  readonly label: string | undefined
  readonly provider: string | undefined
  readonly model: string | undefined
  readonly options: Record<string, unknown> | undefined
  readonly status: LLMRequestStatus
  readonly error: string | undefined
  readonly usage: KlaudeUsage | undefined
  readonly startedAt: number | null
  readonly firstTokenAt: number | null
  readonly completedAt: number | null
  readonly toolCallCount: number
}

function status(value: unknown): LLMRequestStatus {
  const text = readString(value)
  return text === 'error' || text === 'interrupted' ? text : 'completed'
}

export function decodeLLMRequest(
  data: Record<string, unknown>,
): LLMRequestRecord | undefined {
  const requestId = readString(data.request_id)
  if (requestId === undefined || requestId === '') return undefined
  return {
    requestId,
    kind: readString(data.kind),
    label: readString(data.label),
    provider: readString(data.provider),
    model: readString(data.model),
    options: readRecord(data.options),
    status: status(data.status),
    error: readString(data.error),
    usage: decodeUsage(data.usage),
    startedAt: readTime(data.started_at),
    firstTokenAt: readTime(data.first_token_at),
    completedAt: readTime(data.completed_at),
    toolCallCount: readNumber(data.tool_call_count) ?? 0,
  }
}

export function requestOptions(
  record: LLMRequestRecord,
): AssistantRequestConfig | undefined {
  const options = record.options
  if (options === undefined) return undefined
  const thinking = readRecord(options.thinking)
  const effort = readString(thinking?.reasoning_effort) ?? readString(options.effort)
  const temperature = readNumber(options.temperature)
  const maxTokens = readNumber(options.max_tokens)
  const purpose = record.label === undefined
    ? record.kind
    : record.kind === undefined ? record.label : `${record.kind} · ${record.label}`
  return {
    provider: record.provider ?? '',
    model: record.model ?? readString(options.model_id) ?? '',
    ...(purpose === undefined ? {} : { purpose }),
    ...(effort === undefined ? {} : { reasoningEffort: effort }),
    ...(temperature === undefined ? {} : { temperature }),
    ...(maxTokens === undefined ? {} : { maxTokens }),
    ...(thinking === undefined ? {} : { thinking: JSON.stringify(thinking) }),
  }
}
