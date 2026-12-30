import type { ReactNode } from 'react'

export type ImageMediaType = 'image/png' | 'image/jpeg' | 'image/webp' | 'image/gif'

export interface ImageAttachmentRef {
  attachmentId: string
  mediaType: ImageMediaType
  bytes: number
  width: number
  height: number
  name?: string
  originalDimensions?: {
    width: number
    height: number
  }
}

export type ContentBlock =
  | { type: 'text'; text: string }
  | { type: 'reasoning'; text: string }
  | { type: 'image'; attachment: ImageAttachmentRef }
  | { type: 'tool-call'; id: string; name: string; arguments: string }
  | { type: 'tool-result'; toolCallId: string; content: ContentBlock[]; isError?: boolean }

export interface ToolSchema {
  name: string
  description: string
  parameters: Record<string, unknown>
}

export type MessageId = string

export type ConversationLocation =
  | { readonly kind: 'session' }
  | { readonly kind: 'turn'; readonly turn: { readonly turn: number } }
  | {
    readonly kind: 'step'
    readonly turn: { readonly turn: number }
    readonly step: { readonly step: number }
  }
  | { readonly kind: 'unresolved' }

export type MessageImageSource =
  | { readonly attachment: ImageAttachmentRef }
  | {
    readonly preview: {
      readonly url: string
      readonly name?: string
      readonly width?: number
      readonly height?: number
    }
  }

export interface MessageImagesOwnerProps {
  images: readonly MessageImageSource[]
  align: 'start' | 'end'
}

export type RenderMessageImages = (owner: MessageImagesOwnerProps) => ReactNode

export type TrajectoryDiscardedStatus = 'retracted' | 'compacted' | 'rewound'

export interface TrajectoryDiscarded {
  readonly status: TrajectoryDiscardedStatus
  readonly droppedBy: number | null
}

export interface SubAgentLink {
  readonly sessionId: string
  readonly type: string
  readonly desc: string
}

export interface TrajectoryRecordAnnotation {
  readonly lineIndex?: number
  readonly kind?: 'rewind' | 'btw'
  readonly discarded?: TrajectoryDiscarded
  readonly auto?: true
  readonly subAgent?: SubAgentLink
}

export interface TrajectoryAnnotations {
  readonly bySeq: ReadonlyMap<number, TrajectoryRecordAnnotation>
  readonly byCallId: ReadonlyMap<string, TrajectoryRecordAnnotation>
}
