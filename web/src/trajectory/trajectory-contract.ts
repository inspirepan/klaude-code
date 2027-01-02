import type {
  ConversationLocation, ConversationNode, ConversationPromptSnapshot,
  RequestView, TrajectoryAnnotations,
} from '../contract/index.ts'

export interface TrajectorySnapshot {
  readonly eventNodes: readonly ConversationNode[]
  readonly eventLocations: ReadonlyMap<number, ConversationLocation>
  readonly requests: readonly RequestView[]
  readonly callSchemas: ReadonlyMap<string, ConversationPromptSnapshot['tools'][number]>
  readonly annotations?: TrajectoryAnnotations
}
