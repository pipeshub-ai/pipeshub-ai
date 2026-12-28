/**
 * Memory v2, answer passages: when an assistant's answer may be served back to its person as what the assistant said.
 * Pure. The serve gate and the packet read these; the run's end writes the mark (`AnswerMemoryMarker`).
 *
 * An answer is served only when its label is complete, first-party, names no record and rests on nothing but the
 * person's own words (`passage:` references, each re-checked at serve), and its row carries a mark made at its run's
 * end, pinned to the row's content revision and to the question it answers. A row with no mark (written before the
 * switch, by an older Node, a fork's copy, a rewrite since) is never served.
 */
import type { AudienceDescriptor } from '../../../libs/repositories/conversation';
import type { TurnLabel } from './turn-labels';

/** What `markAnswerServable` stored: the answer's revision then, and its question's. */
export interface AnswerMark {
  contentRev: number;
  question: { messageId: string; contentRev: number };
}

const revision = (value: unknown): value is number =>
  typeof value === 'number' && Number.isInteger(value) && value >= 0;

/** The stored mark, or null when absent, of another version, or malformed (never read as servable). */
export function answerMark(value: unknown): AnswerMark | null {
  if (typeof value !== 'object' || value === null) return null;
  const { v, contentRev, question } = value as Record<string, unknown>;
  if (v !== 1 || !revision(contentRev)) return null;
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
  return { contentRev, question: { messageId, contentRev: questionRev } };
}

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
