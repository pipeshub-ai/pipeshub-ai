import type { WorkerFeature } from '../contracts/generated/ext/pipeshub/enums';
import type { HarnessRun, RunInputSnapshot } from './execution';
import { OUTPUT_LOCALE_FEATURE } from './output-locale';

/**
 * R33JGAPS-FU-1: a chat turn's `keywordSearchBudget` (`short` | `full`) reaches the run's knowledge searches, as it
 * does on today's loop, while a live worker reads it; an older worker's input model refuses the field.
 */
export const KEYWORD_SEARCH_BUDGET_FEATURE: WorkerFeature =
  'keyword_search_budget';

/**
 * A card reply's option ids (`cardAnswers`): a worker that reads them checks them against the card the conversation
 * saved and resumes by question id and option id; one that does not gets the reply's text alone, as before.
 */
export const CARD_ANSWERS_FEATURE: WorkerFeature = 'card_answers';

/**
 * Whether text typed after a card answers it, as admission decided (`openCardReply`): a regenerate keeps the decision
 * its question was stored with. A worker that reads it uses it; one that does not decides again from the run's own
 * admission time, so a reply asked again after its card expired reads as a request of its own.
 */
export const OPEN_CARD_REPLY_FEATURE: WorkerFeature = 'open_card_reply';

/**
 * Run-input fields an older worker's input model refuses (it forbids unknown fields), each with the guarded feature
 * a worker that reads it advertises. Admission keeps a field only while a live worker serves its feature; a run the
 * sweeper relaxed off the feature (DUR2) is claimed without the field and runs as before it existed.
 */
export const GUARDED_INPUT_FIELDS: Readonly<
  Partial<Record<keyof RunInputSnapshot, WorkerFeature>>
> = {
  locale: OUTPUT_LOCALE_FEATURE,
  keywordSearchBudget: KEYWORD_SEARCH_BUDGET_FEATURE,
  cardAnswers: CARD_ANSWERS_FEATURE,
  openCardReply: OPEN_CARD_REPLY_FEATURE,
};

const guardedEntries = (): Array<[keyof RunInputSnapshot, WorkerFeature]> =>
  Object.entries(GUARDED_INPUT_FIELDS) as Array<
    [keyof RunInputSnapshot, WorkerFeature]
  >;

/** The guarded features an input needs: one per guarded field it carries. */
export function guardedInputFeatures(
  input: RunInputSnapshot | null | undefined,
): WorkerFeature[] {
  if (input == null) return [];
  return guardedEntries()
    .filter(([key]) => input[key] !== undefined)
    .map(([, feature]) => feature);
}

/** The input without the guarded fields whose feature `keep` refuses. */
export function withoutGuardedFields(
  input: RunInputSnapshot,
  keep: (feature: WorkerFeature) => boolean,
): RunInputSnapshot {
  const dropped = guardedEntries().filter(
    ([key, feature]) => input[key] !== undefined && !keep(feature),
  );
  if (dropped.length === 0) return input;
  const out: Record<string, unknown> = { ...input };
  for (const [key] of dropped) Reflect.deleteProperty(out, key);
  return out as unknown as RunInputSnapshot;
}

/**
 * The input as a claiming worker reads it: each guarded field only for a run that requires its feature, so a run
 * relaxed off it reaches an older worker; and never a job's task parts (BGUI-10), which are its brief's, the worker
 * running it reading `query`, nor the thread Node posts the run's end to (D-SLACK-ASK), nor what the
 * build's answer fields are made from (`hostBasis`).
 */
export function workerInput(
  run: Pick<HarnessRun, 'input' | 'requires'>,
): RunInputSnapshot | undefined {
  const input = run.input ?? undefined;
  if (input === undefined) return input;
  const { task, reply, hostBasis, ...rest } = input;
  const own =
    task === undefined && reply === undefined && hostBasis === undefined
      ? input
      : rest;
  const required = run.requires?.features ?? [];
  return withoutGuardedFields(own, (feature) => required.includes(feature));
}
