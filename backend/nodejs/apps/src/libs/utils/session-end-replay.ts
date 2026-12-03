import { makeOrgContext, runWithOrgContext } from '../context/orgContext';
import { getActivityRepository } from '../repositories/activity';
import type { ActivityRepository } from '../repositories/activity/types';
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
  orgSessionEndedKey,
  replaySessionEnd,
  sessionEndStoreReady,
  sessionEndedKey,
  strandedCount,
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
    if (!(await writeAll(items))) return false;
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
    if (!(await writeAll(items))) return false;
    if (page.next === null) break;
    after = page.next;
  }
  return true;
}

/** One pass over every organisation. Never throws: what failed shows as `complete: false`. */
export async function replaySessionEnds(
  windowMs: number,
  deps: ReplayDeps = {
    identity: getIdentityPort(),
    activities: getActivityRepository(),
    users: getUserRepository(),
  },
): Promise<ReplayResult> {
  const result: ReplayResult = { complete: false, orgs: 0, records: 0 };
  try {
    await ensureSessionClock();
    if (!(await sessionEndStoreReady())) return result;
    const since = new Date(sessionNow() - windowMs);
    const orgs = await deps.identity.orgsForSessionEnds(since);
    let complete = true;
    for (const org of orgs) {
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

/** Lets a test start the replay again. */
export const resetSessionEndReplay = (): void => {
  started = false;
};

/**
 * Starts the replay once per process and returns at once; the returned promise settles when it is finished or has given up (it never
 * rejects). A pass that could not finish is run again after a wait, up to the delays given.
 */
export function startSessionEndReplay(
  options: {
    windowMs?: number;
    deps?: ReplayDeps;
    delaysMs?: readonly number[];
  } = {},
): Promise<void> {
  if (started) return Promise.resolve();
  started = true;
  const run = async (): Promise<void> => {
    try {
      const windowMs = options.windowMs ?? replayWindowMs();
      if (windowMs === 0) return;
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
      const delays = options.delaysMs ?? RETRY_DELAYS_MS;
      for (let attempt = 0; ; attempt++) {
        const r = await replaySessionEnds(windowMs, options.deps);
        if (r.complete) {
          logger().info('session_end_replay.done', {
            orgs: r.orgs,
            records: r.records,
          });
          return;
        }
        const wait = delays[attempt];
        if (wait === undefined) {
          logger().error('session_end_replay.gave_up', {
            orgs: r.orgs,
            records: r.records,
          });
          return;
        }
        await new Promise<void>((resolve) => {
          setTimeout(resolve, wait).unref();
        });
      }
    } catch (error) {
      logger().error('session_end_replay.failed', {
        error_type: errorType(error),
      });
    }
  };
  return run();
}
