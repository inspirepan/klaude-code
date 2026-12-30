import type { AssistantBlock, ContentBlock } from '../contract/index.ts'
import { imageAttachment } from './images.ts'
import { readRecord, readString } from './json.ts'

export interface ToolCallPart {
  readonly callId: string
  readonly name: string
  readonly argsRaw: string
}

export function contentBlocks(
  parts: readonly unknown[],
  sessionId: string,
): ContentBlock[] {
  const blocks: ContentBlock[] = []
  for (const raw of parts) {
    const part = readRecord(raw)
    if (part === undefined) continue
    const type = readString(part.type)
    if (type === 'text') {
      blocks.push({ type: 'text', text: readString(part.text) ?? '' })
      continue
    }
    if (type === 'thinking_text') {
      blocks.push({ type: 'reasoning', text: readString(part.text) ?? '' })
      continue
    }
    if (type === 'image_file' || type === 'image_url') {
      const attachment = imageAttachment(part, sessionId)
      if (attachment !== undefined) blocks.push({ type: 'image', attachment })
    }
  }
  return blocks
}

export function assistantBlocks(
  parts: readonly unknown[],
  sessionId: string,
): AssistantBlock[] {
  const blocks: AssistantBlock[] = []
  for (const raw of parts) {
    const part = readRecord(raw)
    if (part === undefined) continue
    const type = readString(part.type)
    if (type === 'text') {
      blocks.push({ kind: 'text', text: readString(part.text) ?? '' })
      continue
    }
    if (type === 'thinking_text') {
      blocks.push({ kind: 'reasoning', text: readString(part.text) ?? '' })
      continue
    }
    if (type === 'tool_call') {
      const call = toolCallPart(part)
      if (call !== undefined) {
        blocks.push({ kind: 'tool-call', callId: call.callId, name: call.name, argsRaw: call.argsRaw })
      }
      continue
    }
    if (type === 'image_file' || type === 'image_url') {
      const attachment = imageAttachment(part, sessionId)
      if (attachment !== undefined) blocks.push({ kind: 'image', attachment })
    }
  }
  return blocks
}

export function toolCallPart(part: Record<string, unknown>): ToolCallPart | undefined {
  const callId = readString(part.call_id)
  if (callId === undefined || callId === '') return undefined
  return {
    callId,
    name: readString(part.tool_name) ?? '',
    argsRaw: readString(part.arguments_json) ?? '',
  }
}

export function joinTextParts(parts: readonly unknown[]): string {
  let text = ''
  for (const raw of parts) {
    const part = readRecord(raw)
    if (part === undefined) continue
    if (readString(part.type) === 'text') text += readString(part.text) ?? ''
  }
  return text
}
