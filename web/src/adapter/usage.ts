import { readNumber, readRecord, readTime } from './json.ts'

export interface UsageLike {
  readonly inputTokens?: number
  readonly cacheReadTokens?: number
  readonly cacheWriteTokens?: number
  readonly outputTokens?: number
  readonly reasoningTokens?: number
}

export interface KlaudeUsage {
  readonly inputTokens: number
  readonly cachedTokens: number
  readonly cacheWriteTokens: number
  readonly reasoningTokens: number
  readonly outputTokens: number
  readonly modelName: string | undefined
  readonly provider: string | undefined
  readonly maxTokens: number | undefined
  readonly responseId: string | undefined
  readonly firstTokenLatencyMs: number | undefined
  readonly taskDurationSeconds: number | undefined
  readonly throughputTps: number | undefined
  readonly createdAt: number | null
}

export function decodeUsage(value: unknown): KlaudeUsage | undefined {
  const usage = readRecord(value)
  if (usage === undefined) return undefined
  return {
    inputTokens: readNumber(usage.input_tokens) ?? 0,
    cachedTokens: readNumber(usage.cached_tokens) ?? 0,
    cacheWriteTokens: readNumber(usage.cache_write_tokens) ?? 0,
    reasoningTokens: readNumber(usage.reasoning_tokens) ?? 0,
    outputTokens: readNumber(usage.output_tokens) ?? 0,
    modelName: emptyToUndefined(usage.model_name),
    provider: emptyToUndefined(usage.provider),
    maxTokens: readNumber(usage.max_tokens),
    responseId: emptyToUndefined(usage.response_id),
    firstTokenLatencyMs: readNumber(usage.first_token_latency_ms),
    taskDurationSeconds: readNumber(usage.task_duration_s),
    throughputTps: readNumber(usage.throughput_tps),
    createdAt: readTime(usage.created_at),
  }
}

function emptyToUndefined(value: unknown): string | undefined {
  return typeof value === 'string' && value !== '' ? value : undefined
}

export function toUsageLike(
  usage: KlaudeUsage,
  cachedFallback?: number,
): UsageLike {
  const cacheRead = usage.cachedTokens > 0
    ? usage.cachedTokens
    : Math.max(0, cachedFallback ?? 0)
  const cacheWrite = Math.max(0, usage.cacheWriteTokens)
  const input = Math.max(0, usage.inputTokens)
  const reported = Math.max(0, usage.cachedTokens) + cacheWrite
  const uncached = input < reported ? input : Math.max(0, input - cacheRead - cacheWrite)
  return {
    inputTokens: uncached,
    ...(cacheRead > 0 ? { cacheReadTokens: cacheRead } : {}),
    ...(cacheWrite > 0 ? { cacheWriteTokens: cacheWrite } : {}),
    outputTokens: usage.outputTokens,
    ...(usage.reasoningTokens > 0 ? { reasoningTokens: usage.reasoningTokens } : {}),
  }
}

export function toAssistantTiming(
  usage: KlaudeUsage | undefined,
  completedTime: number,
): { stepStartTime: number | null; firstTokenTime: number | null; completedTime: number } | undefined {
  if (usage === undefined) return undefined
  const stepStartTime = usage.createdAt
  const firstTokenTime = stepStartTime !== null && usage.firstTokenLatencyMs !== undefined
    ? stepStartTime + usage.firstTokenLatencyMs
    : null
  if (stepStartTime === null && firstTokenTime === null) return undefined
  return { stepStartTime, firstTokenTime, completedTime }
}
