import type { LabelledAnswerRow } from '../../../../src/libs/repositories/conversation/types'

/** `listLabelledAnswers` of a store whose answers keep neither a label nor a version: a row at every place asked for. */
export const answersWithoutLabels = (_orgId: string, _sessionId: string, maxSeq: number): Promise<LabelledAnswerRow[]> =>
  Promise.resolve(Array.from({ length: maxSeq + 1 }, (_, seq) => ({ seq })))
