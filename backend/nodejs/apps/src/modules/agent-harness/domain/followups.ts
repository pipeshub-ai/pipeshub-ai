import { z } from 'zod/v3';
import { RECORD_CHOICES_LABEL } from '../../../libs/utils/answer-choices';
import { HarnessConflictError } from './errors';

/** A suggested next question under a completed answer (UX5). */
export interface Followup {
  text: string;
}

/** One choice of a block of answer choices: its id, and the record it names (by id, never by title), if any. */
export interface AnswerChoiceOption {
  id: string;
  recordId?: string;
}

/**
 * A block of choices under a completed answer, offered by the deployment's extension: `{ id, label, options }` as ids
 * and the label the extension supplied, never a record's title. Kept on the run beside its `followups`, never among
 * them, so a client that reads `followups` reads them as it always did. What a reader sees of it is decided when it is
 * read, for that reader (`readableAnswerChoices`). The same shape as the block the chat route keeps on a message.
 */
export interface AnswerChoices {
  id: string;
  label: string;
  options: AnswerChoiceOption[];
}

/** A run's follow-ups: up to three suggested questions, and at most one block of answer choices beside them. */
export interface RunFollowups {
  followups: Followup[];
  answerChoices?: AnswerChoices;
}

export const MAX_FOLLOWUPS = 3;
export const MAX_FOLLOWUP_CHARS = 160;
/** How long a reader may wait for them after the run ended. */
export const MAX_FOLLOWUPS_WAIT_MS = 15_000;
export const MAX_CHOICE_OPTIONS = 8;
const MAX_CHOICE_ID_CHARS = 128;
const MAX_CHOICE_BLOCK_ID_CHARS = 64;
const MAX_CHOICE_LABEL_CHARS = 200;

/** Code points, as the worker counts them (Python `len`), not UTF-16 units. */
const followupText = z.string().refine(
  (text) => {
    const length = Array.from(text).length;
    return length >= 1 && length <= MAX_FOLLOWUP_CHARS;
  },
  `1 to ${String(MAX_FOLLOWUP_CHARS)} characters`,
);

const boundedChoiceId = (max: number): z.ZodString =>
  z.string().min(1).max(max);

const textItemSchema = z.object({ text: followupText }).strict();

export const followupItemsSchema = z
  .array(textItemSchema)
  .min(1)
  .max(MAX_FOLLOWUPS);

export const answerChoicesSchema = z
  .object({
    id: boundedChoiceId(MAX_CHOICE_BLOCK_ID_CHARS),
    label: boundedChoiceId(MAX_CHOICE_LABEL_CHARS),
    options: z
      .array(
        z
          .object({
            id: boundedChoiceId(MAX_CHOICE_ID_CHARS),
            recordId: boundedChoiceId(MAX_CHOICE_ID_CHARS).optional(),
          })
          .strict(),
      )
      .min(1)
      .max(MAX_CHOICE_OPTIONS),
  })
  .strict()
  .refine(
    (block: AnswerChoices) =>
      new Set(block.options.map((o) => o.id)).size === block.options.length,
    'option ids are distinct',
  );

/**
 * What a worker offers: up to three suggested questions and at most one block of choices beside them, one of the two
 * at least. A worker sends the block only to a Node that names the `run_answer_choices` feature.
 */
export const offeredFollowupsSchema = z
  .object({
    items: z.array(textItemSchema).max(MAX_FOLLOWUPS),
    answerChoices: answerChoicesSchema.optional(),
  })
  .refine(
    (offer: { items: Followup[]; answerChoices?: AnswerChoices }) =>
      offer.items.length > 0 || offer.answerChoices !== undefined,
    'a question or a block of choices',
  );

/** A block's label as kept: `RECORD_CHOICES_LABEL` when an option names a record (the text could quote its title). */
const labelOf = (block: AnswerChoices): string =>
  block.options.some((o) => o.recordId !== undefined)
    ? RECORD_CHOICES_LABEL
    : block.label;

/** A parsed block as it is kept: its ids and label, nothing else of it. */
const keptBlock = (block: AnswerChoices): AnswerChoices => ({
  id: block.id,
  label: labelOf(block),
  options: block.options.map(({ id, recordId }) => ({
    id,
    ...(recordId !== undefined ? { recordId } : {}),
  })),
});

/** What is stored for a run: the validated questions, each exactly `{text}`, and the block, as kept, if valid. */
export function storedFollowups(offer: RunFollowups): RunFollowups {
  const items = followupItemsSchema.safeParse(offer.followups);
  const block =
    offer.answerChoices === undefined
      ? undefined
      : answerChoicesSchema.safeParse(offer.answerChoices);
  return {
    followups: items.success
      ? items.data.map(({ text }: Followup) => ({ text }))
      : [],
    ...(block?.success === true
      ? { answerChoices: keptBlock(block.data) }
      : {}),
  };
}

/** The `items` of a `followups` activity frame; null when they are not 1–3 bounded texts. The bus never carries a block. */
export function followupsOf(data: unknown): Followup[] | null {
  const items: unknown =
    typeof data === 'object' && data !== null
      ? (data as Record<string, unknown>)['items']
      : undefined;
  const parsed = followupItemsSchema.safeParse(items);
  return parsed.success
    ? parsed.data.map(({ text }: Followup) => ({ text }))
    : null;
}

/**
 * Why the admission of a turn that answers from a block was refused: the block was picked from already, or no completed
 * run of the person in this conversation holds it. The mark is made in that admission, so a block runs once.
 */
export const answerChoiceUsed = (): HarnessConflictError =>
  new HarnessConflictError(
    'INTERACTION_NOT_OPEN',
    'This choice was already used',
  );

/**
 * A run's block as one reader sees it. A reader who does not own the run sees none; one who does sees each option whose
 * record they can read (`readable(recordId)` false, including a check that could not answer, drops it), and no block
 * when none is left. A block that does not parse is dropped.
 */
export function readableAnswerChoices(
  block: AnswerChoices | undefined,
  viewer: { owner: boolean; readable: (recordId: string) => boolean },
): AnswerChoices | undefined {
  if (block === undefined || !viewer.owner) return undefined;
  const parsed = answerChoicesSchema.safeParse(block);
  if (!parsed.success) return undefined;
  const options = parsed.data.options.filter(
    (o: AnswerChoiceOption) =>
      o.recordId === undefined || viewer.readable(o.recordId),
  );
  // The label is decided on the whole block, before this reader's options are filtered.
  return options.length === 0
    ? undefined
    : {
        id: parsed.data.id,
        label: labelOf(parsed.data),
        options: keptBlock({ ...parsed.data, options }).options,
      };
}

/** Every record a block names through its options. */
export function answerChoiceRecordIds(
  block: AnswerChoices | undefined,
): string[] {
  return (block?.options ?? []).flatMap((o) =>
    o.recordId === undefined ? [] : [o.recordId],
  );
}

/** What storing a run's follow-ups did; the first write wins. */
export type FollowupsWrite =
  | ({ outcome: 'stored' | 'kept' } & RunFollowups)
  | { outcome: 'not_completed' };
