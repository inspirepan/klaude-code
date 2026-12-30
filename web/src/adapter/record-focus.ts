import type { TrajectoryTurnModel } from '../trajectory/layout.ts'
import type { TrajectoryCellProps } from '../trajectory/trajectory-record.ts'
import { trajectoryRecordId } from '../trajectory/trajectory-record.ts'

export interface TrajectoryLineFocus {
  readonly line: number
}

export interface TrajectoryRecordFocus {
  readonly index: number
}

export const FOCUS_NEAR_LINES = 3

interface CacheEntry {
  readonly turns: readonly TrajectoryTurnModel[]
  readonly recordId: string | null
  readonly focus: TrajectoryRecordFocus | null
}

const RESOLVED = new WeakMap<TrajectoryLineFocus, CacheEntry>()

function nearestCell(
  turns: readonly TrajectoryTurnModel[],
  line: number,
): TrajectoryCellProps | null {
  let best: { cell: TrajectoryCellProps, distance: number } | null = null
  let reachesLine = false
  for (const turn of turns) {
    for (const group of turn.groups) {
      for (const cell of group.cells) {
        if (cell.lineIndex === undefined || cell.requestOnly === true) continue
        if (cell.lineIndex === line) return cell
        if (cell.lineIndex < line) reachesLine = true
        const distance = Math.abs(cell.lineIndex - line)
        if (distance > FOCUS_NEAR_LINES) continue
        if (best === null || distance < best.distance) best = { cell, distance }
      }
    }
  }
  return reachesLine ? best?.cell ?? null : null
}

export function trajectoryRecordIndexForLine(
  turns: readonly TrajectoryTurnModel[],
  line: number,
): number | null {
  return nearestCell(turns, line)?.index ?? null
}

export function trajectoryRecordFocus(
  turns: readonly TrajectoryTurnModel[],
  command: TrajectoryLineFocus | null | undefined,
): TrajectoryRecordFocus | null {
  if (command === null || command === undefined) return null
  const cached = RESOLVED.get(command)
  if (cached !== undefined && cached.turns === turns) return cached.focus
  const cell = nearestCell(turns, command.line)
  const recordId = cell === null ? null : trajectoryRecordId(cell)
  const focus = cached !== undefined && cached.recordId === recordId
    ? cached.focus
    : (cell === null ? null : { index: cell.index })
  RESOLVED.set(command, { turns, recordId, focus })
  return focus
}
