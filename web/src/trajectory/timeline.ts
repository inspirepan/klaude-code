import type { TrajectoryTurnModel } from './layout.ts'
import type { TrajectoryTranslate } from './locales.ts'
import { formatDurationMillis } from './trajectory-record.ts'
import type { TrajectoryCellKind, TrajectoryCellProps } from './trajectory-record.ts'

export type TrajectoryTimelineMode = 'sequence' | 'duration' | 'time' | 'actual'

export interface TrajectoryTimeRange {
  start: number
  end: number
}

export interface TrajectoryTimelineSpan extends TrajectoryTimeRange {
  index: number
  isError: boolean
  kind: TrajectoryCellKind
  label: string
  lane: number
  discarded?: true
}

export interface TrajectoryTimelineTurnBoundary {
  turn: number
  time: number
}

export interface TrajectoryTimelineModel extends TrajectoryTimeRange {
  spans: readonly TrajectoryTimelineSpan[]
  turnBoundaries: readonly TrajectoryTimelineTurnBoundary[]
}

export function formatTimelineOffset(
  milliseconds: number,
  t: TrajectoryTranslate,
): string {
  return formatDurationMillis(milliseconds, t)
}

function laneFor(kind: TrajectoryCellKind): number {
  if (kind === 'tool') return 2
  if (kind === 'message' || kind === 'compacted') return 1
  return 0
}

function finite(value: number | null | undefined): value is number {
  return value !== null && value !== undefined && Number.isFinite(value)
}

function cellRange(cell: TrajectoryCellProps): TrajectoryTimeRange | null {
  if (!finite(cell.startedAt)) return null
  const durationMs = finite(cell.timeSeconds)
    ? Math.max(0, cell.timeSeconds * 1_000)
    : 0
  return { start: cell.startedAt, end: cell.startedAt + durationMs }
}

export function deriveTrajectoryTimeline(
  turns: readonly TrajectoryTurnModel[],
  mode: TrajectoryTimelineMode = 'sequence',
): TrajectoryTimelineModel | null {
  if (mode !== 'sequence') {
    return deriveTimedTimeline(
      turns,
      mode === 'duration' || mode === 'actual',
      mode === 'duration',
    )
  }
  const spans: TrajectoryTimelineSpan[] = []
  const turnBoundaries: TrajectoryTimelineTurnBoundary[] = []

  for (const turn of turns) {
    const cells = turn.groups.flatMap(group =>
      group.cells.filter(cell => cell.requestOnly !== true),
    )
    if (cells.length === 0) continue
    if (turn.turn !== null) {
      turnBoundaries.push({
        turn: turn.turn,
        time: spans.length,
      })
    }
    spans.push(...cells.map((cell, offset): TrajectoryTimelineSpan => ({
      start: spans.length + offset,
      end: spans.length + offset + 1,
      index: cell.index,
      isError: cell.isError === true,
      kind: cell.kind,
      label: cell.text,
      lane: laneFor(cell.kind),
      ...(cell.discarded === undefined ? {} : { discarded: true as const }),
    })))
  }

  if (spans.length === 0) return null
  return {
    start: 0,
    end: spans.length,
    spans,
    turnBoundaries,
  }
}

function deriveTimedTimeline(
  turns: readonly TrajectoryTurnModel[],
  actualDuration: boolean,
  compressIdle: boolean,
): TrajectoryTimelineModel | null {
  const timedTurns = turns.flatMap((turn) => {
    const rawSpans = turn.groups.flatMap(group =>
      group.cells.flatMap((cell): TrajectoryTimelineSpan[] => {
        if (cell.requestOnly === true) return []
        const range = cellRange(cell)
        return range === null
          ? []
          : [{
            ...range,
            index: cell.index,
            isError: cell.isError === true,
            kind: cell.kind,
            label: cell.text,
            lane: laneFor(cell.kind),
            ...(cell.discarded === undefined ? {} : { discarded: true as const }),
          }]
      }),
    )
    return rawSpans.length === 0 ? [] : [{ turn: turn.turn, rawSpans }]
  })
  const rawSpans = timedTurns.flatMap(turn => turn.rawSpans)
  if (rawSpans.length === 0) return null

  const removedIdleBySpan = new Map<TrajectoryTimelineSpan, number>()
  let removedIdle = 0
  let coveredUntil: number | null = null
  for (const span of [...rawSpans].sort((left, right) =>
    left.start - right.start || left.end - right.end)) {
    if (compressIdle && coveredUntil !== null && span.start > coveredUntil) {
      removedIdle += span.start - coveredUntil
    }
    removedIdleBySpan.set(span, removedIdle)
    coveredUntil = coveredUntil === null ? span.end : Math.max(coveredUntil, span.end)
  }

  const spans: TrajectoryTimelineSpan[] = []
  const turnBoundaries: TrajectoryTimelineTurnBoundary[] = []
  for (const turn of timedTurns) {
    const projected = turn.rawSpans.map((span): TrajectoryTimelineSpan => {
      const offset = removedIdleBySpan.get(span) ?? 0
      return {
        ...span,
        start: span.start - offset,
        end: (actualDuration ? span.end : span.start) - offset,
      }
    })
    spans.push(...projected)
    if (turn.turn !== null) {
      turnBoundaries.push({
        turn: turn.turn,
        time: Math.min(...projected.map(span => span.start)),
      })
    }
  }

  return {
    start: Math.min(...spans.map(span => span.start)),
    end: Math.max(...spans.map(span => span.end)),
    spans,
    turnBoundaries,
  }
}

export function trajectoryTimelineFocusIndexes(
  turns: readonly TrajectoryTurnModel[],
  range: TrajectoryTimeRange,
  mode: TrajectoryTimelineMode = 'sequence',
): ReadonlySet<number> {
  const model = deriveTrajectoryTimeline(turns, mode)
  return new Set(
    model?.spans
      .filter(span => span.start <= range.end && span.end >= range.start)
      .map(span => span.index),
  )
}

export const TIMELINE_PX_PER_RECORD = 6
export const TIMELINE_PX_PER_MS = 0.004
export const TIMELINE_MINIMUM_ZOOM_RECORDS = 4
export const TIMELINE_MINIMUM_ZOOM_MS = 20
export const TIMELINE_ZOOM_EXPONENT = 0.0015
export const TIMELINE_TAIL_FOLLOW_PX = 2
export const TIMELINE_REVEAL_MS = 180

export interface TrajectoryTimelineScale {
  pxPerUnit: number
  minimumPxPerUnit: number
  maximumPxPerUnit: number
  contentWidth: number
  maxScrollLeft: number
  visibleDuration: number
}

export interface TrajectoryTimelineScaleInput {
  mode: TrajectoryTimelineMode
  fullDuration: number
  containerWidth: number
  pxPerUnit: number | null
}

function clampNumber(value: number, minimum: number, maximum: number): number {
  return Math.min(Math.max(value, minimum), maximum)
}

export function timelineZoomFloorUnits(mode: TrajectoryTimelineMode): number {
  return mode === 'sequence' ? TIMELINE_MINIMUM_ZOOM_RECORDS : TIMELINE_MINIMUM_ZOOM_MS
}

export function timelineDefaultPxPerUnit(mode: TrajectoryTimelineMode): number {
  return mode === 'sequence' ? TIMELINE_PX_PER_RECORD : TIMELINE_PX_PER_MS
}

export function timelineScale(
  input: TrajectoryTimelineScaleInput,
): TrajectoryTimelineScale {
  const fullDuration = Math.max(1, input.fullDuration)
  const containerWidth = Math.max(0, input.containerWidth)
  const requested = input.pxPerUnit === null
    || !Number.isFinite(input.pxPerUnit)
    || input.pxPerUnit <= 0
    ? timelineDefaultPxPerUnit(input.mode)
    : input.pxPerUnit
  const minimumPxPerUnit = containerWidth === 0 ? 0 : containerWidth / fullDuration
  const maximumPxPerUnit = containerWidth === 0
    ? Number.POSITIVE_INFINITY
    : containerWidth / Math.min(timelineZoomFloorUnits(input.mode), fullDuration)
  const pxPerUnit = clampNumber(requested, minimumPxPerUnit, maximumPxPerUnit)
  const contentWidth = Math.max(containerWidth, fullDuration * pxPerUnit)
  return {
    contentWidth,
    maxScrollLeft: Math.max(0, contentWidth - containerWidth),
    maximumPxPerUnit,
    minimumPxPerUnit,
    pxPerUnit,
    visibleDuration: containerWidth === 0
      ? fullDuration
      : Math.min(fullDuration, containerWidth / pxPerUnit),
  }
}

export function timelineZoomPxPerUnit(
  scale: TrajectoryTimelineScale,
  deltaY: number,
): number {
  return clampNumber(
    scale.pxPerUnit * Math.exp(-deltaY * TIMELINE_ZOOM_EXPONENT),
    scale.minimumPxPerUnit,
    scale.maximumPxPerUnit,
  )
}

export function timelineZoomScrollLeft(input: {
  scrollLeft: number
  cursorOffset: number
  pxPerUnit: number
  nextPxPerUnit: number
  maxScrollLeft: number
}): number {
  const anchorUnits = (input.scrollLeft + input.cursorOffset)
    / Math.max(input.pxPerUnit, Number.EPSILON)
  return clampNumber(
    anchorUnits * input.nextPxPerUnit - input.cursorOffset,
    0,
    Math.max(0, input.maxScrollLeft),
  )
}

export function timelineFollowsTail(
  scrollLeft: number,
  maxScrollLeft: number,
): boolean {
  return maxScrollLeft - scrollLeft <= TIMELINE_TAIL_FOLLOW_PX
}

export function timelineRevealScrollLeft(input: {
  scrollLeft: number
  containerWidth: number
  spanLeft: number
  spanRight: number
  maxScrollLeft: number
}): number {
  const maxScrollLeft = Math.max(0, input.maxScrollLeft)
  const scrollLeft = clampNumber(input.scrollLeft, 0, maxScrollLeft)
  if (input.containerWidth <= 0) return scrollLeft
  const visibleRight = scrollLeft + input.containerWidth
  if (input.spanRight > scrollLeft && input.spanLeft < visibleRight) return scrollLeft
  return clampNumber(
    input.spanRight <= scrollLeft
      ? input.spanLeft
      : input.spanRight - input.containerWidth,
    0,
    maxScrollLeft,
  )
}

export function timelineEarlierScrollLeft(input: {
  scrollLeft: number
  previousContentWidth: number
  nextContentWidth: number
  maxScrollLeft: number
}): number {
  return clampNumber(
    input.scrollLeft + (input.nextContentWidth - input.previousContentWidth),
    0,
    Math.max(0, input.maxScrollLeft),
  )
}
