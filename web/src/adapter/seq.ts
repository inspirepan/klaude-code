export const SEQ_SLOTS_PER_LINE = 8

export const SEQ_OFFSET_REQUEST = 0

export const SEQ_OFFSET_NODE = 1

export function seqBase(lineIndex: number): number {
  return lineIndex * SEQ_SLOTS_PER_LINE
}

export function requestSeq(lineIndex: number): number {
  return seqBase(lineIndex) + SEQ_OFFSET_REQUEST
}

export function nodeSeq(lineIndex: number): number {
  return seqBase(lineIndex) + SEQ_OFFSET_NODE
}

export function lineIndexOfSeq(seq: number): number {
  return Math.floor(seq / SEQ_SLOTS_PER_LINE)
}
