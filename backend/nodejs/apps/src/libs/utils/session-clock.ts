import { ServiceUnavailableError } from '../errors/http.errors';
import { SERVICE_UNAVAILABLE_MESSAGE } from '../errors/backend-error';
import { withTimeout } from '../services/cache/fail-fast-cache';
import { Logger } from '../services/logger.service';

/**
 * The one clock sessions are timed by. A session starts (`sst`) and is ended (an activity row, a marker) by whichever API
 * instance served the request, and a session has ended when an ending time is at or after its start, so both times come
 * from the same clock: the document store's (`serverClockMs`, the same on every instance, in MongoDB and in PostgreSQL).
 *
 * A reading of that clock gives two bounds: the shared time is not before `earliest` and not after `latest`. A start is
 * stamped with the earliest (`sessionNow`) and an end with the latest (`sessionEndNow`), so a session's start and end are
 * always in the order they happened. A new session waits until it is after the account's last ending
 * (`sessionStartAfter`), usually a few milliseconds.
 *
 * Time since the reading is taken from the monotonic clock and from the wall clock, whichever is stricter.
 */
const REFRESH_MS = 15_000;
/** A reading whose bounds are further than twice this apart is taken again at once. */
const GOOD_ERROR_MS = 50;
const MEASURE_ATTEMPTS = 3;
/**
 * Another reading is taken only while it can end within this, so the first one serves the sign-ins that wait for it. A less
 * exact reading only makes a start earlier and an end later.
 */
const FURTHER_READINGS_MS = 1_500;
/** A reading that takes longer has failed, so a store that does not answer cannot hold every sign-in. */
const READ_LIMIT_MS = 5_000;
/** After this long such a reading is replaced as soon as a session starts or ends. */
const RETRY_BAD_MS = 1_000;
/** How far two clocks may run apart: 1 ms for every second since the measurement. */
const DRIFT = 0.001;
/** How long a sign-in waits for its start to be past the account's latest session ending. */
const START_WAIT_MS = 2_000;
/** A sign-in waits until it is surely after what ended before it, when that takes at most this: longer than a good reading leaves open. */
const SIGN_IN_WAIT_MS = 150;

export type ServerClock = () => Promise<number>;

interface Bounds {
  /** The shared time was not before this when the answer arrived... */
  earliest: number;
  /** ...and not after this. */
  latest: number;
}
interface Measurement extends Bounds {
  /** When the answer arrived, on this process's two clocks. */
  monotonic: number;
  wall: number;
}

let current: Measurement | undefined;
let checkedAt = 0;
let inflight: Promise<void> | undefined;
let source: ServerClock | undefined;

/** Replaces where the shared time comes from (tests); no argument restores the document store's clock. */
export const setSessionClockSource = (s?: ServerClock): void => {
  source = s;
  current = undefined;
  inflight = undefined;
};

async function defaultSource(): Promise<number> {
  const { getDocumentRepository } = await import('../repositories/document');
  return getDocumentRepository().serverClockMs({ fresh: true });
}

const errorOf = (b: Bounds): number => (b.latest - b.earliest) / 2;

/** Whether this process's two clocks no longer agree on how long ago `m` was taken. */
const clockStepped = (m: Measurement): boolean =>
  Math.abs(Date.now() - m.wall - (performance.now() - m.monotonic)) >
  GOOD_ERROR_MS;

function boundsNow(m: Measurement): Bounds {
  const monotonic = performance.now() - m.monotonic;
  const wall = Date.now() - m.wall;
  const drift = Math.max(monotonic, wall, 0) * DRIFT;
  return {
    earliest: m.earliest + Math.min(monotonic, wall) - drift,
    latest: m.latest + Math.max(monotonic, wall) + drift,
  };
}

async function measureOnce(limitMs: number): Promise<Measurement> {
  const asked = performance.now();
  const askedWall = Date.now();
  const server = await withTimeout((source ?? defaultSource)(), limitMs);
  const monotonic = performance.now();
  const wall = Date.now();
  const roundTrip = Math.max(monotonic - asked, wall - askedWall);
  if (!Number.isFinite(server)) throw new Error('no usable server time');
  // The store's answer is in whole milliseconds, cut off: its time was up to 1 ms later.
  return {
    earliest: server,
    latest: server + 1 + roundTrip,
    monotonic,
    wall,
  };
}

/** The best of a few measurements; the first good one is enough. Fails only when none could be taken. */
async function measure(): Promise<Measurement> {
  let best: Measurement | undefined;
  let failure: unknown;
  let asked = performance.now();
  const endBy = asked + FURTHER_READINGS_MS;
  for (let i = 0; i < MEASURE_ATTEMPTS; i++) {
    try {
      const m = await measureOnce(
        best === undefined ? READ_LIMIT_MS : endBy - asked,
      );
      if (best === undefined || errorOf(m) < errorOf(best)) best = m;
      const now = performance.now();
      if (errorOf(m) <= GOOD_ERROR_MS || now + (now - asked) > endBy) break;
      asked = now;
    } catch (error) {
      failure = error;
      break;
    }
  }
  if (best !== undefined) return best;
  throw failure;
}

/** The new measurement, unless the one held still says more about the time now and the two do not contradict each other. */
function better(next: Measurement): Measurement {
  if (current === undefined || clockStepped(current)) return next;
  const [held, fresh] = [boundsNow(current), boundsNow(next)];
  const agree = held.earliest <= fresh.latest && fresh.earliest <= held.latest;
  return agree && errorOf(held) < errorOf(fresh) ? current : next;
}

/** Measures the shared clock now. A failure keeps the last measurement (and is logged). */
export function syncSessionClock(): Promise<void> {
  inflight ??= (async (): Promise<void> => {
    try {
      current = better(await measure());
      checkedAt = performance.now();
    } catch (error) {
      Logger.getInstance({ service: 'SessionClock' }).error(
        'The shared session clock could not be read; the last measurement stays',
        { error: error instanceof Error ? error.message : String(error) },
      );
    } finally {
      inflight = undefined;
    }
  })();
  return inflight;
}

function isStale(m: Measurement): boolean {
  const age = performance.now() - checkedAt;
  return (
    age > REFRESH_MS ||
    clockStepped(m) ||
    (age > RETRY_BAD_MS && errorOf(boundsNow(m)) > GOOD_ERROR_MS)
  );
}

/**
 * Waits for a fresh measurement when there is none or it is old: call it where a session starts or ends. Until the shared
 * clock has been read once there is nothing to trust, so it answers 503 rather than stamp a time from the local clock.
 */
export async function ensureSessionClock(): Promise<void> {
  if (current === undefined || isStale(current)) await syncSessionClock();
  if (current === undefined) {
    throw new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE);
  }
}

function sharedNow(): Bounds {
  if (current === undefined || isStale(current)) void syncSessionClock();
  if (current !== undefined) return boundsNow(current);
  return { earliest: Date.now(), latest: Date.now() };
}

/** When a session that starts now began: the earliest the shared time can be, in epoch milliseconds. */
export const sessionNow = (): number => Math.floor(sharedNow().earliest);

/** When a session that is ended now ended: the latest the shared time can be, in epoch milliseconds. */
export const sessionEndNow = (): number => Math.ceil(sharedNow().latest);

/**
 * The start of a new session of an account whose sessions last ended at `lastEnding`: waits until the start is surely after
 * it, usually a few milliseconds. Answers 503 when that, with the lookup of the ending and the reading of the clock, would
 * take longer than a person should wait; a reading that other sign-ins wait for too goes on.
 */
export async function sessionStartAfter(
  lastEnding: number | undefined | Promise<number | undefined>,
): Promise<number> {
  const giveUpAt = performance.now() + START_WAIT_MS;
  const inTime = async <T>(work: Promise<T>): Promise<T> => {
    try {
      return await withTimeout(work, Math.max(giveUpAt - performance.now(), 0));
    } catch (error) {
      if (error instanceof Error && error.name === 'TimeoutError') {
        throw new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE);
      }
      throw error;
    }
  };
  const endedAt = await inTime(Promise.resolve(lastEnding));
  for (;;) {
    await inTime(ensureSessionClock());
    const start = sessionNow();
    if (performance.now() >= giveUpAt) {
      throw new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE);
    }
    if (endedAt === undefined || start > endedAt) return start;
    const left = Math.min(endedAt - start + 1, 250);
    await new Promise((resolve) => setTimeout(resolve, left));
  }
}

/**
 * When the session of a sign-in begins: taken before its first credential is checked, from the clock alone, so it is the
 * same for every address. Whatever ends the account's sessions from here on ends this one too (`generateAuthToken`).
 *
 * What ended before this call must not: an ending is stamped with the latest the time can be and a start with the earliest,
 * so somebody who signs out and at once in again would be told that the new session has expired. The start waits until it is
 * after every ending this instance can have stamped so far, usually a few milliseconds.
 */
export async function signInStart(): Promise<number> {
  let start = await sessionStartAfter(undefined);
  const endedBy = sessionEndNow();
  if (endedBy - start > SIGN_IN_WAIT_MS) return start;
  const giveUpAt = performance.now() + 2 * SIGN_IN_WAIT_MS;
  for (;;) {
    const waitLeft = giveUpAt - performance.now();
    if (start > endedBy || waitLeft <= 0) break;
    const left = Math.min(endedBy - start + 1, waitLeft);
    await new Promise((resolve) => setTimeout(resolve, left));
    // Never back: the time was not before an earlier start, even when this instance's own clock is set back meanwhile.
    start = Math.max(start, sessionNow());
  }
  return start;
}
