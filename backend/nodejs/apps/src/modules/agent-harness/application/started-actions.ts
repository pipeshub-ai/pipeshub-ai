import {
  BadRequestError,
  ConflictError,
} from '../../../libs/errors/http.errors';
import type { IMessagePart } from '../../enterprise_search/types/conversation.interfaces';
import type { JournalEvent } from '../domain/journal';
import {
  actionsIn,
  allowedOnCard,
  callsNeverMade,
  SCHEDULE_CREATED_EVENT,
  sentToSite,
  STARTED_ACTION_EVENTS,
  type StoredAnswer,
} from '../domain/started-actions';
import { spawnedChildren } from '../domain/turn-labels';
import type { JournalStore } from '../ports/journal-store';

const PAGE = 500;

export type ActionJournal<Tx> = Pick<JournalStore<Tx>, 'readRun'>;

/** Whether a reply's transcript holds a tool call a person approved (`IMessagePart.approved`). */
export function ranApprovedCall(
  parts: IMessagePart[] | undefined | null,
): boolean {
  return (parts ?? []).some(
    (part) =>
      (part.type === 'tool_call' && part.approved === true) ||
      ranApprovedCall(part.parts),
  );
}

/** Whether `runId`, or a run it handed work to, started an action. Throws when a journal cannot be read. */
async function runStartedAction<Tx>(
  journal: ActionJournal<Tx>,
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
      const page = await journal.readRun(orgId, run, after, PAGE, {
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
 * the answer's own steps, and for a run's answer by the run's journal, which also speaks for answers stored before
 * their steps said it. A journal that cannot be read refuses too.
 */
export async function refuseRepeatedAction<Tx>(
  journal: ActionJournal<Tx> | undefined,
  orgId: string,
  answer: StoredAnswer,
  tx?: Tx,
): Promise<void> {
  let repeats = ranApprovedCall(answer.parts);
  const runId = answer.runId ?? '';
  if (!repeats && runId !== '') {
    try {
      if (journal === undefined) throw new Error('No journal is bound');
      repeats = await runStartedAction(journal, orgId, runId, tx);
    } catch (cause) {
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
}
