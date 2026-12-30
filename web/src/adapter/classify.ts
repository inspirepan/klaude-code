export const EMPTY_RESPONSE_CONTINUATION_PROMPT =
  'The previous model response was empty, likely due to a transient network or provider issue. '
  + 'Continue the task from the current conversation state. Do not treat this reminder as a reason to stop; '
  + 'only provide a final response if the task is genuinely complete.'

export const STREAM_ERROR_CONTINUATION_FRAGMENT =
  'Your previous response was interrupted due to a transient error'

export const FORK_CONTEXT_ROLE_FRAGMENT =
  'You are no longer the main coding agent.'

export const FORK_CONTEXT_GENERAL_FRAGMENT =
  'You are a newly spawned agent with the full conversation context'

const CHECKPOINT_REMINDER = /<system-reminder>\s*Checkpoint \d+\s*<\/system-reminder>/

export type AutoUserReason =
  | 'bash_mode'
  | 'empty_response_retry'
  | 'stream_error_retry'
  | 'fork_context'

export function autoUserReason(
  source: string | undefined,
  text: string,
): AutoUserReason | null {
  if (source === 'bash_mode') return 'bash_mode'
  const trimmed = text.trim()
  if (trimmed === EMPTY_RESPONSE_CONTINUATION_PROMPT) return 'empty_response_retry'
  if (trimmed.startsWith('<assistant>') && trimmed.includes(STREAM_ERROR_CONTINUATION_FRAGMENT)) {
    return 'stream_error_retry'
  }
  if (
    trimmed.startsWith('<system-reminder>')
    && (trimmed.includes(FORK_CONTEXT_ROLE_FRAGMENT)
      || trimmed.includes(FORK_CONTEXT_GENERAL_FRAGMENT))
  ) return 'fork_context'
  return null
}

export function isCheckpointReminder(text: string): boolean {
  return CHECKPOINT_REMINDER.test(text)
}
