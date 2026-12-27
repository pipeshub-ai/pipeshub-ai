// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { randomUUID } from 'crypto';
import { setTimeout as sleep } from 'timers/promises';
import { CLOCK_ROLLBACK_TOLERANCE_MS, SEAT_WARNING_MS } from './license-policy';
import {
  licenseNow,
  publishPermissionSync,
  SEAT_LIMIT_KEY,
  SEAT_TURN_KEY,
  seatsInForce,
  storedOverSince,
  updateLicenseKey,
  type LicenseStore,
} from './license.service';
import { isUnlimitedSeats, type LicenseSeats } from './license.types';

const DAY_MS = 24 * 60 * 60 * 1000;

/**
 * Service accounts are identities for agents, not people, so they hold no
 * seat. A choice the owner can reverse: set true, and guard service-account
 * creation with `addWithSeats` (libs/edition/seat-guard) as well.
 */
export const SERVICE_ACCOUNTS_HOLD_SEATS = false;

/** The seat state of an install whose license in force caps its seats. */
export interface SeatLimit {
  seats: number;
  /** People with an account here, invited ones included, removed ones not. */
  used: number;
  /** How many `used` is above `seats`; 0 when within. */
  over: number;
  /** When it first went over; null when within. */
  overSince: string | null;
  /** When the paid features stop: `overSince` plus SEAT_WARNING_DAYS. */
  refuseFrom: string | null;
  /** Whole days, rounded up, until `refuseFrom`; 0 once they stopped, null when within. */
  daysLeft: number | null;
  /** The paid features are off now; those already here keep working. New users are refused whenever no seat is free. */
  refusing: boolean;
}

/** The seat state, or null when nothing limits seats: no license in force, or `unlimited`. */
export function seatLimitState(
  seats: LicenseSeats | null,
  used: number,
  since: Date | null,
  now: Date,
): SeatLimit | null {
  if (seats === null || isUnlimitedSeats(seats)) return null;
  const over = Math.max(0, used - seats);
  const overSince = over > 0 ? (since ?? now) : null;
  const refuseFrom = overSince
    ? new Date(overSince.getTime() + SEAT_WARNING_MS)
    : null;
  const left = refuseFrom ? refuseFrom.getTime() - now.getTime() : null;
  return {
    seats,
    used,
    over,
    overSince: overSince?.toISOString() ?? null,
    refuseFrom: refuseFrom?.toISOString() ?? null,
    daysLeft: left === null ? null : Math.max(0, Math.ceil(left / DAY_MS)),
    refusing: left !== null && left <= 0,
  };
}

/**
 * Works out the seat state and stores when the install first went over,
 * clearing it once back within (or once nothing limits seats), so going over
 * again starts a new warning and paid features that stopped come back. People are counted only when seats are capped.
 */
export async function checkSeats(
  store: LicenseStore,
  countPeople: () => Promise<number>,
  clock: Date = new Date(),
): Promise<SeatLimit | null> {
  const now = await licenseNow(store, clock);
  const seats = await seatsInForce(store, now);
  const stored = await store.read(SEAT_LIMIT_KEY);
  const limited = seats !== null && !isUnlimitedSeats(seats);
  const used = limited ? await countPeople() : 0;
  const since = storedOverSince(stored);
  // Dated ahead of licence time: left from a wrong clock since put right, so the warning starts again from now, as the
  // upgrade record does (license.service.ts).
  const ahead =
    since !== null &&
    since.getTime() - now.getTime() > CLOCK_ROLLBACK_TOLERANCE_MS;
  const state = seatLimitState(seats, used, ahead ? null : since, now);
  const overSince = state?.overSince ?? null;
  if (overSince !== (storedOverSince(stored)?.toISOString() ?? null)) {
    await store.write(SEAT_LIMIT_KEY, { overSince });
    // The connectors' answer ends at the seat cutoff, so it changes with it. A failure never stops what asked for the
    // seats (adding a user, reading the license): the periodic check publishes it again, and logs what is wrong.
    await publishPermissionSync(store, () => clock).catch(() => undefined);
  }
  return state;
}

/** Far longer than adding people takes; the turn of a process that died while adding ends after this. */
export const SEAT_TURN_MS = 30_000;
/** How long an add waits for its turn, then goes on without one: a seat too many is warned about, a lost sign-in is not. */
export const SEAT_WAIT_MS = 10_000;

/**
 * Runs `add` in its turn, so each add on any replica counts the people the one before it wrote. Without a limit on
 * seats there is nothing to count, and no turn is taken.
 */
export async function addInTurn<T>(
  store: LicenseStore,
  add: () => Promise<T>,
): Promise<T> {
  const seats = await seatsInForce(store, await licenseNow(store));
  if (seats === null || isUnlimitedSeats(seats)) return add();
  const me = randomUUID();
  const takeTurn = async (): Promise<boolean> => {
    let mine = false;
    await updateLicenseKey(store, SEAT_TURN_KEY, (current) => {
      const until = (current as { until?: unknown } | null)?.until;
      mine = typeof until !== 'number' || until <= Date.now();
      return mine ? { by: me, until: Date.now() + SEAT_TURN_MS } : undefined;
    });
    return mine;
  };
  const giveUp = Date.now() + SEAT_WAIT_MS;
  let mine = await takeTurn();
  while (!mine && Date.now() < giveUp) {
    await sleep(25 + Math.random() * 50);
    mine = await takeTurn();
  }
  try {
    return await add();
  } finally {
    // A turn that cannot be given back ends by itself, and the people are already added.
    if (mine)
      await updateLicenseKey(store, SEAT_TURN_KEY, (current) =>
        (current as { by?: unknown } | null)?.by === me
          ? { by: null, until: 0 }
          : undefined,
      ).catch(() => undefined);
  }
}

/**
 * How many more people may be added now: the free seats, so more are paid for before they are used. An install still
 * gets over its seats when a renewal or another key brings fewer; the warning is for that.
 */
export const seatRoom = (limit: SeatLimit | null): number =>
  limit ? Math.max(0, limit.seats - limit.used) : Infinity;

/** What an admin adding users is told once the seats are full. */
export const seatRefusal = (seats: number): string =>
  `Your license covers ${String(seats)} users. Remove users or add seats to invite more.`;

/** What a person signing in for the first time, or a member inviting, is told once the seats are full. */
export const SEAT_REFUSAL_AT_SIGN_IN =
  "Your organization's license has no free seats. Ask your administrator to remove users or add seats.";
