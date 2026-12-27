import { randomBytes } from 'crypto';
import {
  detachedInterval,
  makeOrgContext,
  runWithOrgContext,
} from '../context/orgContext';
import { getActivityRepository } from '../repositories/activity';
import type { ActivityRepository } from '../repositories/activity/types';
import { getOrgEraseRepository } from '../repositories/org-erase';
import { getIdentityPort } from '../repositories/identity';
import type { IdentityPort } from '../repositories/identity/types';
import { getUserRepository } from '../repositories/user';
import type { UserRepository } from '../repositories/user/types';
import { Logger } from '../services/logger.service';
import { refreshTokenLifetimeMs } from './createJwt';
import { ensureSessionClock, sessionNow } from './session-clock';
import {
  MEMBERSHIP_ENDED,
  ORG_REMOVED,
  REPLAY_RUNNING_STALE_MS,
  markReplayDone,
  markReplayOff,
  markReplayRunning,
  restoreReplayState,
  orgSessionEndedKey,
  replaySessionEnd,
  sessionEndStoreReady,
  setHeldRecordGuard,
  setSessionEndRetriesStopped,
  sessionEndedKey,
  sweepErasedOrgRecords,
  strandedCount,
  unsettledCount,
  refreshReplayRunning,
} from './session-ended-marker';

/**
 * Rewrites the session-end records (see session-ended-marker.ts) from the rows that hold them, once when the process starts: the
 * session-ending activities, the members that were removed and the organisations that were removed, for rows newer than a window.
 * A record that was held in memory when an earlier process stopped is thereby written again. The write is the one a live event
 * uses, so a record never moves back and a write that fails is held and tried again.
 *
 * Each organisation's rows are read in that organisation's own unit, and every key is built from the organisation that unit runs as.
 */

const HOUR_MS = 3_600_000;
const MIN_WINDOW_HOURS = 1;
const MAX_WINDOW_HOURS = 2160;
const PAGE = 500;
const WRITE_CHUNK = 50;
/** Held records past which a pass stops and is tried again later, so the held map stays small. */
const MAX_HELD = 5_000;
/** Waits before the pass is tried again when the clock, the store or a read was not available. */
const RETRY_DELAYS_MS = [5_000, 15_000, 45_000, 120_000, 300_000];
const ID = /^[0-9a-f]{24}$/;
/** The longest the start-up waits to write the `running` state before it listens. */
const ANNOUNCE_TIMEOUT_MS = 2_000;
/** How often a store that is not ready is looked at again, and for how long (the longest outage the rewrite waits out). */
const STORE_POLL_MS = 1_000;
const STORE_WAIT_MS = 600_000;
/** How often a `running` written after the pass began is looked at again. */
const RECHECK_MS = 10_000;

/** How often a running pass renews its `running` (well inside the bound after which one is taken as abandoned). */
const REFRESH_MS = 5 * 60_000;

/**
 * The window in milliseconds; 0 means no replay. `SESSION_END_REPLAY_HOURS` (whole hours, 0 to switch off, otherwise kept between 1
 * and 2160) when it is set to a number, else the refresh-token lifetime (`REFRESH_TOKEN_EXPIRY`), kept between the same bounds.
 */
export function replayWindowMs(
  env: NodeJS.ProcessEnv = process.env,
  lifetimeMs: () => number = refreshTokenLifetimeMs,
): number {
  const clamp = (hours: number): number =>
    Math.min(MAX_WINDOW_HOURS, Math.max(MIN_WINDOW_HOURS, hours)) * HOUR_MS;
  const raw = env.SESSION_END_REPLAY_HOURS?.trim();
  if (raw !== undefined && /^\d+$/.test(raw)) {
    const hours = Number(raw);
    return hours === 0 ? 0 : clamp(hours);
  }
  return clamp(Math.ceil(lifetimeMs() / HOUR_MS));
}

export interface ReplayDeps {
  identity: Pick<IdentityPort, 'orgsForSessionEnds'>;
  activities: Pick<ActivityRepository, 'listSessionEndingPage'>;
  users: Pick<UserRepository, 'listRemovedSincePage'>;
  /** Whether a removed organisation has been erased by now (read again just before its record is written); absent: not asked. */
  erased?: (orgId: string) => Promise<boolean>;
}

export interface ReplayResult {
  /** False when something was not available (the store, a read, an organisation): the pass is worth running again. */
  complete: boolean;
  orgs: number;
  records: number;
}

const logger = (): Logger =>
  Logger.getInstance({ service: 'SessionEndReplay' });
const errorType = (e: unknown): string =>
  e instanceof Error ? e.name : typeof e;

async function writeAll(
  items: ReadonlyArray<{ key: string; at: number; type: string }>,
): Promise<boolean> {
  for (let i = 0; i < items.length; i += WRITE_CHUNK) {
    if (isStopped()) return false;
    await Promise.all(
      items
        .slice(i, i + WRITE_CHUNK)
        .map((r) => replaySessionEnd(r.key, r.at, r.type)),
    );
    if (strandedCount() > MAX_HELD) return false;
  }
  return true;
}

/** One organisation, as that organisation: answers whether every record was handed to the store. */
async function replayOrg(
  orgId: string,
  removedAt: Date | null,
  since: Date,
  deps: ReplayDeps,
  count: (n: number) => void,
): Promise<boolean> {
  if (removedAt !== null) {
    // An erase that ran since the list was read has removed this organisation's records: none is written back.
    if (deps.erased !== undefined && (await deps.erased(orgId))) return true;
    if (isStopped()) return false;
    // Everyone's sessions in a removed organisation ended with it.
    count(1);
    return writeAll([
      {
        key: orgSessionEndedKey(orgId),
        at: removedAt.getTime(),
        type: ORG_REMOVED,
      },
    ]);
  }
  for (let after: string | null = null; ;) {
    const page = await deps.activities.listSessionEndingPage(
      orgId,
      since,
      after,
      PAGE,
    );
    if (isStopped()) return false;
    const items = page.rows.flatMap((r) =>
      ID.test(r.userId) && r.createdAt instanceof Date
        ? [
            {
              key: sessionEndedKey(orgId, r.userId),
              at: r.createdAt.getTime(),
              type: r.activityType,
            },
          ]
        : [],
    );
    count(items.length);
    if (!(await writeAll(items)) || isStopped()) return false;
    if (page.next === null) break;
    after = page.next;
  }
  for (let after: string | null = null; ;) {
    const page = await deps.users.listRemovedSincePage(
      orgId,
      since,
      after,
      PAGE,
    );
    if (isStopped()) return false;
    const items = page.rows.flatMap((r) =>
      ID.test(r.id) && r.removedAt instanceof Date
        ? [
            {
              key: sessionEndedKey(orgId, r.id),
              at: r.removedAt.getTime(),
              type: MEMBERSHIP_ENDED,
            },
          ]
        : [],
    );
    count(items.length);
    if (!(await writeAll(items)) || isStopped()) return false;
    if (page.next === null) break;
    after = page.next;
  }
  return true;
}

/** Whether the erase of a removed organisation has completed, read now from the organisation's own record. */
export const erasedByNow = async (orgId: string): Promise<boolean> =>
  (await getOrgEraseRepository()?.getProgress(orgId, 'deleted'))?.erasedAt !==
  undefined;

/** The stores a pass reads when none are given. */
export const defaultReplayDeps = (): ReplayDeps => ({
  identity: getIdentityPort(),
  activities: getActivityRepository(),
  users: getUserRepository(),
  erased: erasedByNow,
});

/**
 * One try at clearing what an earlier process left of organisations whose erase has finished (see sweepErasedOrgRecords). Answers
 * whether every organisation was settled; a failure is logged.
 */
async function sweepErased(
  erased: (orgId: string) => Promise<boolean>,
): Promise<boolean> {
  try {
    const { removed, failed } = await sweepErasedOrgRecords(erased);
    if (removed > 0)
      logger().info('session_end_replay.erased_records_removed', {
        records: removed,
      });
    if (failed === 0) return true;
    logger().warn('session_end_replay.erased_sweep_incomplete', {
      orgs: failed,
    });
  } catch (error) {
    logger().warn('session_end_replay.erased_sweep_failed', {
      error_type: errorType(error),
    });
  }
  return false;
}

/** The clearing started by this process, which runs apart from the rewrite, and its run (a reset ends an older one). */
let sweeping: Promise<void> | undefined;
let sweepRun = 0;

/**
 * Starts the clearing once per process. It is tried again after each wait (the last one repeating) until every organisation is
 * settled, whether the rewrite has finished, is still running or is switched off.
 */
function startErasedSweep(
  erased: (orgId: string) => Promise<boolean>,
  delays: readonly number[],
): void {
  if (sweeping !== undefined) return;
  const run = ++sweepRun;
  sweeping = (async () => {
    for (let attempt = 0; !isStopped() && run === sweepRun; attempt++) {
      if (await sweepErased(erased)) return;
      const wait = delays[Math.min(attempt, delays.length - 1)];
      if (wait === undefined) return;
      await sleep(wait);
    }
  })();
}

/** Settles when this process's clearing has finished or given up (tests). */
export const erasedSweepSettled = (): Promise<void> =>
  sweeping ?? Promise.resolve();

/** One pass over every organisation. Never throws: what failed shows as `complete: false`. */
export async function replaySessionEnds(
  windowMs: number,
  deps: ReplayDeps = defaultReplayDeps(),
): Promise<ReplayResult> {
  const result: ReplayResult = { complete: false, orgs: 0, records: 0 };
  try {
    await ensureSessionClock();
    if (!(await sessionEndStoreReady())) return result;
    const since = new Date(sessionNow() - windowMs);
    const orgs = await deps.identity.orgsForSessionEnds(since);
    let complete = true;
    for (const org of orgs) {
      if (isStopped()) {
        complete = false;
        break;
      }
      if (!ID.test(org.orgId)) continue;
      result.orgs++;
      try {
        // Every read of this organisation runs as it, and its keys come from this id.
        const done = await runWithOrgContext(
          makeOrgContext({
            orgId: org.orgId,
            userId: null,
            kind: 'job',
            source: 'job:session-end-replay',
          }),
          () =>
            replayOrg(org.orgId, org.removedAt, since, deps, (n) => {
              result.records += n;
            }),
        );
        if (!done) {
          complete = false;
          break;
        }
      } catch (error) {
        complete = false;
        logger().error('session_end_replay.org_failed', {
          error_type: errorType(error),
        });
      }
    }
    result.complete = complete;
  } catch (error) {
    logger().error('session_end_replay.failed', {
      error_type: errorType(error),
    });
  }
  return result;
}

let started = false;
/** Names this process in the replay state. */
const instance = randomBytes(8).toString('hex');
/** The time this process's `running` was written (undefined until it is), and whether a `done` stands for a switched-off rewrite. */
let announced: {
  running?: number;
  offDone?: boolean;
  /** What this process wrote, and what was there before, so a start that fails can put the earlier state back. */
  ours?: { written: string; previous: unknown };
} = {};
/** The announcement under way, so a second one waits for it instead of racing it. */
let announcing: Promise<void> | undefined;

/** Lets a test start the replay again. */
export const resetSessionEndReplay = (): void => {
  started = false;
  stopped = false;
  setHeldRecordGuard();
  announced = {};
  announcing = undefined;
  sweeping = undefined;
  sweepRun++;
  setSessionEndRetriesStopped(false);
};

/** Set when the process is shutting down: every loop of the replay ends at its next step. */
let stopped = false;
/** Read through a function so a check after an await is not taken for a constant. */
const isStopped = (): boolean => stopped;
/** The timer that renews this process's `running` state while a pass lasts. */
let heartbeat: ReturnType<typeof setInterval> | undefined;
/** Waits in progress, so a stop can end them at once. */
const sleepers = new Set<{
  timer: ReturnType<typeof setTimeout>;
  resolve: () => void;
}>();

const sleep = (ms: number): Promise<void> =>
  new Promise<void>((resolve) => {
    if (isStopped()) {
      resolve();
      return;
    }
    const sleeper = {
      timer: setTimeout(() => {
        sleepers.delete(sleeper);
        resolve();
      }, ms),
      resolve,
    };
    sleeper.timer.unref();
    sleepers.add(sleeper);
  });

/**
 * Ends the replay for shutdown: its wait loops, the store poll, the renewal timer and the retry timer of held records are
 * cleared and nothing of it runs again in this process (records still held stay in memory, unwritten).
 */
export function stopSessionEndReplay(): void {
  stopped = true;
  setHeldRecordGuard();
  if (heartbeat !== undefined) clearInterval(heartbeat);
  heartbeat = undefined;
  for (const sleeper of [...sleepers]) {
    clearTimeout(sleeper.timer);
    sleepers.delete(sleeper);
    sleeper.resolve();
  }
  setSessionEndRetriesStopped(true);
}

/** Writes this process's state once the store can be written: `running`, or `done` when the rewrite is switched off. */
function writeAnnouncement(windowMs: number): Promise<void> {
  // One at a time: a later call waits for the one under way, then finds its result (a late `running` never lands over a `done`).
  const earlier = announcing;
  const run = (async (): Promise<void> => {
    if (earlier !== undefined) await earlier.catch(() => undefined);
    await announceOnce(windowMs);
  })();
  announcing = run;
  const clear = (): void => {
    if (announcing === run) announcing = undefined;
  };
  run.then(clear, clear);
  return run;
}

async function announceOnce(windowMs: number): Promise<void> {
  if (windowMs === 0) {
    if (announced.offDone === true) return;
    await ensureSessionClock();
    await markReplayOff(instance);
    announced.offDone = true;
    return;
  }
  if (announced.running !== undefined) return;
  const marked = await markReplayRunning(instance);
  announced.running = marked?.at ?? 0;
  if (marked !== undefined) {
    announced.ours = { written: marked.written, previous: marked.previous };
  }
}

/**
 * For a start that fails before the replay begins (the listener could not bind): puts back the state that was there before this
 * process announced, and only while the stored state is still exactly what this process wrote. Never throws.
 */
export async function withdrawSessionEndReplayAnnouncement(
  timeoutMs: number = ANNOUNCE_TIMEOUT_MS,
): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const bound = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, timeoutMs);
    timer.unref();
  });
  await Promise.race([withdrawOnce(), bound]);
  if (timer !== undefined) clearTimeout(timer);
}

async function withdrawOnce(): Promise<void> {
  try {
    if (announcing !== undefined) await announcing.catch(() => undefined);
    const ours = announced.ours;
    if (ours === undefined || typeof ours.previous !== 'string') return;
    await restoreReplayState(ours.written, ours.previous);
    announced = {};
  } catch (error) {
    logger().error('session_end_replay.withdraw_failed', {
      error_type: errorType(error),
    });
  }
}

/**
 * Called before the server listens: records that this process is rewriting (or, when switched off, that nothing is), so the
 * Python services stop reusing Node's cached answers until a pass has completed. Waits at most `timeoutMs`, never throws, and
 * leaves what it could not write to the background run.
 */
export async function announceSessionEndReplay(
  options: { windowMs?: number; timeoutMs?: number } = {},
): Promise<void> {
  try {
    const windowMs = options.windowMs ?? replayWindowMs();
    const attempt = (async (): Promise<void> => {
      if (await sessionEndStoreReady()) await writeAnnouncement(windowMs);
    })().catch((error: unknown) => {
      logger().error('session_end_replay.announce_failed', {
        error_type: errorType(error),
      });
    });
    let timer: ReturnType<typeof setTimeout> | undefined;
    const bound = new Promise<void>((resolve) => {
      timer = setTimeout(resolve, options.timeoutMs ?? ANNOUNCE_TIMEOUT_MS);
      timer.unref();
    });
    await Promise.race([attempt, bound]);
    if (timer !== undefined) clearTimeout(timer);
  } catch (error) {
    logger().error('session_end_replay.announce_failed', {
      error_type: errorType(error),
    });
  }
}

/** Waits, polling, until records can be written; false when `waitMs` passed first. */
async function waitForStore(pollMs: number, waitMs: number): Promise<boolean> {
  for (let waited = 0; ; waited += pollMs) {
    if (isStopped()) return false;
    if (await sessionEndStoreReady()) return true;
    if (waited >= waitMs) return false;
    await sleep(pollMs);
  }
}

/**
 * Writes `done` once nothing is held: a record whose write failed is kept in memory and tried again every few seconds, so
 * `done` waits for that to finish (a record only in this process's memory is not yet in the store). A `running` written after the
 * pass began is waited out too, until its own process finishes or it is old enough to be taken as abandoned. Answers whether
 * `done` is in place; false when the wait ran out.
 */
async function settleDone(
  passStart: number,
  options: { pollMs?: number; doneWaitMs?: number; recheckMs?: number },
): Promise<boolean> {
  const pollMs = options.pollMs ?? STORE_POLL_MS;
  const until =
    Date.now() + (options.doneWaitMs ?? REPLAY_RUNNING_STALE_MS + 60_000);
  for (;;) {
    if (isStopped()) return false;
    if (unsettledCount() === 0) {
      if ((await markReplayDone(instance, passStart)) !== 'later-running') {
        return true;
      }
      if (Date.now() >= until) return false;
      await sleep(options.recheckMs ?? RECHECK_MS);
    } else {
      if (Date.now() >= until) return false;
      await sleep(pollMs);
    }
  }
}

/**
 * Starts the replay once per process and returns at once; the returned promise settles when it is finished or has given up (it never
 * rejects). While the store cannot be written it polls about every second; a pass or a write that could not finish is run again
 * after a wait, up to the delays given. A completed pass records `done` (see markReplayDone).
 */
export function startSessionEndReplay(
  options: {
    windowMs?: number;
    deps?: ReplayDeps;
    delaysMs?: readonly number[];
    pollMs?: number;
    storeWaitMs?: number;
    doneWaitMs?: number;
    recheckMs?: number;
    refreshMs?: number;
  } = {},
): Promise<void> {
  if (started || isStopped()) return Promise.resolve();
  started = true;
  const run = async (): Promise<void> => {
    try {
      const windowMs = options.windowMs ?? replayWindowMs();
      if (windowMs !== 0) {
        const lifetimeMs = refreshTokenLifetimeMs();
        if (windowMs < lifetimeMs) {
          // A session can outlive the window: a record older than it is not written again.
          logger().warn(
            'session_end_replay.window_shorter_than_session_lifetime',
            {
              window_hours: Math.round(windowMs / HOUR_MS),
              lifetime_hours: Math.round(lifetimeMs / HOUR_MS),
            },
          );
        }
      }
      const delays = options.delaysMs ?? RETRY_DELAYS_MS;
      // Started first and on its own: neither the wait for the store nor the rewrite's own limits hold it up (stores given
      // without an erase check: nothing is asked, as in the pass).
      const erased = options.deps ? options.deps.erased : erasedByNow;
      if (erased !== undefined) startErasedSweep(erased, delays);
      if (windowMs !== 0) {
        // started detached: its ticks never carry the org of whatever started the process
        heartbeat = detachedInterval(() => {
          refreshReplayRunning(instance).catch((error: unknown) => {
            logger().error('session_end_replay.refresh_failed', {
              error_type: errorType(error),
            });
          });
        }, options.refreshMs ?? REFRESH_MS);
      }
      let passStart: number | undefined;
      let last: ReplayResult = { complete: false, orgs: 0, records: 0 };
      for (let attempt = 0; ; attempt++) {
        let finished = false;
        try {
          if (
            !(await waitForStore(
              options.pollMs ?? STORE_POLL_MS,
              options.storeWaitMs ?? STORE_WAIT_MS,
            ))
          ) {
            logger().error('session_end_replay.gave_up', last);
            return;
          }
          await writeAnnouncement(windowMs);
          if (windowMs === 0) return;
          if (passStart === undefined) {
            await ensureSessionClock();
            const began = sessionNow();
            last = await replaySessionEnds(windowMs, options.deps);
            // kept only when the pass completed, so a pass run again takes a new start
            if (last.complete) passStart = began;
          }
          if (passStart !== undefined) {
            finished = await settleDone(passStart, options);
          }
        } catch (error) {
          logger().error('session_end_replay.failed', {
            error_type: errorType(error),
          });
        }
        if (finished) {
          logger().info('session_end_replay.done', {
            orgs: last.orgs,
            records: last.records,
          });
          return;
        }
        if (isStopped()) return;
        const wait = delays[attempt];
        if (wait === undefined) {
          logger().error('session_end_replay.gave_up', {
            orgs: last.orgs,
            records: last.records,
          });
          return;
        }
        await sleep(wait);
      }
    } catch (error) {
      logger().error('session_end_replay.failed', {
        error_type: errorType(error),
      });
    }
  };
  return run().finally(() => {
    if (heartbeat !== undefined) clearInterval(heartbeat);
    heartbeat = undefined;
  });
}
