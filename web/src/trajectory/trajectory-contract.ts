import type {
  ConversationLocation, ConversationNode, ConversationPromptSnapshot, PartialAssistant,
  RequestView, RunningToolCall, TrajectoryAnnotations,
} from '../contract/index.ts'

export interface TrajectorySnapshot {
  readonly eventNodes: readonly ConversationNode[]
  readonly eventLocations: ReadonlyMap<number, ConversationLocation>
  readonly requests: readonly RequestView[]
  readonly callSchemas: ReadonlyMap<string, ConversationPromptSnapshot['tools'][number]>
  readonly partial: PartialAssistant | null
  readonly runningCalls: readonly RunningToolCall[]
  readonly annotations?: TrajectoryAnnotations
}
