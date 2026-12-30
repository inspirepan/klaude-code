import type { HistoryRow, HistoryRowStatus, SessionStatus } from './wire.ts'

export function sessionStatus(fields: Partial<SessionStatus> = {}): SessionStatus {
  return {
    category: 'idle', execution: 'none', attention: [],
    control: { paused: false, reason: null },
    continuation: { automatic: false, triggers: [], blocked_by: [] },
    last_turn: null, owned: { active_agents: 0, active_shells: 0 },
    ...fields,
  }
}

export function row(
  lineIndex: number,
  type: string,
  data: Record<string, unknown>,
  status: HistoryRowStatus = 'active',
  droppedBy: number | null = null,
): HistoryRow {
  return { line_index: lineIndex, status, dropped_by: droppedBy, entry: { type, data } }
}

export function stamp(offsetMs: number): string {
  const base = new Date(2026, 7, 30, 9, 15, 0, 0).getTime()
  const date = new Date(base + offsetMs)
  const two = (value: number) => String(value).padStart(2, '0')
  const three = (value: number) => String(value).padStart(3, '0')
  return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}`
    + `T${two(date.getHours())}:${two(date.getMinutes())}:${two(date.getSeconds())}`
    + `.${three(date.getMilliseconds())}456`
}

export function stampMs(offsetMs: number): number {
  return new Date(2026, 7, 30, 9, 15, 0, 0).getTime() + offsetMs
}

export function usage(fields: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    input_tokens: 1000,
    cached_tokens: 0,
    cache_write_tokens: 0,
    reasoning_tokens: 0,
    output_tokens: 100,
    model_name: 'claude-fable-5',
    provider: 'anthropic',
    created_at: stamp(0),
    ...fields,
  }
}

export function numbered(
  base: HistoryRow,
  turnIndex: number,
  stepIndex: number | null = null,
  auto: boolean | null = null,
): HistoryRow {
  return { ...base, turn_index: turnIndex, step_index: stepIndex, auto }
}
