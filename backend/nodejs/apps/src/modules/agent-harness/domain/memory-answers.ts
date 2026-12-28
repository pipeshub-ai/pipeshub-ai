/**
 * Memory v2, answer passages: when an assistant's answer may be served back to its person as what the assistant said.
 * Pure. The serve gate and the packet read these; the run's end writes the mark (`AnswerMemoryMarker`).
 *
 * An answer is served only when its label is complete, first-party, names no record and rests on nothing but the
 * person's own words (`passage:` references, each re-checked at serve), and its row carries a v2 mark made at its run's
 * end, pinned to the row's content revision, to the question it answers and to a fingerprint of every row ahead of it
 * in its conversation. A row with no such mark (written before the switch or before v2, by an older Node, a fork's
 * copy, a rewrite since) is never served.
 */
import type {
  AudienceDescriptor,
  HistoryRevisions,
} from '../../../libs/repositories/conversation';
import type { TurnLabel } from './turn-labels';

/**
 * What `markAnswerServable` stored (v2): the answer's revision then, its question's, and the fingerprint of every row
 * ahead of it in its conversation, as the run's end read it. A v1 mark cannot say its history stands: never servable.
 */
export interface AnswerMark {
  contentRev: number;
  question: { messageId: string; contentRev: number };
  history: HistoryRevisions;
}

const revision = (value: unknown): value is number =>
  typeof value === 'number' && Number.isInteger(value) && value >= 0;

/** A `HistoryRevisions` as stored, or null when any count is missing or not a non-negative integer. */
export function historyOf(value: unknown): HistoryRevisions | null {
  if (typeof value !== 'object' || value === null) return null;
  const { rows, live, revs } = value as Record<string, unknown>;
  return revision(rows) && revision(live) && revision(revs)
    ? { rows, live, revs }
    : null;
}

/** Whether two fingerprints describe the same rows ahead. */
export const sameHistory = (
  a: HistoryRevisions,
  b: HistoryRevisions,
): boolean => a.rows === b.rows && a.live === b.live && a.revs === b.revs;

/** The stored mark, or null when absent, of another version, or malformed (never read as servable). */
export function answerMark(value: unknown): AnswerMark | null {
  if (typeof value !== 'object' || value === null) return null;
  const { v, contentRev, question, history } = value as Record<string, unknown>;
  if (v !== 2 || !revision(contentRev)) return null;
  const ahead = historyOf(history);
  if (ahead === null) return null;
  if (typeof question !== 'object' || question === null) return null;
  const { messageId, contentRev: questionRev } = question as Record<
    string,
    unknown
  >;
  if (
    typeof messageId !== 'string' ||
    messageId === '' ||
    !revision(questionRev)
  )
    return null;
  return {
    contentRev,
    question: { messageId, contentRev: questionRev },
    history: ahead,
  };
}

/**
 * Whether an answer row's mark stands now: a v2 mark of the row's current revision whose fingerprint equals the rows
 * ahead of it as `historyRevisions` reads them now (`now` undefined: not read, unknown, refused).
 */
export const markStands = (
  row: { contentRev: number; memoryServable?: unknown },
  now: HistoryRevisions | undefined,
): boolean => {
  const mark = answerMark(row.memoryServable);
  return (
    mark !== null &&
    now !== undefined &&
    mark.contentRev === row.contentRev &&
    sameHistory(mark.history, now)
  );
};

/**
 * The label of an answer that rests on the person's own words alone: complete, first-party, no record, and every memory
 * it names a `passage:` reference (their words, or an answer served under this same rule, whose set it carries flat).
 * A kept memory carries a label of its own that can name records, so one keeps the answer unserved. A label past
 * `MAX_LABEL_MEMORIES` is already incomplete. The references themselves are re-checked at every serve (the gate).
 */
export const answerRestsOnOwnWords = (
  label: TurnLabel | null | undefined,
): boolean =>
  label !== null &&
  label !== undefined &&
  label.complete &&
  label.integrity === 'first_party' &&
  label.sources.length === 0 &&
  (label.memories ?? []).every((ref) => passageContentKey(ref) !== null);

/** The content key a `passage:<contentKey>:<start>-<end>` reference names (`packet.py` `_REF`); null for any other. */
export function passageContentKey(ref: string): string | null {
  const found = /^passage:([A-Za-z0-9][A-Za-z0-9_.:-]*):(\d+)-(\d+)$/.exec(ref);
  return found?.[1] ?? null;
}

/** Someone besides its owner can read the conversation: an answer there may restate their words. */
export const audienceShared = (audience: AudienceDescriptor): boolean =>
  audience.shareUsers.length > 0 ||
  audience.shareTeams.length > 0 ||
  audience.openProject !== undefined;
