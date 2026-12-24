// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { performance } from 'perf_hooks';
import { ConflictError } from '../../../libs/errors/http.errors';
import { licenseBindingProblem } from './license-binding';
import { checkLicense, LicenseError } from './license-codec';
import {
  CLOCK_ROLLBACK_TOLERANCE_MS,
  grantedFeatures,
  licenseGrants,
  PERMISSION_SYNC_FEATURE,
  SEAT_WARNING_MS,
  UPGRADE_GRACE_MS,
} from './license-policy';
import {
  evaluateLicenses,
  licenseTime,
  neverInForce,
  type LicenseClockMark,
} from './license-state';
import {
  INSTALL_ID,
  isUnlimitedSeats,
  type LicenseEvaluation,
  type LicensePayload,
  type LicenseStatus,
  type SignedLicense,
  type VerifiedLicense,
} from './license.types';

/** Every license file installed here, as signed: `{ licenses: SignedLicense[] }`. */
export const LICENSE_FILES_KEY = '/services/licence/files';
/** Read by the Python connectors (`permission_sync_gate.py`); they act on `allowed` and a passed `until`. */
export const PERMISSION_SYNC_LICENCE_KEY = '/services/licence/permissionSync';
/** When the license check first ran here, and whether the install was using paid features then: an `UpgradeRecord`. */
export const UPGRADE_KEY = '/services/licence/upgrade';
/** Written by the Python connectors at start-up (`permission_sync_gate.install_affected`): `{ affected: boolean, ... }`. */
export const INSTALL_AFFECTED_KEY = '/services/licence/affected';
/** This install's ID, as the billing service issued it at registration: a string. */
export const INSTALL_ID_KEY = '/services/licence/installId';
/**
 * The last periodic check: the licence time it ran at and the server clock then, `{ at: string, clock: string }`.
 * A running process caps licence time by what it measured (licenseNow), but one started while the clock read far
 * ahead saves that time here; removing it starts licence time again from the clock. With several replicas, stop them
 * all, remove it, then start them: a replica still running keeps the time it already gave out.
 */
export const CLOCK_KEY = '/services/licence/clock';
/** When the install first went over its seats (`checkSeats`): `{ overSince: string | null }`. */
export const SEAT_LIMIT_KEY = '/services/licence/seats';

/**
 * Saved at the first license check. `affected` is the first
 * answer the connectors give after that, kept from then on: an install that
 * was not using paid features at the upgrade gets no grace by adding them later.
 */
export interface UpgradeRecord {
  upgradedAt: string;
  /** Null until the connectors have reported; an install not known to be unaffected gets the grace. */
  affected: boolean | null;
}

/** The configuration store as this module uses it: one JSON value per key. */
export interface LicenseStore {
  read(key: string): Promise<unknown>;
  write(key: string, value: unknown): Promise<void>;
  /**
   * Writes `next(current)` only while the key still holds `current`, reading
   * again on a conflict; `undefined` from `next` writes nothing. A store
   * without it is read and written in two steps.
   */
  update?(key: string, next: (current: unknown) => unknown): Promise<void>;
}

/**
 * What the connectors read. `allowed` is the whole decision; `until` is when
 * the answer may next turn to not allowed, null when not allowed. Outside the
 * upgrade grace it is when the license in force ends its grace period (a
 * renewal already installed may carry it further). During the upgrade grace it
 * is the later of that and the upgrade grace end, so a missing, shorter or
 * lapsed license never shortens it.
 */
export interface PermissionSyncAnswer {
  allowed: boolean;
  until: string | null;
  status: LicenseStatus;
}

export interface LicenseView {
  licenseId: string;
  licensee: string;
  type: string;
  seats: number | string;
  /** What the license turns on: its plan's features, or the key's own list when it names one. */
  features: string[];
  url: string | null;
  /** A development license: every page says the install is not for production use. */
  notForProduction: boolean;
  startDate: string;
  endDate: string;
  graceEndsAt: string;
}

export interface LicenseStatusView {
  status: LicenseStatus;
  /** The license in force, or for an expired install the one that ended last. */
  license: LicenseView | null;
  upcoming: LicenseView | null;
  /** Null only until the first check, moments after the first start: the connectors wait for it. */
  permissionSync: PermissionSyncAnswer | null;
  /** Installed files that do not count here: the signature, the trusted key, the install or the web address does not match. */
  ignored: number;
  /** Whether any installed key that runs here, ended or not yet started included, is a development key: billing gives one only once. */
  hadDevelopmentKey: boolean;
  /** Whether any installed key that runs here, ended included, was bought: a paid install gets no development key. */
  hadPurchasedKey: boolean;
  /** Null until the first check. When the upgrade grace ends (null when none is given), and whether the install needed it. */
  upgradeGrace: { endsAt: string | null; affected: boolean | null } | null;
}

/** Stores the install ID the billing service issued; refuses anything that is not one. */
export async function setInstallId(
  store: LicenseStore,
  id: string,
): Promise<void> {
  if (!INSTALL_ID.test(id))
    throw new TypeError('an install ID is a lowercase UUID');
  await store.write(INSTALL_ID_KEY, id);
}

/** This install's ID, or null while it has none (not registered with the billing service). */
export async function installId(store: LicenseStore): Promise<string | null> {
  const stored = await store.read(INSTALL_ID_KEY);
  return typeof stored === 'string' && INSTALL_ID.test(stored) ? stored : null;
}

const readMark = async (
  store: LicenseStore,
): Promise<LicenseClockMark | null> => markOf(await store.read(CLOCK_KEY));

function markOf(value: unknown): LicenseClockMark | null {
  const stored = value as {
    at?: unknown;
    clock?: unknown;
  } | null;
  const at = typeof stored?.at === 'string' ? Date.parse(stored.at) : NaN;
  const clock =
    typeof stored?.clock === 'string' ? Date.parse(stored.clock) : NaN;
  return Number.isNaN(at) || Number.isNaN(clock)
    ? null
    : { at: new Date(at), clock: new Date(clock) };
}

/** This process's running clock (it never moves with the system clock), and the mark it last saved with its reading. */
let runningClock: (wall: Date) => number = () => performance.now();
let saved: { at: number; running: number; highest: number } | null = null;
/** This process's first licence time and the running clock's reading then: what later licence time is capped from. */
let origin: { at: number; running: number } | null = null;

/**
 * Test seam: use this running clock, as a freshly started process that has saved no mark, until restore runs. It is
 * handed the wall clock of the check, for tests where time passes as the wall clock says.
 */
export function useRunningClockForTesting(
  clock: (wall: Date) => number,
): () => void {
  const previous = { runningClock, saved, origin };
  runningClock = clock;
  saved = null;
  origin = null;
  return () => {
    ({ runningClock, saved, origin } = previous);
  };
}

/**
 * The time licence decisions are made at (licenseTime in license-state.ts): once the clock reads more than
 * CLOCK_ROLLBACK_TOLERANCE_MS behind the last check, time counts on from that check by what this process measured
 * since, so a clock set back can neither bring an ended key back nor hold a live one still. Everything licence time
 * decides goes through it: the licence in force, seats, and the upgrade grace and its notices.
 */
export async function licenseNow(
  store: LicenseStore,
  clock: Date = new Date(),
): Promise<Date> {
  const mark = await readMark(store);
  // After a restart the running clock no longer reaches back to the mark: time is then never earlier than the
  // mark, and moves on by the wall clock only where that is ahead of the mark's own clock reading.
  const last = saved;
  const running =
    mark?.at && last?.at === mark.at.getTime()
      ? runningClock(clock) - last.running
      : null;
  const uncapped = licenseTime(clock, mark, [], running);
  // A removed mark starts licence time again from the clock (how an operator recovers from a clock read far ahead),
  // so this process forgets the floor and the cap it held as well.
  if (mark === null) {
    saved = null;
    origin = null;
  }
  // While running, licence time moves on only by what this process measured, plus the tolerance: a clock read far
  // ahead for one check would otherwise be saved as the mark and end every key once the clock is put right. A process
  // starts from the clock, having nothing else to go on; a suspended VM's running clock stops, so licence time then
  // lags by the time it was suspended.
  const measuredNow = runningClock(clock);
  origin ??= { at: uncapped.getTime(), running: measuredNow };
  let cap =
    origin.at + (measuredNow - origin.running) + CLOCK_ROLLBACK_TOLERANCE_MS;
  // Never below the stored mark, which another replica may have saved: the cap moves up to it and measures on from
  // there, with no tolerance added on top.
  const floor = mark?.at?.getTime();
  if (floor !== undefined && floor > cap) {
    origin = { at: floor - CLOCK_ROLLBACK_TOLERANCE_MS, running: measuredNow };
    cap = floor;
  }
  const time = new Date(Math.min(uncapped.getTime(), cap));
  if (last === null || mark === null) return time;
  // While a mark is stored, never earlier than any time this process already gave out, even once another replica
  // has saved a newer mark: a clock read ahead and then set back within reach of the mark would otherwise move
  // licence time back.
  last.highest = Math.max(last.highest, time.getTime());
  return new Date(last.highest);
}

/**
 * Saves the mark the next check counts from, unless a later one is stored: another replica's check may have saved
 * one after this check read the mark.
 */
async function saveMark(
  store: LicenseStore,
  at: Date,
  clock: Date,
): Promise<boolean> {
  // Read with `at`, before the write: time spent saving still counts towards the next check.
  const running = runningClock(clock);
  const outcome = { wrote: false, first: false };
  await updateLicenseKey(store, CLOCK_KEY, (current) => {
    const stored = markOf(current)?.at?.getTime();
    outcome.first = stored === undefined;
    outcome.wrote = stored === undefined || stored <= at.getTime();
    return outcome.wrote
      ? { at: at.toISOString(), clock: clock.toISOString() }
      : undefined;
  });
  if (outcome.wrote) {
    saved = {
      at: at.getTime(),
      running,
      // The floor carries over only while the mark it came from was still stored.
      highest: outcome.first
        ? at.getTime()
        : Math.max(at.getTime(), saved?.highest ?? at.getTime()),
    };
  }
  return outcome.wrote;
}

/**
 * How far license time runs ahead of the server clock: 0 unless by more than CLOCK_ROLLBACK_TOLERANCE_MS, as after a
 * check made while the clock was wrong. What license time decides then comes this much earlier by the server clock.
 */
export async function licenseClockLead(
  store: LicenseStore,
  clock: Date = new Date(),
): Promise<number> {
  return leadOf(await licenseNow(store, clock), clock);
}

const leadOf = (licenseTimeNow: Date, clock: Date): number => {
  const lead = licenseTimeNow.getTime() - clock.getTime();
  return lead > CLOCK_ROLLBACK_TOLERANCE_MS ? lead : 0;
};

const DATE_FIELDS = new Set([
  'startDate',
  'endDate',
  'graceEndsAt',
  'until',
  'endsAt',
  'keyDate',
  'overSince',
  'refuseFrom',
]);

/** An answer for people, its dates moved to when they come by the server clock. For answers only: never decided from here, and stored only for the connectors, which know no other clock. */
export const byServerClock = <T>(answer: T, leadMs: number): T =>
  leadMs === 0
    ? answer
    : (JSON.parse(JSON.stringify(answer), (field, value: unknown) =>
        DATE_FIELDS.has(field) && typeof value === 'string'
          ? new Date(Date.parse(value) - leadMs).toISOString()
          : value,
      ) as T);

/** `store.update`, or for a store without one, a read and a write in two steps. */
export async function updateLicenseKey(
  store: LicenseStore,
  key: string,
  next: (current: unknown) => unknown,
): Promise<void> {
  if (store.update) return store.update(key, next);
  const value = next(await store.read(key));
  if (value !== undefined) await store.write(key, value);
}

/** A stored entry as read back: written by this module, but the store is not trusted to keep it whole. */
type StoredFile = Partial<SignedLicense> | null;

interface Loaded {
  files: StoredFile[];
  valid: VerifiedLicense[];
}

async function loadLicenses(store: LicenseStore, now: Date): Promise<Loaded> {
  const raw = (await store.read(LICENSE_FILES_KEY)) as {
    licenses?: unknown;
  } | null;
  const files = Array.isArray(raw?.licenses)
    ? (raw.licenses as StoredFile[])
    : [];
  const here = await installId(store);
  const valid = files.flatMap((file) => {
    try {
      const verified = checkLicense(file, now, { purpose: 'stored' });
      return licenseBindingProblem(verified.payload, here) ? [] : [verified];
    } catch {
      return [];
    }
  });
  return { files, valid };
}

/** The installed keys that verify and run on this install, ended ones included. */
export async function installedLicenses(
  store: LicenseStore,
  clock: Date = new Date(),
): Promise<VerifiedLicense[]> {
  return (await loadLicenses(store, await licenseNow(store, clock))).valid;
}

// `now` has been through licenseNow; licenseTime adds the floor of the newest issue date.
const evaluate = (valid: VerifiedLicense[], now: Date): LicenseEvaluation =>
  evaluateLicenses(valid, licenseTime(now, null, valid));

/** The `seats` of the license in force (active, expiring or in grace), or null when none is. */
export async function seatsInForce(
  store: LicenseStore,
  clock: Date,
): Promise<LicensePayload['seats'] | null> {
  const now = await licenseNow(store, clock);
  const { valid } = await loadLicenses(store, now);
  return evaluate(valid, now).effective?.payload.seats ?? null;
}

/** What SEAT_LIMIT_KEY holds: a warning in progress, or one the install came back within its seats from. */
export interface SeatWarning {
  /** When the install first went over. */
  overSince: Date;
  /** When it came back within; null while over. */
  withinSince: Date | null;
  /** The seats it went over; null on a record from before they were stored. */
  seats: number | null;
}

/** The stored warning, or null with none. */
export function storedSeatWarning(stored: unknown): SeatWarning | null {
  const record = stored as Partial<Record<keyof SeatWarning, unknown>> | null;
  const date = (value: unknown): Date | null => {
    const at = typeof value === 'string' ? new Date(value) : null;
    return at && !Number.isNaN(at.getTime()) ? at : null;
  };
  const overSince = date(record?.overSince);
  if (!overSince) return null;
  return {
    overSince,
    withinSince: date(record?.withinSince),
    seats: typeof record?.seats === 'number' ? record.seats : null,
  };
}

/** When the install went over its seats, as stored; null when within. */
export function storedOverSince(stored: unknown): Date | null {
  const warning = storedSeatWarning(stored);
  return warning?.withinSince === null ? warning.overSince : null;
}

/** When the paid features of `license` stop because the install is over its seats, or null while it is within them. */
async function seatCutoff(
  store: LicenseStore,
  license: VerifiedLicense | null,
): Promise<Date | null> {
  if (!license || isUnlimitedSeats(license.payload.seats)) return null;
  const over = storedOverSince(await store.read(SEAT_LIMIT_KEY));
  return over && new Date(over.getTime() + SEAT_WARNING_MS);
}

/** The license in force, or null once the install has been over its seats for SEAT_WARNING_DAYS: its paid features then stop. */
async function featureLicense(
  store: LicenseStore,
  evaluation: LicenseEvaluation,
  now: Date,
): Promise<VerifiedLicense | null> {
  const license = evaluation.effective;
  const cutoff = await seatCutoff(store, license);
  return cutoff && now >= cutoff ? null : license;
}

/**
 * Whether the license in force here (active, expiring or in grace) turns on
 * `feature`. False with none: no license, one past its grace, or only one dated
 * ahead; and once the install has been over its seats too long. Unlike
 * permission sync, no upgrade grace applies.
 */
export async function featureLicensed(
  store: LicenseStore,
  feature: string,
  clock: Date = new Date(),
): Promise<boolean> {
  const now = await licenseNow(store, clock);
  const { valid } = await loadLicenses(store, now);
  const license = await featureLicense(store, evaluate(valid, now), now);
  return license !== null && licenseGrants(license.payload, feature);
}

/**
 * Whether, of the keys installed at `now`, one in force at the later moment `at` turns on `feature`: an installed
 * key, dated ahead or issued earlier and still running, takes over by itself.
 */
export async function featureLicensedAt(
  store: LicenseStore,
  feature: string,
  now: Date,
  at: Date,
): Promise<boolean> {
  const { valid } = await loadLicenses(store, now);
  const license = evaluate(valid, at).effective;
  return license !== null && licenseGrants(license.payload, feature);
}

/** When the upgrade grace ends, or null for an install known not to need one. */
export function upgradeGraceEnd(upgrade: UpgradeRecord): Date | null {
  if (upgrade.affected === false) return null;
  return new Date(Date.parse(upgrade.upgradedAt) + UPGRADE_GRACE_MS);
}

/**
 * The answer for the connectors: allowed while the license (null when none is
 * in force) turns permission sync on, or while
 * the upgrade grace runs, until the later of the two ends. So a license (a
 * trial, say) only ever extends the grace, never shortens it. `cutoff` ends the
 * license's part early (`seatCutoff`).
 */
export function permissionSyncAnswer(
  status: LicenseStatus,
  license: VerifiedLicense | null,
  upgrade: UpgradeRecord,
  now: Date,
  cutoff: Date | null = null,
): PermissionSyncAnswer {
  const ends = [
    license && licenseGrants(license.payload, PERMISSION_SYNC_FEATURE)
      ? cutoff && cutoff < license.graceEndsAt
        ? cutoff
        : license.graceEndsAt
      : null,
    upgradeGraceEnd(upgrade),
  ].flatMap((end) => (end && end > now ? [end.getTime()] : []));
  return ends.length === 0
    ? { allowed: false, until: null, status }
    : {
        allowed: true,
        until: new Date(Math.max(...ends)).toISOString(),
        status,
      };
}

const viewOf = (license: VerifiedLicense | null): LicenseView | null =>
  license && {
    licenseId: license.licenseId,
    licensee: license.payload.licensee,
    type: license.payload.type,
    seats: license.payload.seats,
    features: grantedFeatures(license.payload),
    url: license.payload.url ?? null,
    notForProduction: license.payload.type === 'development',
    startDate: license.startDate.toISOString(),
    endDate: license.endDate.toISOString(),
    graceEndsAt: license.graceEndsAt.toISOString(),
  };

const upgradeOf = (value: unknown): UpgradeRecord | null => {
  const stored = value as UpgradeRecord | null;
  return typeof stored?.upgradedAt === 'string' ? stored : null;
};

const readUpgrade = async (
  store: LicenseStore,
): Promise<UpgradeRecord | null> => upgradeOf(await store.read(UPGRADE_KEY));

/**
 * How long before the upgrade record a connectors' report may be dated and still count as this boot's: the
 * connectors and this service start together, and either may finish first.
 */
export const AFFECTED_REPORT_SKEW_MS = 5 * 60 * 1000;

/**
 * The upgrade record, made at the first license check. Its
 * `affected` is filled in once, from the first answer the connectors give for
 * this boot. `true` (the grace stands) is taken from any report; `false` only
 * from one checked at or after the upgrade, so a report left from an earlier
 * boot, before connectors were added, cannot take the grace away.
 */
async function upgradeRecord(
  store: LicenseStore,
  now: Date,
): Promise<UpgradeRecord> {
  const stored = await readUpgrade(store);
  const read = JSON.stringify(stored);
  const record: UpgradeRecord = stored ?? {
    upgradedAt: now.toISOString(),
    affected: null,
  };
  let changed = stored === null;
  // A record is dated from a saved clock mark, so one dated ahead of both this pass's time and the mark is left
  // from a clock since put right, with the mark removed to recover: the grace then counts from now, not from that
  // date. The mark is read after the record: another replica that dated the record from its own later mark, after
  // this pass took its time, saved that mark first.
  const ahead = (from: number): boolean =>
    Date.parse(record.upgradedAt) - from > CLOCK_ROLLBACK_TOLERANCE_MS;
  if (
    ahead(now.getTime()) &&
    ahead((await readMark(store))?.at?.getTime() ?? 0)
  ) {
    record.upgradedAt = now.toISOString();
    changed = true;
  }
  if (record.affected === null) {
    const reported = (await store.read(INSTALL_AFFECTED_KEY)) as {
      affected?: unknown;
      checkedAt?: unknown;
    } | null;
    const checkedAt =
      typeof reported?.checkedAt === 'string'
        ? Date.parse(reported.checkedAt)
        : Number.NaN;
    const thisBoot =
      checkedAt >= Date.parse(record.upgradedAt) - AFFECTED_REPORT_SKEW_MS;
    if (
      reported?.affected === true ||
      (reported?.affected === false && thisBoot)
    ) {
      record.affected = reported.affected;
      changed = true;
    }
  }
  if (!changed) return record;
  // Only over the record this pass read: one another replica committed since stands, and this pass decides from
  // it. Written over, a record dated from that replica's later clock mark would end the grace early.
  const outcome = { wrote: false };
  await updateLicenseKey(store, UPGRADE_KEY, (current) => {
    outcome.wrote = JSON.stringify(upgradeOf(current)) === read;
    return outcome.wrote ? record : undefined;
  });
  return outcome.wrote ? record : ((await readUpgrade(store)) ?? record);
}

export async function licenseStatus(
  store: LicenseStore,
  clock: Date = new Date(),
): Promise<LicenseStatusView> {
  const now = await licenseNow(store, clock);
  const { files, valid } = await loadLicenses(store, now);
  const evaluation = evaluate(valid, now);
  const upgrade = await readUpgrade(store);
  return {
    status: evaluation.status,
    license: viewOf(evaluation.effective ?? evaluation.latest),
    upcoming: viewOf(evaluation.upcoming),
    permissionSync:
      upgrade &&
      permissionSyncAnswer(
        evaluation.status,
        evaluation.effective,
        upgrade,
        now,
        await seatCutoff(store, evaluation.effective),
      ),
    ignored: files.length - valid.length,
    hadDevelopmentKey: valid.some((l) => l.payload.type === 'development'),
    hadPurchasedKey: valid.some((l) => l.payload.type === 'pro'),
    upgradeGrace: upgrade && {
      endsAt: upgradeGraceEnd(upgrade)?.toISOString() ?? null,
      affected: upgrade.affected,
    },
  };
}

const sameAnswer = (stored: unknown, answer: PermissionSyncAnswer): boolean =>
  JSON.stringify(stored) === JSON.stringify(answer);

let publishing: Promise<unknown> = Promise.resolve();

/**
 * Computes the connectors' answer and writes it when it changed. One pass at a
 * time in this process, so a periodic pass that read the files before an
 * install never writes its older answer after the install's.
 */
export function publishPermissionSync(
  store: LicenseStore,
  now: () => Date = () => new Date(),
): Promise<PermissionSyncAnswer> {
  const pass = publishing.then(async () => {
    const clock = now();
    const { valid } = await loadLicenses(store, clock);
    let at = await licenseNow(store, clock);
    // With no key installed too: the upgrade grace is counted in licence time, so it needs the mark. Without one, a
    // first start with the clock read far ahead would date the grace there, and a clock set back would bring an
    // ended grace back. When another replica saved a later mark first, this check decides from that mark, never
    // from its own older time.
    if (!(await saveMark(store, at, clock)))
      at = await licenseNow(store, clock);
    const upgrade = await upgradeRecord(store, at);
    const stored = await store.read(PERMISSION_SYNC_LICENCE_KEY);
    const evaluation = evaluate(valid, at);
    const answer = permissionSyncAnswer(
      evaluation.status,
      evaluation.effective,
      upgrade,
      at,
      // The connectors read this without asking again, so it ends at the seat cutoff even if no later check runs.
      await seatCutoff(store, evaluation.effective),
    );
    // In whole minutes: the lead is measured anew at each check, and a few ms must not count as a new answer.
    const lead = Math.floor(leadOf(at, clock) / 60_000) * 60_000;
    const told = byServerClock(answer, lead);
    if (!sameAnswer(stored, told)) {
      // Only over the answer this pass read: one another replica wrote since is newer than this pass's decision.
      await updateLicenseKey(store, PERMISSION_SYNC_LICENCE_KEY, (current) =>
        JSON.stringify(current) === JSON.stringify(stored) ? told : undefined,
      );
    }
    return answer;
  });
  publishing = pass.catch(() => undefined);
  return pass;
}

export interface InstallResult {
  installed: boolean;
  alreadyInstalled: boolean;
  status: LicenseStatusView;
}

/**
 * Installs a license file next to those already here; the newest issued among
 * those running is the one in force, so a later file replaces an earlier one,
 * and a renewal dated ahead takes over when it starts. Refuses a file that
 * would never be in force. Publishes the connectors' answer at once.
 */
let installing: Promise<unknown> = Promise.resolve();

export function installLicense(
  store: LicenseStore,
  input: unknown,
  now: Date = new Date(),
  /** Runs first, inside the same one-at-a-time step, so no other install lands between its check and the write. */
  precondition?: () => Promise<void>,
): Promise<InstallResult> {
  // One install at a time in this process: each reads the stored files and writes them back with its own added.
  const run = installing.then(async () => {
    await precondition?.();
    return installOne(store, input, now);
  });
  installing = run.catch(() => undefined);
  return run;
}

async function installOne(
  store: LicenseStore,
  input: unknown,
  clock: Date,
): Promise<InstallResult> {
  const now = await licenseNow(store, clock);
  const candidate = checkLicense(input, now, { purpose: 'stored' });
  const bindingProblem = licenseBindingProblem(
    candidate.payload,
    await installId(store),
  );
  if (bindingProblem) throw bindingProblem;

  const { files, valid } = await loadLicenses(store, now);
  const existing = files.find(
    (file) => file?.license?.licenseId === candidate.licenseId,
  );
  const alreadyInstalled =
    existing?.signature === candidate.file.signature &&
    valid.some((license) => license.licenseId === candidate.licenseId);
  if (!alreadyInstalled) {
    const others = valid.filter(
      (license) => license.licenseId !== candidate.licenseId,
    );
    if (existing && others.length < valid.length) {
      throw new ConflictError(
        `A different license with the ID ${candidate.licenseId} is already installed.`,
      );
    }
    // The install-only rules (issued ahead of the clock, already ended) at license time, not the candidate's own dates.
    const at = licenseTime(now, null, others);
    try {
      checkLicense(input, at);
    } catch (error) {
      // Ended only by the time saved at an earlier check: say that the time is wrong, not the key.
      if (
        error instanceof LicenseError &&
        error.reason === 'EXPIRED' &&
        candidate.endDate > clock &&
        candidate.endDate <= now &&
        now.getTime() - clock.getTime() > CLOCK_ROLLBACK_TOLERANCE_MS
      )
        throw new LicenseError('CLOCK_AHEAD');
      throw error;
    }
    if (neverInForce(candidate, others, at))
      throw new LicenseError('NEVER_IN_FORCE');
    // shortcut: serialized in this process only, so two processes installing at the same moment can still lose
    // one; installs are rare admin actions. Move to a compare-and-set on the store if they become frequent.
    await store.write(LICENSE_FILES_KEY, {
      licenses: [...files.filter((file) => file !== existing), candidate.file],
    });
  }
  await publishPermissionSync(store, () => clock);
  return {
    installed: !alreadyInstalled,
    alreadyInstalled,
    status: await licenseStatus(store, clock),
  };
}
