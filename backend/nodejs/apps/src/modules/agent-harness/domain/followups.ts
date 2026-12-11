import { z } from 'zod/v3';
import { RECORD_CHOICES_LABEL } from '../../../libs/utils/answer-choices';
import { HarnessConflictError } from './errors';

/** A suggested next question under a completed answer (UX5). */
export interface TextFollowup {
  text: string;
}

/** One choice of an answer-choices block: its id, and the record it names (by id, never by title), if any. */
export interface AnswerChoiceOption {
  id: string;
  recordId?: string;
}

/**
 * A block of choices under a completed answer, offered by the deployment's extension: `{ id, label, options }` as
 * ids and the label the extension supplied, never a record's title. What a reader sees of it is decided when it is
 * read, for that reader (`readableFollowups`). The same shape as the block the chat route keeps on a message.
 */
export interface AnswerChoicesFollowup {
  kind: 'answer_choices';
  id: string;
  label: string;
  options: AnswerChoiceOption[];
}

/** A follow-up item: a suggested question (`{text}`, as before) or a block of answer choices (`kind`). */
export type Followup = TextFollowup | AnswerChoicesFollowup;

export const MAX_FOLLOWUPS = 3;
export const MAX_FOLLOWUP_CHARS = 160;
/** How long a reader may wait for them after the run ended. */
export const MAX_FOLLOWUPS_WAIT_MS = 15_000;
export const ANSWER_CHOICES_KIND = 'answer_choices';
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

export const answerChoicesItemSchema = z
  .object({
    kind: z.literal(ANSWER_CHOICES_KIND),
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
    (block) =>
      new Set(block.options.map((o) => o.id)).size === block.options.length,
    'option ids are distinct',
  );

/**
 * What a worker sends: up to three suggested questions and at most one block of choices, one item at least. A text
 * item has no `kind`; a worker only sends a block to a Node that names the `followups_answer_choices` feature.
 */
export const followupItemsSchema = z
  .array(z.union([textItemSchema, answerChoicesItemSchema]))
  .min(1)
  .max(MAX_FOLLOWUPS + 1)
  .refine(
    (items) =>
      items.filter((item) => 'text' in item).length <= MAX_FOLLOWUPS &&
      items.filter((item) => 'kind' in item).length <= 1,
    `at most ${String(MAX_FOLLOWUPS)} questions and one block of choices`,
  );

const isChoices = (item: Followup): item is AnswerChoicesFollowup =>
  'kind' in item;

/** A block's label as kept: `RECORD_CHOICES_LABEL` when an option names a record (the text could quote its title). */
const labelOf = (block: z.infer<typeof answerChoicesItemSchema>): string =>
  block.options.some((o) => o.recordId !== undefined)
    ? RECORD_CHOICES_LABEL
    : block.label;

/** A parsed item as it is kept: a question as `{text}`, a block with its ids and label (nothing else of it). */
const kept = (item: z.infer<typeof followupItemsSchema>[number]): Followup =>
  'text' in item
    ? { text: item.text }
    : {
        kind: ANSWER_CHOICES_KIND,
        id: item.id,
        label: labelOf(item),
        options: item.options.map(({ id, recordId }) => ({
          id,
          ...(recordId !== undefined ? { recordId } : {}),
        })),
      };

/** What is stored for a run's follow-ups: the validated items, as kept (a text item is exactly `{text}`). */
export function storedFollowups(followups: readonly Followup[]): Followup[] {
  const parsed = followupItemsSchema.safeParse(followups);
  return parsed.success ? parsed.data.map(kept) : [];
}

/** The `items` of a `followups` activity frame; null when they are not valid items. */
export function followupsOf(data: unknown): Followup[] | null {
  const items: unknown =
    typeof data === 'object' && data !== null
      ? (data as Record<string, unknown>)['items']
      : undefined;
  const parsed = followupItemsSchema.safeParse(items);
  return parsed.success ? parsed.data.map(kept) : null;
}

/**
 * The suggested questions among a run's items, for the views that have always carried them (the activity panel and
 * the run timeline): a block of choices is served only by the follow-ups read, resolved for that reader.
 */
export function textFollowups(
  followups: readonly Followup[] | undefined,
): TextFollowup[] {
  return (followups ?? []).filter(
    (item): item is TextFollowup => !isChoices(item),
  );
}

/** The block of choices among a run's items, if it has one. */
export function answerChoicesOf(
  followups: readonly Followup[] | undefined,
): AnswerChoicesFollowup | undefined {
  return (followups ?? []).find(isChoices);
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
 * A run's items as one reader sees them. A reader who does not own the run sees no block; one who does sees each
 * option whose record they can read (`readable(recordId)` false, including a check that could not answer, drops
 * it), and no block when none is left. A block that does not parse is dropped. The suggested questions are as they
 * were.
 */
export function readableFollowups(
  followups: readonly Followup[],
  viewer: { owner: boolean; readable: (recordId: string) => boolean },
): Followup[] {
  return followups.flatMap((item) => {
    if (!isChoices(item)) return [item];
    if (!viewer.owner) return [];
    const block = answerChoicesItemSchema.safeParse(item);
    if (!block.success) return [];
    const options = block.data.options.filter(
      (o) => o.recordId === undefined || viewer.readable(o.recordId),
    );
    // The label is decided on the whole block, before this reader's options are filtered.
    return options.length === 0
      ? []
      : [kept({ ...block.data, label: labelOf(block.data), options })];
  });
}

/** Every record the block among these items names through its options. */
export function answerChoiceRecordIds(
  followups: readonly Followup[] | undefined,
): string[] {
  return (answerChoicesOf(followups)?.options ?? []).flatMap((o) =>
    o.recordId === undefined ? [] : [o.recordId],
  );
}

/** What storing a run's follow-ups did; the first write wins. */
export type FollowupsWrite =
  | { outcome: 'stored' | 'kept'; followups: Followup[] }
  | { outcome: 'not_completed' };
