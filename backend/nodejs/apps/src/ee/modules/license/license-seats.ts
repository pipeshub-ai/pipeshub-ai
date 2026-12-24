// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { CLOCK_ROLLBACK_TOLERANCE_MS, SEAT_WARNING_MS } from './license-policy';
import {
  licenseNow,
  publishPermissionSync,
  SEAT_LIMIT_KEY,
  seatsInForce,
  storedSeatWarning,
  type LicenseStore,
  type SeatWarning,
} from './license.service';
import { isUnlimitedSeats } from './license.types';

const DAY_MS = 24 * 60 * 60 * 1000;

/**
 * Service accounts are identities for agents, not people, so they hold no
 * seat. A choice the owner can reverse: set true, and guard service-account
 * creation with `assertSeatFor` (libs/edition/seat-guard) as well.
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
  /** When new users start being refused and the paid features stop: `overSince` plus SEAT_WARNING_DAYS. */
  refuseFrom: string | null;
  /** Whole days, rounded up, until `refuseFrom`; 0 once refusing, or while within with a recent warning used up; else null. */
  daysLeft: number | null;
  /** New users are refused and the paid features are off now; those already here keep working. */
  refusing: boolean;
}

/**
 * The stored warning, unless it no longer counts: dated ahead of licence time (left from a wrong clock since put
 * right, so the warning starts again from now, as the upgrade record does in license.service.ts), or the install has
 * been back within its seats for as long as a warning lasts.
 */
function warningInForce(stored: unknown, now: Date): SeatWarning | null {
  const warning = storedSeatWarning(stored);
  if (!warning) return null;
  const { overSince, withinSince } = warning;
  const ahead = (at: Date): boolean =>
    at.getTime() - now.getTime() > CLOCK_ROLLBACK_TOLERANCE_MS;
  if (ahead(overSince)) return null;
  if (!withinSince) return warning;
  return ahead(withinSince) ||
    now.getTime() - withinSince.getTime() >= SEAT_WARNING_MS
    ? null
    : warning;
}

/**
 * The warning after this count. Dipping back to the limit for a moment does not restart its 14 days: it is kept for as
 * long as a warning lasts, and goes on when the install is over again. A license with other seats settles it (more were
 * bought, or a renewal brought fewer), so what follows gets its own 14 days.
 */
function nextWarning(
  current: SeatWarning | null,
  seats: number,
  over: number,
  now: Date,
): SeatWarning | null {
  const settled =
    current !== null &&
    current.seats !== null &&
    current.seats !== seats &&
    (over === 0 || current.withinSince !== null);
  const kept = settled ? null : current;
  if (over > 0)
    return kept
      ? { ...kept, withinSince: null, seats: kept.seats ?? seats }
      : { overSince: now, withinSince: null, seats };
  return (
    kept && {
      ...kept,
      withinSince: kept.withinSince ?? now,
      seats: kept.seats ?? seats,
    }
  );
}

/**
 * Works out the seat state, null when nothing limits seats (no license in force, or `unlimited`), and stores the
 * warning as it changes. Paid features that stopped come back once within. People are counted only when seats are capped.
 */
export async function checkSeats(
  store: LicenseStore,
  countPeople: () => Promise<number>,
  clock: Date = new Date(),
): Promise<SeatLimit | null> {
  const now = await licenseNow(store, clock);
  const seats = await seatsInForce(store, now);
  const stored = await store.read(SEAT_LIMIT_KEY);
  const cap = seats === null || isUnlimitedSeats(seats) ? null : seats;
  const used = cap === null ? 0 : await countPeople();
  const over = cap === null ? 0 : Math.max(0, used - cap);
  const warning =
    cap === null
      ? null
      : nextWarning(warningInForce(stored, now), cap, over, now);
  if (JSON.stringify(warning) !== JSON.stringify(storedSeatWarning(stored))) {
    await store.write(SEAT_LIMIT_KEY, warning ?? { overSince: null });
    // The connectors' answer ends at the seat cutoff, so it changes with it. A failure never stops what asked for the
    // seats (adding a user, reading the license): the periodic check publishes it again, and logs what is wrong.
    await publishPermissionSync(store, () => clock).catch(() => undefined);
  }
  if (cap === null) return null;
  const refuseFrom =
    warning && new Date(warning.overSince.getTime() + SEAT_WARNING_MS);
  const left = refuseFrom && refuseFrom.getTime() - now.getTime();
  const usedUp = left !== null && left <= 0;
  return {
    seats: cap,
    used,
    over,
    overSince: over > 0 ? (warning?.overSince.toISOString() ?? null) : null,
    refuseFrom: over > 0 ? (refuseFrom?.toISOString() ?? null) : null,
    daysLeft: usedUp
      ? 0
      : over > 0 && left !== null
        ? Math.ceil(left / DAY_MS)
        : null,
    refusing: over > 0 && usedUp,
  };
}

/**
 * How many more people may be added now: any number, or the seats left once the warning is used up. That holds back
 * within the seats too while the warning is kept: one person too many would stop the paid features at once.
 */
export const seatRoom = (limit: SeatLimit | null): number =>
  limit?.daysLeft === 0 ? Math.max(0, limit.seats - limit.used) : Infinity;

/** What an admin adding users is told once the seats are full. */
export const seatRefusal = (seats: number): string =>
  `Your license covers ${String(seats)} users. Remove users or add seats to invite more.`;

/** What a person signing in for the first time is told once the seats are full. */
export const SEAT_REFUSAL_AT_SIGN_IN =
  "Your organization's license has no free seats. Ask your administrator to remove users or add seats.";
