import type { TrajectoryAnnotations } from '../contract/index.ts'
import type { TrajectoryTurnModel } from '../trajectory/layout.ts'
import type { TrajectoryCellProps } from '../trajectory/trajectory-record.ts'

export function applyTrajectoryAnnotations(
  turns: readonly TrajectoryTurnModel[],
  annotations: TrajectoryAnnotations | undefined,
): readonly TrajectoryTurnModel[] {
  if (annotations === undefined) return turns
  if (annotations.bySeq.size === 0 && annotations.byCallId.size === 0) return turns
  let changed = false
  const decorated = turns.map(turn => ({
    ...turn,
    groups: turn.groups.map(group => ({
      ...group,
      cells: group.cells.map((cell) => {
        const next = annotateCell(cell, annotations)
        if (next !== cell) changed = true
        return next
      }),
    })),
  }))
  return changed ? decorated : turns
}

function annotateCell(
  cell: TrajectoryCellProps,
  annotations: TrajectoryAnnotations,
): TrajectoryCellProps {
  const annotation = (cell.sourceSeq === undefined
    ? undefined
    : annotations.bySeq.get(cell.sourceSeq))
    ?? (cell.callId === undefined ? undefined : annotations.byCallId.get(cell.callId))
  if (annotation === undefined) return cell
  return {
    ...cell,
    ...(annotation.kind === undefined ? {} : { kind: annotation.kind }),
    ...(annotation.lineIndex === undefined ? {} : { lineIndex: annotation.lineIndex }),
    ...(annotation.discarded === undefined ? {} : { discarded: annotation.discarded }),
    ...(annotation.auto === undefined ? {} : { auto: annotation.auto }),
    ...(annotation.subAgent === undefined ? {} : { subAgent: annotation.subAgent }),
  }
}
