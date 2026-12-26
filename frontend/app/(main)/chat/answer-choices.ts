import type { CitationMaps } from './components/message-area/response-tabs/citations/types';
import type { ActivityFollowup } from './types';

/**
 * Answer choices: a block of follow-up choices the server saved on a finished answer. The block holds ids and a label
 * the server supplied, never titles: an option that names a record (`recordId`) is shown by that record's name only
 * when the message's own readable citations carry it, otherwise as a numbered option.
 */
export interface AnswerChoiceOption {
  id: string;
  recordId?: string;
}

export interface AnswerChoicesBlock {
  id: string;
  label: string;
  options: AnswerChoiceOption[];
}

const isOption = (value: unknown): value is AnswerChoiceOption => {
  if (typeof value !== 'object' || value === null) return false;
  const { id, recordId } = value as Record<string, unknown>;
  return typeof id === 'string' && id !== '' && (recordId === undefined || typeof recordId === 'string');
};

/** The block from a saved message, or null when it is absent or not a block. */
export function answerChoicesOf(value: unknown): AnswerChoicesBlock | null {
  if (typeof value !== 'object' || value === null) return null;
  const { id, label, options } = value as Record<string, unknown>;
  if (typeof id !== 'string' || id === '' || typeof label !== 'string' || label === '') return null;
  if (!Array.isArray(options) || options.length === 0 || !options.every(isOption)) return null;
  return { id, label, options: options.map(({ id: optionId, recordId }) => ({ id: optionId, ...(recordId ? { recordId } : {}) })) };
}

/**
 * The name to show for an option, from the message's own citations (the records the reader can read), else null so the
 * caller shows the numbered fallback. No other source is consulted: the block carries no title.
 */
export function answerChoiceName(option: AnswerChoiceOption, citations: CitationMaps | undefined): string | null {
  if (!option.recordId || !citations) return null;
  const citationId = citations.sources[option.recordId];
  const name = citationId ? citations.citations[citationId]?.recordName : undefined;
  return name && name.trim() !== '' ? name : null;
}

/** The text a pick sends as the follow-up's message (the server answers the saved question, not this text). */
export function answerChoiceMessage(label: string, optionName: string): string {
  return `${label}: ${optionName}`;
}

/**
 * A durable run's follow-ups as read for this reader: its suggested questions and, when the run offered one, the block
 * of choices (resolved by the server for this reader). The block rides on the list so a reader of the questions alone
 * is unchanged.
 */
export type RunFollowups = ActivityFollowup[] & { choices?: AnswerChoicesBlock };

/** `followups` with the block among the route's `items` (a `kind: "answer_choices"` item), if there is a valid one. */
export function withAnswerChoices(followups: ActivityFollowup[], items: unknown): RunFollowups {
  const found = Array.isArray(items)
    ? items.find((item) => typeof item === 'object' && item !== null && (item as { kind?: unknown }).kind === 'answer_choices')
    : undefined;
  const block = answerChoicesOf(found);
  if (block === null) return followups;
  // Not enumerable: the list reads and compares as the questions alone, as it always did.
  return Object.defineProperty(followups, 'choices', { value: block, enumerable: false }) as RunFollowups;
}
