import {
  classifyChosenRecordIds,
  type ChosenRecordIdsSource,
  type ChosenRecordsOutcome,
  type ChosenRecordsScope,
} from '../domain/chosen-records';
import { harnessLogMeta, HarnessLogger } from './harness-log';

/** Milliseconds the configured source may take; running past it is a failure, as an error is. */
export const CHOSEN_RECORDS_TIMEOUT_MS = 5_000;

/**
 * The records chosen for a conversation as a spec pins them, read from the configured source for the verified scope.
 * `none`: no source, or a source that answers none. `unavailable`: the source threw or answered something the
 * contract would refuse, or did not answer within `timeoutMs`; a spec is then pinned with no set and a marker saying
 * so, never with part of a set and never as if nothing had been chosen. A failure is logged with the org and conversation only, never with ids.
 */
export async function readChosenRecords(
  source: ChosenRecordIdsSource | null | undefined,
  scope: ChosenRecordsScope,
  logger: HarnessLogger,
  event: string,
  timeoutMs: number = CHOSEN_RECORDS_TIMEOUT_MS,
): Promise<ChosenRecordsOutcome> {
  if (source === null || source === undefined) return { kind: 'none' };
  let outcome: ChosenRecordsOutcome;
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    const timedOut = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        reject(new Error('chosen records source timed out'));
      }, timeoutMs);
    });
    outcome = classifyChosenRecordIds(
      await Promise.race([source(scope), timedOut]),
    );
  } catch {
    outcome = { kind: 'unavailable' };
  } finally {
    clearTimeout(timer);
  }
  if (outcome.kind === 'unavailable') {
    logger.warn(
      event,
      harnessLogMeta(event, {
        orgId: scope.orgId,
        sessionId: scope.sessionId,
        reason: 'chosen_records_unavailable',
      }),
    );
  }
  return outcome;
}
