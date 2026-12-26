import { ServiceUnavailableError } from '../errors/http.errors';
import { SERVICE_UNAVAILABLE_MESSAGE } from '../errors/backend-error';
import { Logger } from '../services/logger.service';

/**
 * The one clock sessions are timed by. A session starts (`sst`) and is ended (an activity row, a marker) by whichever API
 * instance served the request, and a session has ended when an ending time is at or after its start, so the two times have
 * to come from the same clock: with each instance's own, an instance running ahead stamps a start that a sign-out recorded
 * by a slower one falls behind, and the sign-out does not end that session.
 *
 * The clock is the document store's (`serverClockMs`, the same on every instance, in MongoDB and in PostgreSQL). Each
 * instance measures its own offset to it, at the middle of the round trip, and keeps it for `REFRESH_MS`; `sessionNow()`
 * is the local clock plus that offset, so it needs no round trip of its own. The error left is half a round trip.
 */
const REFRESH_MS = 15_000;

export type ServerClock = () => Promise<number>;

let offsetMs = 0;
let syncedAt = 0;
let inflight: Promise<void> | undefined;
let source: ServerClock | undefined;

/** Replaces where the shared time comes from (tests); no argument restores the document store's clock. */
export const setSessionClockSource = (s?: ServerClock): void => {
  source = s;
  offsetMs = 0;
  syncedAt = 0;
  inflight = undefined;
};

async function defaultSource(): Promise<number> {
  const { getDocumentRepository } = await import('../repositories/document');
  return getDocumentRepository().serverClockMs();
}

/** Measures the offset to the shared clock now. A failure keeps the last offset (and is logged). */
export function syncSessionClock(): Promise<void> {
  inflight ??= (async (): Promise<void> => {
    const before = Date.now();
    try {
      const server = await (source ?? defaultSource)();
      const after = Date.now();
      if (!Number.isFinite(server)) throw new Error('no usable server time');
      offsetMs = Math.round(server - (before + after) / 2);
      syncedAt = after;
    } catch (error) {
      Logger.getInstance({ service: 'SessionClock' }).error(
        'The shared session clock could not be read; the last offset stays',
        { error: error instanceof Error ? error.message : String(error) },
      );
    } finally {
      inflight = undefined;
    }
  })();
  return inflight;
}

/**
 * Waits for a fresh offset when there is none or it is old: call it where a session starts or ends. Until the shared
 * clock has been read once there is no offset to trust, so it answers 503 rather than stamp a time from the local clock.
 */
export async function ensureSessionClock(): Promise<void> {
  if (syncedAt === 0 || Date.now() - syncedAt > REFRESH_MS) {
    await syncSessionClock();
  }
  if (syncedAt === 0) {
    throw new ServiceUnavailableError(SERVICE_UNAVAILABLE_MESSAGE);
  }
}

/** Epoch milliseconds on the shared clock. */
export function sessionNow(): number {
  const local = Date.now();
  if (syncedAt === 0 || local - syncedAt > REFRESH_MS) {
    void syncSessionClock();
  }
  return local + offsetMs;
}
