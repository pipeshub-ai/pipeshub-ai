import type { HarnessRun } from '../domain/execution';
import type { RunAdmissionStore } from '../domain/admission';

/**
 * Bound by the conversation module (`AGENT_HARNESS_ADMITTED_HISTORY_CHECK`): after a run is admitted, the records its
 * conversation's rows name whose redaction is unfinished, or finished since `sinceMs`, are redacted again everywhere,
 * so the history the run was given (read before the redaction cleared the rows) loses their text. Raises when it cannot.
 */
export type AdmittedHistoryCheck = (admitted: {
  orgId: string;
  sessionId: string;
  runId: string;
  sinceMs: number;
}) => Promise<void>;

/**
 * How far a new run's `notBefore` is put out while its admitted-history check runs: far enough that it never lapses on
 * time. Only a passed check releases it (`releaseClaimHold`), here or in `recheckHeldRuns`.
 */
export const ADMITTED_HISTORY_CHECK_HOLD_MS = 100 * 365 * 24 * 3_600_000;
/** A `notBefore` this far past the run's admission is a hold, never a real wait (a yield, a schedule). */
export const HELD_FOR_CHECK_MIN_MS = ADMITTED_HISTORY_CHECK_HOLD_MS / 2;
/** How long a held run is left to the Node that admitted it before the sweep checks it. */
export const HELD_RUN_RECHECK_AFTER_MS = 60_000;
/**
 * How long after admission a held run whose check keeps failing is cancelled by the sweep: past any record redaction
 * the admitting Node can still be running for it (a failing check meanwhile leaves the run held, and is tried again).
 */
export const HELD_RUN_CANCEL_AFTER_MS = 30 * 60_000;

/**
 * The admission store, with every new run of a conversation checked once its admission committed (`AdmittedHistoryCheck`):
 * a run admitted while a record delete ran can be given the record's text in its history after the redaction found the
 * conversation's runs. A check that fails cancels the run (`cancel`) and raises: the run never starts with that history.
 */
export function withAdmittedHistoryCheck<S extends RunAdmissionStore>(
  store: S,
  check: () => AdmittedHistoryCheck | undefined,
  cancel: (run: HarnessRun) => Promise<void>,
  now: () => number = Date.now,
): S {
  const admit: RunAdmissionStore['admit'] = async (command, at) => {
    const sinceMs = now();
    const checker = check();
    // No worker claims the run, by dispatch or by polling, until its check passed: a claim reads the history the
    // check may still have to rewrite. A Node that dies before the release leaves the run held: `recheckHeldRuns`.
    const hold =
      checker !== undefined && store.releaseClaimHold !== undefined
        ? ADMITTED_HISTORY_CHECK_HOLD_MS
        : undefined;
    const result = await store.admit(
      hold !== undefined ? { ...command, claimHoldMs: hold } : command,
      at,
    );
    // Only a new root run takes the hold. A steering message (`queued`) or a queued next turn (`nextRun`) returns another
    // admission's run, whose hold only that admission's check (or the sweep) may release.
    if (
      checker === undefined ||
      !result.created ||
      result.queued !== undefined ||
      result.nextRun !== undefined
    )
      return result;
    const release = async (): Promise<void> => {
      if (hold !== undefined) await store.releaseClaimHold?.(result.run);
    };
    try {
      await checker({
        orgId: result.run.orgId,
        sessionId: result.sessionId,
        runId: result.run.runId,
        sinceMs,
      });
    } catch (error) {
      // Fail closed: a run whose history may hold a deleted record's text does not run; the caller sees the failure.
      await cancel(result.run).catch(() => undefined);
      throw error;
    }
    await release();
    return result;
  };
  return new Proxy(store, {
    get(target, prop) {
      if (prop === 'admit') return admit;
      const value: unknown = Reflect.get(target, prop, target);
      // Methods run on the store itself (its private fields); its constructor stays itself.
      return typeof value === 'function' && prop !== 'constructor'
        ? (value as (...args: unknown[]) => unknown).bind(target)
        : value;
    },
  });
}

/**
 * The sweep of runs still held for their admitted-history check `HELD_RUN_RECHECK_AFTER_MS` after admission: the Node
 * that admitted them died, or its release failed. Each is checked as at admission, then released, or cancelled when
 * the check fails (fail closed). Both are guarded by the run's admission revision, so the admitting Node finishing
 * meanwhile settles it once. How many runs it settled. A run whose cancel fails stays held for the next sweep.
 */
export async function recheckHeldRuns(
  heldRuns: (
    minHoldMs: number,
    ageMs: number,
    limit: number,
  ) => Promise<HarnessRun[]>,
  store: Pick<RunAdmissionStore, 'releaseClaimHold'>,
  check: AdmittedHistoryCheck | undefined,
  cancel: (run: HarnessRun) => Promise<void>,
  limit: number,
  now: () => number = Date.now,
): Promise<number> {
  const release = store.releaseClaimHold?.bind(store);
  // No check bound yet (start-up): the holds stay for a later sweep, never released unchecked.
  if (release === undefined || check === undefined) return 0;
  let settled = 0;
  let failure: Error | undefined;
  for (const run of await heldRuns(
    HELD_FOR_CHECK_MIN_MS,
    HELD_RUN_RECHECK_AFTER_MS,
    limit,
  )) {
    try {
      try {
        await check({
          orgId: run.orgId,
          sessionId: run.sessionId,
          runId: run.runId,
          sinceMs: run.createdAt,
        });
      } catch {
        // Held and tried again by the next sweep, until no redaction the admitting Node runs can still be running;
        // then cancelled (fail closed). Both are guarded by the admission revision, which a release moves past.
        if (now() - run.createdAt >= HELD_RUN_CANCEL_AFTER_MS) {
          await cancel(run);
          settled += 1;
        }
        continue;
      }
      if (await release(run)) settled += 1;
    } catch (error) {
      // One run's failed release or cancel never holds back the others; the sweep reports it after them.
      failure ??= error instanceof Error ? error : new Error(String(error));
    }
  }
  if (failure !== undefined) throw failure;
  return settled;
}
