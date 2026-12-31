import type { KeyValueStoreService } from '../services/keyValueStore.service';
import { Logger } from '../services/logger.service';
import { ensureSessionClock, sessionEndNow, sessionNow } from './session-clock';
import {
  SESSION_INVALIDATING_ACTIVITIES,
  userActivitiesType,
} from './userActivities.utils';

/**
 * Where an account's session ends are recorded for the Python services: `<prefix><orgId>/<userId>` holds
 * `{"at": <epoch ms>, "type": "<what ended it>"}` as plain text (the Python stores read this prefix unencrypted), and
 * `<prefix><orgId>/_org` the same for a whole organisation (it was removed). `at` is the latest such time, never an
 * earlier one: a write that carries an older time than the one stored leaves it alone.
 *
 * A session ends when this time is at or after its start (`sst`), so the Python services refuse a token the moment
 * anything ended its session, whatever that was and whatever came after it. The types are the ones that end sessions
 * here (sign-out, password change, role change, lock, deletion, restore, deactivation), and a membership or an
 * organisation that was removed.
 */
export const SESSION_ENDED_PREFIX = '/services/platform/sessionEnded/';

export const sessionEndedKey = (orgId: string, userId: string): string =>
  `${SESSION_ENDED_PREFIX}${orgId}/${userId}`;

export const orgSessionEndedKey = (orgId: string): string =>
  `${SESSION_ENDED_PREFIX}${orgId}/_org`;

export const MEMBERSHIP_ENDED = 'MEMBERSHIP ENDED';
export const ORG_REMOVED = 'ORG REMOVED';

/**
 * Writes `value` only if the key still holds `expected` (null: no key), and answers whether it did. A writer that
 * answers nothing is taken to have written.
 */
export type SessionEndedWriter = (
  key: string,
  value: string,
  expected: string | null,
) => // eslint-disable-next-line @typescript-eslint/no-invalid-void-type -- a writer that answers nothing counts as having written
Promise<boolean | void>;
export type SessionEndedReader = (key: string) => Promise<unknown>;
export type SessionEndedRemover = (key: string) => Promise<void>;
export type SessionEndedLister = (directory: string) => Promise<string[]>;

let writer: SessionEndedWriter | undefined;
let reader: SessionEndedReader | undefined;
let remover: SessionEndedRemover | undefined;
let lister: SessionEndedLister | undefined;

/** Replaces how the marker is written (tests); no argument restores the key-value store. */
export const setSessionEndedWriter = (w?: SessionEndedWriter): void => {
  writer = w;
};

/** Replaces how the stored marker is read before a write (tests); no argument restores the key-value store. */
export const setSessionEndedReader = (r?: SessionEndedReader): void => {
  reader = r;
};

/** Replaces how a marker is removed (tests); no argument restores the key-value store. */
export const setSessionEndedRemover = (r?: SessionEndedRemover): void => {
  remover = r;
};

/** Replaces how the markers under a directory are listed (tests); no argument restores the key-value store. */
export const setSessionEndedLister = (l?: SessionEndedLister): void => {
  lister = l;
};

async function connectedStore(): Promise<KeyValueStoreService> {
  // Loaded when first needed: this module is reached from the activity schema, which loads very early.
  const { KeyValueStoreService } =
    await import('../services/keyValueStore.service');
  const { loadConfigurationManagerConfig } =
    await import('../../modules/configuration_manager/config/config');
  const store = KeyValueStoreService.getInstance(
    loadConfigurationManagerConfig(),
  );
  // Connected at start-up by the auth container; never connect (and retry) from a sign-out.
  if (!store.isConnected()) {
    throw new Error('the key-value store is not connected');
  }
  return store;
}

const defaultWriter: SessionEndedWriter = async (key, value, expected) => {
  // secret-writes: not a configuration key (a session-end time, plain text by the key registry, never a secret)
  return (await connectedStore()).compareAndSet<string>(key, expected, value);
};

const defaultReader: SessionEndedReader = async (key) =>
  (await connectedStore()).get<unknown>(key);

const defaultRemover: SessionEndedRemover = async (key) =>
  (await connectedStore()).delete(key);

const defaultLister: SessionEndedLister = async (directory) =>
  (await connectedStore()).listKeysInDirectory(directory);

/** The time in a stored marker (a record, a JSON text or a bare number), or 0 when there is none. */
export function markerTime(stored: unknown): number {
  let value = stored;
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value);
    } catch {
      return 0;
    }
  }
  if (value !== null && typeof value === 'object') {
    value = (value as { at?: unknown }).at;
  }
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

const MAX_ATTEMPTS = 8;

/** Waits before trying a failed write again: the store may be back a moment later. */
const RETRY_DELAYS_MS = [100, 500];

/** How often records that could not be written are tried again, until each is written. */
const STRANDED_RETRY_MS = 2_000;

/** Records whose write failed every try, by key (the latest end per key), waiting to be written. */
const stranded = new Map<string, { at: number; type: string }>();
let strandedTimer: ReturnType<typeof setTimeout> | undefined;

/**
 * Records a retry wrote whose organisation could not be asked about again (or not cleared) after the write, by
 * organisation: asked about again on the next pass, and removed then if the organisation has been erased.
 */
const unswept = new Map<string, Set<string>>();

/** Writes under way (including their waits between tries): a record is not in the store until its write has finished. */
let pending = 0;

async function record(key: string, at: number, type: string): Promise<void> {
  pending++;
  try {
    await recordWithRetries(key, at, type);
  } finally {
    pending--;
  }
}

async function recordWithRetries(
  key: string,
  at: number,
  type: string,
): Promise<void> {
  for (let retry = 0; ; retry++) {
    const error = await recordOnce(key, at, type);
    if (error === undefined) return;
    if (retry >= RETRY_DELAYS_MS.length) {
      // Kept and tried again in the background until written, so the record is in place once the store is back.
      Logger.getInstance({ service: 'SessionEndedMarker' }).error(
        'session_ended_marker.write_failed',
        { error_type: error instanceof Error ? error.name : typeof error },
      );
      strand(key, at, type);
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, RETRY_DELAYS_MS[retry]));
  }
}

function strand(key: string, at: number, type: string): void {
  const held = stranded.get(key);
  if (held === undefined || held.at < at) stranded.set(key, { at, type });
  scheduleRetry();
}

/** Set at shutdown: held records stay in memory and no timer is armed for them. */
let retriesStopped = false;

/** Stops (or allows again) the background retry of held records; stopping clears its timer. */
export function setSessionEndRetriesStopped(stop: boolean): void {
  retriesStopped = stop;
  if (stop && strandedTimer !== undefined) clearTimeout(strandedTimer);
  if (stop) strandedTimer = undefined;
}

function scheduleRetry(): void {
  if (retriesStopped) return;
  if (strandedTimer === undefined) {
    strandedTimer = setTimeout(() => {
      strandedTimer = undefined;
      void retryStrandedSessionEnds();
    }, STRANDED_RETRY_MS);
    strandedTimer.unref();
  }
}

/** Drops every waiting record and its timer (tests). */
export function clearStrandedSessionEnds(): void {
  stranded.clear();
  unswept.clear();
  heldGuard = undefined;
  if (strandedTimer !== undefined) clearTimeout(strandedTimer);
  strandedTimer = undefined;
}

/** Asks whether an organisation has been erased (its held records are then dropped, not written). Unset: not asked. */
let heldGuard: ((orgId: string) => Promise<boolean>) | undefined;

/** Sets (or, with no argument, clears) how a retry of a held record learns that its organisation has been erased. */
export const setHeldRecordGuard = (
  guard?: (orgId: string) => Promise<boolean>,
): void => {
  heldGuard = guard;
};

/** The organisation a key of this module belongs to (undefined for any other key). */
const orgOfKey = (key: string): string | undefined =>
  key.startsWith(SESSION_ENDED_PREFIX)
    ? /^[0-9a-f]{24}(?=\/)/.exec(key.slice(SESSION_ENDED_PREFIX.length))?.[0]
    : undefined;

/** Tries every waiting record once; those that fail again stay waiting. Answers how many are still waiting. */
export async function retryStrandedSessionEnds(): Promise<number> {
  // A record stays in the map until its write has succeeded, so it is counted as held for the whole retry.
  const waiting = [...stranded.entries()];
  // one question per organisation in a pass, however many of its records are held
  const asked = new Map<string, Promise<boolean>>();
  // the guard of the whole pass, read once: a stop during the pass does not leave its later records unchecked
  const guard = heldGuard;
  // the keys each organisation had written in this pass, asked about again once the pass has written them
  const written = new Map<string, string[]>();
  for (const [key, { at, type }] of waiting) {
    const org = orgOfKey(key);
    if (guard !== undefined && org !== undefined) {
      let erased: boolean;
      try {
        let answer = asked.get(org);
        if (answer === undefined) {
          answer = guard(org);
          asked.set(org, answer);
        }
        erased = await answer;
      } catch {
        continue; // not known: nothing is written, and the record stays held
      }
      if (erased) {
        // the organisation is gone: its record is dropped, not written back
        if (stranded.get(key)?.at === at) stranded.delete(key);
        continue;
      }
    }
    if ((await recordOnce(key, at, type)) !== undefined) continue;
    // a later time held meanwhile stays
    if (stranded.get(key)?.at === at) stranded.delete(key);
    if (guard !== undefined && org !== undefined) {
      const keys = written.get(org) ?? [];
      keys.push(key);
      written.set(org, keys);
    }
  }
  if (guard !== undefined) {
    // and those an earlier pass could not settle
    for (const [org, keys] of unswept) {
      const all = written.get(org) ?? [];
      for (const key of keys) if (!all.includes(key)) all.push(key);
      written.set(org, all);
    }
    unswept.clear();
    for (const [org, keys] of written)
      await removeIfErasedSince(guard, org, keys);
  }
  if (stranded.size > 0 || unswept.size > 0) scheduleRetry();
  return stranded.size;
}

/**
 * Asked again, not from the pass's answer: an erase that finished while these records were written has already swept its
 * organisation's records (`OrgEraser`), so the records just written are removed here.
 */
async function removeIfErasedSince(
  guard: (orgId: string) => Promise<boolean>,
  org: string,
  keys: string[],
): Promise<void> {
  try {
    if (!(await guard(org))) return;
    for (const key of keys) await (remover ?? defaultRemover)(key);
  } catch (error) {
    // kept, and asked about again on the next pass
    const held = unswept.get(org) ?? new Set<string>();
    for (const key of keys) held.add(key);
    unswept.set(org, held);
    Logger.getInstance({ service: 'SessionEndedMarker' }).warn(
      'session_ended_marker.erase_recheck_failed',
      { error_type: error instanceof Error ? error.name : typeof error },
    );
  }
}

/** One try at the write; answers the failure instead of throwing it. */
async function recordOnce(
  key: string,
  at: number,
  type: string,
): Promise<unknown> {
  const write = writer ?? defaultWriter;
  const read = reader ?? defaultReader;
  try {
    // Never moves back, even with writers racing: the write is conditional on the value that was read, and when another
    // writer got in between, the value is read again and the later time wins.
    for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
      const stored = await read(key);
      if (markerTime(stored) >= at) return undefined;
      const expected = typeof stored === 'string' ? stored : null;
      const done = await write(key, JSON.stringify({ at, type }), expected);
      if (done !== false) return undefined;
    }
    return new Error('the marker kept changing under the write');
  } catch (error) {
    return error;
  }
}

/**
 * Records that these accounts' sessions ended at `at`, by `type`. A failure is logged, not thrown: the event itself is
 * already recorded and enforced by this API, and the record is kept and written once the store is back.
 */
export async function markSessionsEnded(
  accounts: ReadonlyArray<{ orgId: string; userId: string }>,
  at?: number,
  type: string = userActivitiesType.LOGOUT,
): Promise<void> {
  if (at === undefined) {
    await ensureSessionClock();
    at = sessionEndNow();
  }
  const when = at;
  await Promise.all(
    accounts.map(async ({ orgId, userId }) => {
      if (orgId === '' || userId === '') return;
      await record(sessionEndedKey(orgId, userId), when, type);
    }),
  );
}

/** Records that every session of an organisation ended (it was removed). */
export async function markOrgSessionsEnded(
  orgId: string,
  at?: number,
): Promise<void> {
  if (orgId === '') return;
  await ensureSessionClock();
  await record(orgSessionEndedKey(orgId), at ?? sessionEndNow(), ORG_REMOVED);
}

/** Records that these accounts' memberships ended (removed, left, suspended), which ends their sessions. */
export async function markMembershipsEnded(
  accounts: ReadonlyArray<{ orgId: unknown; userId: unknown }>,
  at?: number,
): Promise<void> {
  await markSessionsEnded(
    accounts.map((a) => ({ orgId: idText(a.orgId), userId: idText(a.userId) })),
    at,
    MEMBERSHIP_ENDED,
  );
}

/**
 * Writes a record found in the stored rows after a restart. The same write as a live one: it never moves a record back, and a
 * write that fails every try is held and tried again.
 */
export const replaySessionEnd = (
  key: string,
  at: number,
  type: string,
): Promise<void> => record(key, at, type);

/**
 * Removes the records of every organisation whose erase has finished. Run when the process starts, so a record that an earlier
 * process could not clear (it stopped first, or every try failed) does not stay. An organisation that cannot be asked about, or
 * whose records cannot all be removed, is counted in `failed` and the others go on. A listing that fails throws.
 */
export async function sweepErasedOrgRecords(
  erased: (orgId: string) => Promise<boolean>,
): Promise<{ removed: number; failed: number }> {
  const byOrg = new Map<string, string[]>();
  for (const key of await (lister ?? defaultLister)(SESSION_ENDED_PREFIX)) {
    const org = orgOfKey(key);
    if (org === undefined) continue;
    const keys = byOrg.get(org) ?? [];
    keys.push(key);
    byOrg.set(org, keys);
  }
  let removed = 0;
  let failed = 0;
  for (const [org, keys] of byOrg) {
    try {
      if (!(await erased(org))) continue;
      for (const key of keys) {
        await (remover ?? defaultRemover)(key);
        removed++;
      }
    } catch (error) {
      failed++;
      Logger.getInstance({ service: 'SessionEndedMarker' }).warn(
        'session_ended_marker.erased_sweep_failed',
        { error_type: error instanceof Error ? error.name : typeof error },
      );
    }
  }
  return { removed, failed };
}

/** How many records are held, waiting for the store. */
export const strandedCount = (): number => stranded.size;

/** How many written records wait to be asked about again, in case their organisation has been erased. */
export const unsweptCount = (): number =>
  [...unswept.values()].reduce((n, keys) => n + keys.size, 0);

/** How many records are held or still being written: none of them is in the store yet. */
export const unsettledCount = (): number => stranded.size + pending;

let readiness: (() => boolean | Promise<boolean>) | undefined;

/** Replaces how readiness of the store is judged (tests); no argument restores the default. */
export const setSessionEndStoreReady = (
  r?: () => boolean | Promise<boolean>,
): void => {
  readiness = r;
};

/** Whether records can be written now: a writer was set, or the key-value store is connected. */
export async function sessionEndStoreReady(): Promise<boolean> {
  if (readiness !== undefined) return readiness();
  if (writer !== undefined) return true;
  try {
    await connectedStore();
    return true;
  } catch {
    return false;
  }
}

/**
 * Where the state of the start-up rewrite is kept, beside the records: `{"state": "running" | "done", "at": <epoch ms>,
 * "instance": <id of the process that wrote it>}`. `running` is written when a process starts, before it serves requests, and
 * `done` once a rewrite pass has completed. Organisation ids never start with `_`, so the key cannot be a record's.
 */
export const REPLAY_STATE_KEY = `${SESSION_ENDED_PREFIX}_replay`;

export interface ReplayState {
  state: 'running' | 'done';
  at: number;
  instance: string;
}

/** The state in a stored value, or undefined when there is none or it cannot be read. */
export function parseReplayState(stored: unknown): ReplayState | undefined {
  let value = stored;
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value);
    } catch {
      return undefined;
    }
  }
  if (value === null || typeof value !== 'object') return undefined;
  const { state, at, instance } = value as Record<string, unknown>;
  if (
    (state !== 'running' && state !== 'done') ||
    typeof at !== 'number' ||
    !Number.isFinite(at)
  ) {
    return undefined;
  }
  return { state, at, instance: typeof instance === 'string' ? instance : '' };
}

/** Writes `next` over what is stored while `allow` says the stored state may be replaced; answers what was stored when it did not. */
async function writeReplayState(
  next: ReplayState,
  allow: (stored: ReplayState | undefined) => boolean,
): Promise<
  | { wrote: true; previous: unknown; written: string }
  | { wrote: false; stored: ReplayState | undefined }
> {
  const write = writer ?? defaultWriter;
  const read = reader ?? defaultReader;
  for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
    const stored = await read(REPLAY_STATE_KEY);
    const parsed = parseReplayState(stored);
    if (!allow(parsed)) return { wrote: false, stored: parsed };
    const expected = typeof stored === 'string' ? stored : null;
    const text = JSON.stringify(next);
    const done = await write(REPLAY_STATE_KEY, text, expected);
    if (done !== false) return { wrote: true, previous: stored, written: text };
  }
  throw new Error('the replay state kept changing under the write');
}

/** A `running` that was written longer ago than this, and has not been finished, is taken to have been abandoned. */
export const REPLAY_RUNNING_STALE_MS = 15 * 60_000;

/**
 * Records that this process is rewriting records. A `running` that a later start wrote is left alone, so it stays until that
 * process has finished its own pass. Answers the time written, or undefined when a later one was already there. Throws when the
 * store cannot be written.
 */
export async function markReplayRunning(
  instance: string,
): Promise<{ at: number; previous: unknown; written: string } | undefined> {
  await ensureSessionClock();
  // The latest it can be now: a pass that began before this never takes it for one it covers.
  const at = sessionEndNow();
  const result = await writeReplayState(
    { state: 'running', at, instance },
    (stored) => stored?.state !== 'running' || stored.at < at,
  );
  return result.wrote
    ? { at, previous: result.previous, written: result.written }
    : undefined;
}

/**
 * Puts `previous` back over `written`, only while the stored value is still exactly `written` (a state a later process wrote is
 * never replaced). Answers whether it did.
 */
export async function restoreReplayState(
  written: string,
  previous: string,
): Promise<boolean> {
  const write = writer ?? defaultWriter;
  const read = reader ?? defaultReader;
  if ((await read(REPLAY_STATE_KEY)) !== written) return false;
  return (await write(REPLAY_STATE_KEY, previous, written)) !== false;
}

export type ReplayDoneResult = 'written' | 'already-done' | 'later-running';

/**
 * Records that a rewrite pass that began at `passStart` has completed with no record held. It covers every organisation's rows,
 * so it replaces any `running` written before the pass began, whichever process wrote it, and one that was written more than
 * REPLAY_RUNNING_STALE_MS ago (its process did not finish). A newer `running` is left (that process's own pass is not covered)
 * and so is a `done`. Throws when the store cannot be written.
 */
export async function markReplayDone(
  instance: string,
  passStart: number,
): Promise<ReplayDoneResult> {
  await ensureSessionClock();
  const now = sessionNow();
  const result = await writeReplayState(
    { state: 'done', at: now, instance },
    (stored) =>
      stored === undefined ||
      (stored.state === 'running' &&
        (stored.instance === instance ||
          stored.at <= passStart ||
          now - stored.at > REPLAY_RUNNING_STALE_MS)),
  );
  if (result.wrote) return 'written';
  return result.stored?.state === 'done' ? 'already-done' : 'later-running';
}

/**
 * Renews this process's own `running` (same instance, a new time) while its pass is still going, so a pass that outlasts the
 * stale bound is not taken for an abandoned one. Writes only over its own `running`. Answers whether it wrote.
 */
export async function refreshReplayRunning(instance: string): Promise<boolean> {
  await ensureSessionClock();
  const at = sessionEndNow();
  const result = await writeReplayState(
    { state: 'running', at, instance },
    (stored) =>
      stored?.state === 'running' &&
      stored.instance === instance &&
      stored.at < at,
  );
  return result.wrote;
}

/**
 * For a process whose rewrite is switched off: records `done` only where nothing is stored (or what is stored cannot be read),
 * never over a `running` or a `done`. Answers whether it wrote. Throws when the store cannot be written.
 */
export async function markReplayOff(instance: string): Promise<boolean> {
  await ensureSessionClock();
  const result = await writeReplayState(
    { state: 'done', at: sessionNow(), instance },
    (stored) => stored === undefined,
  );
  return result.wrote;
}

const ENDING: ReadonlySet<string> = new Set(SESSION_INVALIDATING_ACTIVITIES);

interface RecordedActivity {
  orgId?: unknown;
  userId?: unknown;
  activityType?: unknown;
  createdAt?: Date | null;
}

const idText = (v: unknown): string =>
  v === undefined || v === null ? '' : (v as { toString(): string }).toString();

/**
 * For activities just written: records each session-ending one for the Python services. Called by every store that
 * writes activities (the document model's hooks, the PostgreSQL repository), so no write path has to remember to.
 */
export async function markSessionEndingActivities(
  entries: ReadonlyArray<RecordedActivity>,
): Promise<void> {
  const ending = entries.filter(
    (e) => typeof e.activityType === 'string' && ENDING.has(e.activityType),
  );
  await Promise.all(
    ending.map((e) =>
      markSessionsEnded(
        [{ orgId: idText(e.orgId), userId: idText(e.userId) }],
        e.createdAt instanceof Date ? e.createdAt.getTime() : sessionEndNow(),
        e.activityType as string,
      ),
    ),
  );
}
