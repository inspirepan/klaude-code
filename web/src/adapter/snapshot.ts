import type {
  AssistantMessageNode,
  AssistantProvenanceView,
  AssistantRequestConfig,
  AssistantTiming,
  ContentBlock,
  ContextMessageNode,
  ConversationLocation,
  ConversationNode,
  RequestView,
  ToolResultNode,
  ToolSchema,
  TrajectoryAnnotations,
  TrajectoryDiscarded,
  TrajectoryRecordAnnotation,
} from '../contract/index.ts'
import type { TrajectorySnapshot } from '../trajectory/trajectory-contract.ts'
import { autoUserReason, isCheckpointReminder } from './classify.ts'
import { readArray, readNumber, readRecord, readString, readTime } from './json.ts'
import { decodeLLMRequest, requestOptions, type LLMRequestRecord } from './llm-request.ts'
import { assistantBlocks, contentBlocks, joinTextParts, toolCallPart } from './parts.ts'
import { nodeSeq, requestSeq } from './seq.ts'
import { promptSnapshot, toolSchemasByName } from './system-context.ts'
import { decodeUsage, toAssistantTiming, toUsageLike } from './usage.ts'
import type { HistoryRow, SystemContext } from './wire.ts'

type AssistantRequestView = Extract<RequestView, { purpose: 'assistant' }>
type CompactionRequestView = Extract<RequestView, { purpose: 'compaction' }>

export interface BuildSnapshotOptions {
  readonly sessionId: string
  readonly systemContext?: SystemContext | undefined
  readonly translate?: ((key: string) => string) | undefined
}

const PROMPT_SEQ = 0

const SIDECAR_STEP_BASE = 1_000_000

const ERROR_CODE_MAX_LENGTH = 140

const AGENT_TOOL_NAME = 'Agent'

interface RowOrdinals {
  readonly turn?: number
  readonly step?: number
  readonly auto?: boolean
}

function rowOrdinals(row: HistoryRow): RowOrdinals {
  return {
    ...(typeof row.turn_index === 'number' ? { turn: row.turn_index } : {}),
    ...(typeof row.step_index === 'number' ? { step: row.step_index } : {}),
    ...(typeof row.auto === 'boolean' ? { auto: row.auto } : {}),
  }
}

export function buildTrajectorySnapshot(
  rows: readonly HistoryRow[],
  options: BuildSnapshotOptions,
): TrajectorySnapshot {
  const { sessionId } = options
  const nodes: ConversationNode[] = []
  const requests: RequestView[] = []
  const eventLocations = new Map<number, ConversationLocation>()
  const bySeq = new Map<number, TrajectoryRecordAnnotation>()
  const byCallId = new Map<string, TrajectoryRecordAnnotation>()
  const callsById = new Map<string, { time: number; name: string; argsRaw: string }>()
  const unlinkedAgentCalls: string[] = []
  const toolNameByCall = new Map<string, string>()
  const sidecarById = new Map<string, { request: AssistantRequestView; record: LLMRequestRecord }>()
  const absorbed = new Set<RequestView>()

  let turn = 0
  let step = 0
  let firstTime: number | null = null
  let lastAssistantRequest: AssistantRequestView | null = null
  let pendingCachedTokens: number | undefined

  for (const row of rows) {
    const entry = row.entry
    if (entry === null) continue
    const line = row.line_index
    const seq = nodeSeq(line)
    const data = entry.data
    const discarded = discardedOf(row)
    const time = readTime(data.created_at) ?? 0
    if (firstTime === null && time !== 0) firstTime = time
    const ordinals = rowOrdinals(row)
    const numbered = ordinals.turn !== undefined
    if (ordinals.turn !== undefined) turn = ordinals.turn

    switch (entry.type) {
      case 'UserMessage': {
        pendingCachedTokens = undefined
        const parts = readArray(data.parts)
        const auto = ordinals.auto
          ?? (autoUserReason(readString(data.source), joinTextParts(parts)) !== null)
        if (numbered) {
          if (!auto) step = 0
        } else if (!auto) {
          turn += 1
          step = 0
        } else if (turn === 0) turn = 1
        nodes.push({
          kind: 'user',
          seq,
          time,
          content: contentBlocks(parts, sessionId),
          source: entry,
        })
        eventLocations.set(seq, { kind: 'turn', turn: { turn } })
        annotate(bySeq, seq, {
          lineIndex: line,
          ...(discarded === undefined ? {} : { discarded }),
          ...(auto ? { auto: true as const } : {}),
        })
        lastAssistantRequest = null
        break
      }

      case 'AssistantMessage': {
        if (!numbered && turn === 0) turn = 1
        if (ordinals.step !== undefined) step = ordinals.step
        else step += 1
        const parts = readArray(data.parts)
        const usage = decodeUsage(data.usage)
        const usageLike = usage === undefined
          ? undefined
          : toUsageLike(usage, pendingCachedTokens)
        pendingCachedTokens = undefined
        const provenance = provenanceOf(usage?.provider, usage?.modelName)
        const requestConfig = requestConfigOf(usage?.provider, usage?.modelName, usage?.maxTokens)
        const timing = toAssistantTiming(usage, time)
        const messageId = readString(data.response_id) ?? readString(data.id)
        const node: AssistantMessageNode = {
          kind: 'assistant',
          seq,
          time,
          turn,
          step,
          blocks: assistantBlocks(parts, sessionId),
          ...(messageId === undefined ? {} : { messageId }),
          ...(usageLike === undefined ? {} : { usage: usageLike }),
          ...(provenance === undefined ? {} : { provenance }),
          ...(requestConfig === undefined ? {} : { requestConfig }),
          ...(timing === undefined ? {} : { timing }),
        }
        nodes.push(node)
        eventLocations.set(seq, { kind: 'step', turn: { turn }, step: { step } })
        annotate(bySeq, seq, {
          lineIndex: line,
          ...(discarded === undefined ? {} : { discarded }),
        })
        const stopReason = readString(data.stop_reason)
        const request: AssistantRequestView = {
          purpose: 'assistant',
          turn,
          step,
          startSeq: requestSeq(line),
          startedAt: usage?.createdAt ?? time,
          completedAt: time,
          status: stopReason === 'error' ? 'error' : 'complete',
          ...(provenance === undefined ? {} : { provenance }),
          ...(requestConfig === undefined ? {} : { requestConfig }),
          ...(usageLike === undefined ? {} : { usage: usageLike }),
          resultSeq: seq,
        }
        requests.push(request)
        lastAssistantRequest = request
        for (const part of parts) {
          const record = readRecord(part)
          if (record === undefined || readString(record.type) !== 'tool_call') continue
          const call = toolCallPart(record)
          if (call === undefined) continue
          callsById.set(call.callId, { time, name: call.name, argsRaw: call.argsRaw })
          toolNameByCall.set(call.callId, call.name)
          if (call.name === AGENT_TOOL_NAME) unlinkedAgentCalls.push(call.callId)
          annotate(byCallId, call.callId, {
            lineIndex: line,
            ...(discarded === undefined ? {} : { discarded }),
          })
        }
        break
      }

      case 'ToolResultMessage': {
        const callId = readString(data.call_id) ?? ''
        if (callId === '') break
        const toolName = readString(data.tool_name) ?? ''
        if (toolName !== '' && !toolNameByCall.has(callId)) toolNameByCall.set(callId, toolName)
        const call = callsById.get(callId)
        const status = readString(data.status)
        const isError = status === 'error' || status === 'aborted'
        const outputText = readString(data.output_text) ?? ''
        const content: ContentBlock[] = [
          ...(outputText === '' ? [] : [{ type: 'text' as const, text: outputText }]),
          ...contentBlocks(readArray(data.parts), sessionId),
        ]
        const node: ToolResultNode = {
          kind: 'tool-result',
          seq,
          time,
          callId,
          call: call === undefined
            ? (toolName === '' ? null : { name: toolName, argsRaw: '' })
            : { name: call.name, argsRaw: call.argsRaw },
          callTime: call?.time ?? null,
          content,
          isError,
          ...(isError
            ? { error: { name: toolName === '' ? 'tool' : toolName, code: errorCode(outputText, status) } }
            : {}),
          subCalls: [],
        }
        nodes.push(node)
        eventLocations.set(seq, { kind: 'step', turn: { turn }, step: { step } })
        const annotation: TrajectoryRecordAnnotation = {
          lineIndex: line,
          ...(discarded === undefined ? {} : { discarded }),
        }
        annotate(bySeq, seq, annotation)
        annotate(byCallId, callId, annotation)
        break
      }

      case 'DeveloperMessage': {
        const parts = readArray(data.parts)
        if (isCheckpointReminder(joinTextParts(parts))) break
        nodes.push(contextNode(seq, time, contentBlocks(parts, sessionId), entry, contextLabel(data)))
        eventLocations.set(seq, { kind: 'turn', turn: { turn } })
        annotate(bySeq, seq, {
          lineIndex: line,
          ...(discarded === undefined ? {} : { discarded }),
        })
        break
      }

      case 'CompactionEntry': {
        const summary = readString(data.summary) ?? ''
        nodes.push({
          kind: 'compaction',
          seq,
          time,
          summary,
          summaryEventSeq: seq,
          shadowedItemCount: readNumber(data.first_kept_index) ?? null,
          shadowedTokenCount: readNumber(data.tokens_before) ?? null,
        })
        const joined = joinRequest(sidecarById, absorbed, data.request_id)
        const failure = requestError(joined)
        const request: CompactionRequestView = {
          purpose: 'compaction',
          turn: turn === 0 ? null : turn,
          step: 0,
          startSeq: requestSeq(line),
          startedAt: joined?.startedAt ?? time,
          completedAt: joined?.startedAt == null ? null : joined.completedAt,
          status: requestStatus(joined),
          ...(failure === undefined ? {} : { error: failure }),
          ...requestFacts(joined),
          summary: [{ type: 'text', text: summary }],
          replacementSeq: seq,
        }
        requests.push(request)
        annotate(bySeq, requestSeq(line), { lineIndex: line })
        break
      }

      case 'LLMRequestEntry': {
        const record = decodeLLMRequest(data)
        if (record === undefined) break
        const request = sidecarRequest(record, line, turn, time)
        requests.push(request)
        sidecarById.set(record.requestId, { request, record })
        break
      }

      case 'RewindEntry': {
        const note = readString(data.note) ?? ''
        const rationale = readString(data.rationale) ?? ''
        const content: ContentBlock[] = [
          { type: 'text', text: rationale === '' ? note : rationale },
          ...(rationale === '' || note === '' ? [] : [{ type: 'text' as const, text: note }]),
        ]
        nodes.push(contextNode(seq, time, content, entry, 'rewind'))
        eventLocations.set(seq, { kind: 'turn', turn: { turn } })
        annotate(bySeq, seq, {
          lineIndex: line,
          kind: 'rewind',
          ...(discarded === undefined ? {} : { discarded }),
        })
        break
      }

      case 'SideQuestionEntry': {
        const question = readString(data.question) ?? ''
        const answer = readString(data.answer) ?? ''
        const content: ContentBlock[] = [
          { type: 'text', text: question },
          ...(answer === '' ? [] : [{ type: 'text' as const, text: answer }]),
        ]
        nodes.push(contextNode(seq, time, content, entry, 'btw'))
        eventLocations.set(seq, { kind: 'turn', turn: { turn } })
        annotate(bySeq, seq, {
          lineIndex: line,
          kind: 'btw',
          ...(discarded === undefined ? {} : { discarded }),
        })
        break
      }

      case 'ForkSummaryEntry': {
        const summary = readString(data.summary) ?? ''
        nodes.push({
          kind: 'user',
          seq,
          time,
          content: [{ type: 'text', text: summary }],
          source: entry,
        })
        eventLocations.set(seq, { kind: 'turn', turn: { turn } })
        annotate(bySeq, seq, {
          lineIndex: line,
          ...(discarded === undefined ? {} : { discarded }),
        })
        lastAssistantRequest = null
        break
      }

      case 'SpawnSubAgentEntry': {
        const childSession = readString(data.session_id)
        const callId = unlinkedAgentCalls.shift()
        if (childSession === undefined || callId === undefined) break
        annotate(byCallId, callId, {
          subAgent: {
            sessionId: childSession,
            type: readString(data.sub_agent_type) ?? '',
            desc: readString(data.sub_agent_desc) ?? '',
          },
        })
        break
      }

      case 'CacheHitRateEntry': {
        pendingCachedTokens = readNumber(data.cached_tokens)
        break
      }

      case 'InterruptEntry': {
        failLastRequest(lastAssistantRequest, 'Interrupted')
        break
      }

      case 'StreamErrorItem': {
        failLastRequest(lastAssistantRequest, readString(data.error) ?? 'Stream error')
        break
      }

      default:
        break
    }
  }

  const annotations: TrajectoryAnnotations = { bySeq, byCallId }
  const live = requests.filter(request => !absorbed.has(request))
  attachPrompt(live, options, firstTime ?? 0)
  return {
    eventNodes: nodes,
    eventLocations,
    requests: live,
    callSchemas: schemasByCall(toolNameByCall, options.systemContext),
    partial: null,
    runningCalls: [],
    annotations,
  }
}

function joinRequest(
  sidecars: ReadonlyMap<string, { request: AssistantRequestView; record: LLMRequestRecord }>,
  absorbed: Set<RequestView>,
  value: unknown,
): LLMRequestRecord | undefined {
  const requestId = readString(value)
  if (requestId === undefined) return undefined
  const hit = sidecars.get(requestId)
  if (hit === undefined) return undefined
  absorbed.add(hit.request)
  return hit.record
}

function requestStatus(record: LLMRequestRecord | undefined): 'complete' | 'error' {
  return record !== undefined && record.status !== 'completed' ? 'error' : 'complete'
}

function requestError(record: LLMRequestRecord | undefined): string | undefined {
  if (record === undefined || record.status === 'completed') return undefined
  return record.error ?? (record.status === 'interrupted' ? 'Interrupted' : 'Request failed')
}

interface RecordedRequestFacts {
  provenance?: AssistantProvenanceView
  requestConfig?: AssistantRequestConfig
  usage?: unknown
  timing?: AssistantTiming
}

function requestFacts(record: LLMRequestRecord | undefined): RecordedRequestFacts {
  if (record === undefined) return {}
  const provenance = provenanceOf(record.provider, record.model)
  const config = requestOptions(record)
  const usage = record.usage === undefined ? undefined : toUsageLike(record.usage)
  const timing: AssistantTiming | undefined = record.startedAt === null || record.completedAt === null
    ? undefined
    : {
      stepStartTime: record.startedAt,
      firstTokenTime: record.firstTokenAt,
      completedTime: record.completedAt,
    }
  return {
    ...(provenance === undefined ? {} : { provenance }),
    ...(config === undefined ? {} : { requestConfig: config }),
    ...(usage === undefined ? {} : { usage }),
    ...(timing === undefined ? {} : { timing }),
  }
}

function sidecarRequest(
  record: LLMRequestRecord,
  line: number,
  turn: number,
  fallbackTime: number,
): AssistantRequestView {
  const error = requestError(record)
  return {
    purpose: 'assistant',
    turn: Math.max(1, turn),
    step: SIDECAR_STEP_BASE + line,
    startSeq: requestSeq(line),
    startedAt: record.startedAt ?? fallbackTime,
    completedAt: record.completedAt,
    status: requestStatus(record),
    ...(error === undefined ? {} : { error }),
    ...requestFacts(record),
  }
}

function attachPrompt(
  requests: readonly RequestView[],
  options: BuildSnapshotOptions,
  time: number,
): void {
  const prompt = promptSnapshot(options.systemContext, options.translate)
  if (prompt === undefined) return
  const assistants = requests.filter(
    (request): request is AssistantRequestView => request.purpose === 'assistant',
  )
  const anchor = assistants.find(request => request.step < SIDECAR_STEP_BASE) ?? assistants[0]
  if (anchor === undefined) return
  anchor.prompt = prompt
  anchor.promptChange = { seq: PROMPT_SEQ, time, kind: 'initial' }
}

function schemasByCall(
  toolNameByCall: ReadonlyMap<string, string>,
  context: SystemContext | undefined,
): ReadonlyMap<string, ToolSchema> {
  const byName = toolSchemasByName(context)
  const byCall = new Map<string, ToolSchema>()
  if (byName.size === 0) return byCall
  for (const [callId, name] of toolNameByCall) {
    const schema = byName.get(name)
    if (schema !== undefined) byCall.set(callId, schema)
  }
  return byCall
}

function contextNode(
  seq: number,
  time: number,
  content: readonly ContentBlock[],
  source: unknown,
  label: string | null,
): ContextMessageNode {
  return {
    kind: 'context',
    seq,
    time,
    content,
    source,
    provenance: { role: 'inject', label },
    form: null,
  }
}

function contextLabel(data: Record<string, unknown>): string | null {
  const uiExtra = readRecord(data.ui_extra)
  if (uiExtra === undefined) return null
  const single = readString(uiExtra.type)
  if (single !== undefined) return single
  const kinds = readArray(uiExtra.items)
    .flatMap((item) => {
      const type = readString(readRecord(item)?.type)
      return type === undefined ? [] : [type]
    })
  return kinds.length === 0 ? null : [...new Set(kinds)].join(', ')
}

function provenanceOf(
  provider: string | undefined,
  model: string | undefined,
): AssistantProvenanceView | undefined {
  if (provider === undefined && model === undefined) return undefined
  return { provider: provider ?? '', model: model ?? '' }
}

function requestConfigOf(
  provider: string | undefined,
  model: string | undefined,
  maxTokens: number | undefined,
): AssistantRequestConfig | undefined {
  if (provider === undefined || model === undefined) return undefined
  return { provider, model, ...(maxTokens === undefined ? {} : { maxTokens }) }
}

function failLastRequest(request: AssistantRequestView | null, error: string): void {
  if (request === null || request.status === 'error') return
  request.status = 'error'
  request.error = error
}

function errorCode(outputText: string, status: string | undefined): string {
  const headline = outputText.split('\n').map(line => line.trim()).find(line => line !== '')
  if (headline === undefined) return status ?? 'error'
  return headline.length > ERROR_CODE_MAX_LENGTH
    ? `${headline.slice(0, ERROR_CODE_MAX_LENGTH)}…`
    : headline
}

function discardedOf(row: HistoryRow): TrajectoryDiscarded | undefined {
  if (row.status === 'retracted' || row.status === 'compacted' || row.status === 'rewound') {
    return { status: row.status, droppedBy: row.dropped_by }
  }
  return undefined
}

function annotate<K>(
  map: Map<K, TrajectoryRecordAnnotation>,
  key: K,
  patch: TrajectoryRecordAnnotation,
): void {
  const current = map.get(key)
  map.set(key, current === undefined ? patch : { ...current, ...patch })
}
