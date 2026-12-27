import { isRetryable } from '../../../libs/db/errors';
import {
  BadRequestError,
  ConflictError,
} from '../../../libs/errors/http.errors';
import type { JournalEvent } from '../domain/journal';
import {
  actionsIn,
  allowedOnCard,
  callsNeverMade,
  SCHEDULE_CREATED_EVENT,
  sentToSite,
  STARTED_ACTION_EVENTS,
  type StoredAnswer,
  type StoredStep,
  type ToldAction,
} from '../domain/started-actions';
import { spawnedChildren } from '../domain/turn-labels';
import type { JournalStore } from '../ports/journal-store';

const PAGE = 500;

/** What is asked about the run an answer names. */
export interface ActionJournal<Tx> {
  /**
   * Whether the harness ran `runId` in this organisation. Only its own answers have such a run: every answer of the
   * chat loop names one too, the client's id or the AI backend's. The run's record is written with its admission and
   * stays when the session's journal is erased.
   */
  hasRun(orgId: string, runId: string, tx?: Tx): Promise<boolean>;
  /** Absent: the harness is not set up here, so what one of its runs did cannot be read. */
  readRun?: JournalStore<Tx>['readRun'];
}

/** The store's own transaction is run again for these: an answer in their place would end it instead. */
const runsAgain = (error: unknown): boolean =>
  isRetryable(error) ||
  (
    error as { hasErrorLabel?: (label: string) => boolean } | null | undefined
  )?.hasErrorLabel?.('TransientTransactionError') === true;

/** Whether a reply's transcript holds a tool call a person approved (`IMessagePart.approved`). */
export function ranApprovedCall(
  parts: StoredStep[] | undefined | null,
): boolean {
  return (parts ?? []).some(
    (part) =>
      (part.type === 'tool_call' && part.approved === true) ||
      ranApprovedCall(part.parts),
  );
}

/** Whether `runId`, or a run it handed work to, started an action. Throws when a journal cannot be read. */
async function runStartedAction<Tx>(
  readRun: JournalStore<Tx>['readRun'],
  orgId: string,
  runId: string,
  tx: Tx | undefined,
): Promise<boolean> {
  const eventsOf = async (
    run: string,
    types: readonly string[],
  ): Promise<JournalEvent[]> => {
    const events: JournalEvent[] = [];
    for (;;) {
      const after = events.at(-1)?.seq ?? 0;
      const page = await readRun(orgId, run, after, PAGE, {
        types,
        tx,
      });
      events.push(...page);
      if (page.length < PAGE) return events;
    }
  };
  const runs = new Set([runId]);
  for (const run of runs) {
    const events = await eventsOf(run, STARTED_ACTION_EVENTS);
    // Every run's journal begins with its admission: one without it is not the run's whole journal. An erased one
    // keeps its events without what they said.
    if (
      !events.some((event) => event.type === 'run.admitted') ||
      events.some((event) => event.erased === true)
    )
      throw new Error('The journal of the run is not there');
    if (
      events.some((event) => event.type === SCHEDULE_CREATED_EVENT) ||
      allowedOnCard(events) ||
      sentToSite(events)
    )
      return true;
    const actions = actionsIn(events);
    if (actions.length > 0) {
      const neverMade = callsNeverMade(await eventsOf(run, ['tool.outcome']));
      if (actions.some((call) => !neverMade.has(call))) return true;
    }
    for (const child of spawnedChildren(events, run)) runs.add(child);
  }
  return false;
}

/**
 * Refuses to generate an answer again that already carried out an action: the new run could carry it out a second time,
 * and the answer that tells of the first would be gone. Both ways in ask here before they touch the stored answer. By
 * the answer's own steps, by failed tries since that left it in place, by what a copy was told, and for an answer
 * the harness wrote by its run's journal, which also speaks for answers stored before their steps said it. A journal of such a run that is erased, gone or cannot be read refuses too.
 * The other answers of a comparison to the same question count as this one does.
 */
export async function refuseRepeatedAction<Tx>(
  journal: ActionJournal<Tx> | undefined,
  orgId: string,
  answer: StoredAnswer,
  tx?: Tx,
): Promise<void> {
  const told = answer.metadata?.ranAction;
  let repeats =
    answer.actedSince === true ||
    told === 'yes' ||
    ranApprovedCall(answer.parts);
  const runId = answer.runId ?? '';
  if (!repeats && (runId !== '' || told === 'unknown')) {
    try {
      if (told === 'unknown') throw new Error('Nobody could say at its copy');
      if (journal === undefined) throw new Error('No run can be asked for');
      if (await journal.hasRun(orgId, runId, tx)) {
        if (journal.readRun === undefined)
          throw new Error('No journal is bound');
        repeats = await runStartedAction(journal.readRun, orgId, runId, tx);
      }
    } catch (cause) {
      if (runsAgain(cause)) throw cause;
      // A 4xx keeps its words on both ways in. The journal may never come back, so they also name the other way.
      throw Object.assign(
        new ConflictError(
          "We couldn't check whether this reply ran an action, so it wasn't regenerated. Try again later, or ask again instead.",
        ),
        { cause },
      );
    }
  }
  if (repeats) {
    throw new BadRequestError(
      'This reply ran an action. Regenerating it could run that action again, so ask again instead.',
    );
  }
  for (const other of answer.compared ?? [])
    await refuseRepeatedAction(journal, orgId, other, tx);
  if (answer.comparing === true) {
    throw new ConflictError(
      'The other answer is still being answered. Wait for it to finish, or stop it, then try again.',
    );
  }
}

/**
 * What the copy of `answer` in another chat has to tell (`withToldAction`), asked in the chat it leaves: undefined when
 * it ran no action.
 */
export async function actionToldToCopy<Tx>(
  journal: ActionJournal<Tx> | undefined,
  orgId: string,
  answer: StoredAnswer,
  tx?: Tx,
): Promise<ToldAction | undefined> {
  try {
    await refuseRepeatedAction(journal, orgId, answer, tx);
    return undefined;
  } catch (error) {
    if (error instanceof BadRequestError) return 'yes';
    if (error instanceof ConflictError) return 'unknown';
    throw error;
  }
}
