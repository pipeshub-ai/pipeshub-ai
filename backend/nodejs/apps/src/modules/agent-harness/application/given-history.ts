import { TERMINAL_RUN_STATUSES, type HarnessRun } from '../domain/execution';
import { pinnedByHost } from '../domain/admission';
import type { HistoryTurnEntry, RunAudience } from '../domain/session-audience';
import type { SenderHistoryCheck } from './sender-history';

/** A run and what its model was given of the chat before it. */
export interface GivenHistory {
  run: HarnessRun;
  /** The turns in place of the session's own, for a run that was given those (`historyWithheld`). */
  turns: readonly HistoryTurnEntry[];
  audience?: Pick<RunAudience, 'visibleRuns'> | null;
}

/** `unknown`: the check could not answer, which says nothing against the run. */
export type GivenHistoryVerdict = 'same' | 'changed' | 'unknown';

const wordsOf = (turn: Record<string, unknown>): string =>
  JSON.stringify([turn['role'], turn['content']]);

/**
 * Whether everything a run was given of its chat's earlier turns may still be told to the person it runs for: asked
 * again for a run that goes on after a wait, whose model reads those turns again. Only something it was given and may
 * not be told any more counts: access that got wider, or a message written since, changes nothing. A run whose host
 * chose its turns is the same, and so is a child: its caller asks about the run that started it.
 */
export const checkGivenHistory = async (
  check: SenderHistoryCheck | undefined,
  { run, turns, audience }: GivenHistory,
): Promise<GivenHistoryVerdict> => {
  if (
    check === undefined ||
    run.parent !== undefined ||
    pinnedByHost(run) ||
    TERMINAL_RUN_STATUSES.has(run.status)
  )
    return 'same';
  let now: Awaited<ReturnType<SenderHistoryCheck>>;
  try {
    now = await check({
      orgId: run.orgId,
      actorId: run.actorId,
      sessionId: run.sessionId,
      ...(run.agentKey !== undefined && run.agentKey !== ''
        ? { agentKey: run.agentKey }
        : {}),
    });
  } catch {
    return 'unknown';
  }
  // Its chat is gone.
  if (now === null) return 'changed';
  if (isStillTold(now, run, turns, audience?.visibleRuns ?? [])) return 'same';
  return now.unchecked === true ? 'unknown' : 'changed';
};

const isStillTold = (
  now: NonNullable<Awaited<ReturnType<SenderHistoryCheck>>>,
  run: HarnessRun,
  turns: readonly HistoryTurnEntry[],
  visibleRuns: readonly string[],
): boolean => {
  if (run.historyWithheld === true) {
    if (now.withheld === undefined) return true;
    const told = new Set(now.withheld.turns.map(wordsOf));
    // An answer left out was given as an empty turn, which told it nothing: it may be shown again by now.
    return turns.every(
      (turn) => turn['content'] === '' || told.has(wordsOf(turn)),
    );
  }
  if (now.withheld !== undefined) return false;
  const shown = new Set(now.shownRuns ?? []);
  return visibleRuns.every((runId) => shown.has(runId));
};
