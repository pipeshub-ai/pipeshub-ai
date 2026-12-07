// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import { ConflictError } from '../../../libs/errors/http.errors';
import { licenseBindingProblem } from './license-binding';
import { checkLicense, LicenseError } from './license-codec';
import {
  grantedFeatures,
  LICENSE_ENFORCED,
  licenseGrants,
  CLOCK_SET_BACK_LIMIT_MS,
  PERMISSION_SYNC_FEATURE,
  UPGRADE_GRACE_MS,
} from './license-policy';
import { evaluateLicenses, licenseTime, neverInForce } from './license-state';
import {
  INSTALL_ID,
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
/** When enforcement first ran here, and whether the install was using paid features then: an `UpgradeRecord`. */
export const UPGRADE_KEY = '/services/licence/upgrade';
/** Written by the Python connectors at start-up (`permission_sync_gate.install_affected`): `{ affected: boolean, ... }`. */
export const INSTALL_AFFECTED_KEY = '/services/licence/affected';
/** This install's ID, as the billing service issued it at registration: a string. */
export const INSTALL_ID_KEY = '/services/licence/installId';
/** The latest server clock reading any licence check saw: `{ latestSeen: string }`. */
export const CLOCK_KEY = '/services/licence/clock';

/**
 * Saved at the first start with enforcement on. `affected` is the first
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
  /** Null while no license has ever started here: the connectors then behave as before licenses existed. */
  permissionSync: PermissionSyncAnswer | null;
  /** Installed files that do not count here: the signature, the trusted key, the install or the web address does not match. */
  ignored: number;
  /** Set once enforcement is on: when the upgrade grace ends (null when none is given), and whether the install needed it. */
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

const latestSeen = async (store: LicenseStore): Promise<number> => {
  const stored = (await store.read(CLOCK_KEY)) as {
    latestSeen?: unknown;
  } | null;
  const at =
    typeof stored?.latestSeen === 'string'
      ? Date.parse(stored.latestSeen)
      : Number.NaN;
  return Number.isNaN(at) ? Number.NEGATIVE_INFINITY : at;
};

/**
 * The time licence decisions are made at: the server clock, but never more than
 * CLOCK_SET_BACK_LIMIT_MS before the latest time a check saw, so a clock set back,
 * even across a restart, cannot bring an ended key back.
 */
async function trustedNow(store: LicenseStore, clock: Date): Promise<Date> {
  const floor = (await latestSeen(store)) - CLOCK_SET_BACK_LIMIT_MS;
  return new Date(Math.max(clock.getTime(), floor));
}

/** Saves `clock` as the latest time seen when it is later than the saved one. */
async function recordClock(store: LicenseStore, clock: Date): Promise<void> {
  if (clock.getTime() > (await latestSeen(store)))
    await store.write(CLOCK_KEY, { latestSeen: clock.toISOString() });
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

// `now` has been through trustedNow; licenseTime adds the floor of the newest issue date.
const evaluate = (valid: VerifiedLicense[], now: Date): LicenseEvaluation =>
  evaluateLicenses(valid, licenseTime(now, null, valid));

/** The `seats` of the license in force (active, expiring or in grace), or null when none is. */
export async function seatsInForce(
  store: LicenseStore,
  clock: Date,
): Promise<LicensePayload['seats'] | null> {
  const now = await trustedNow(store, clock);
  const { valid } = await loadLicenses(store, now);
  return evaluate(valid, now).effective?.payload.seats ?? null;
}

/**
 * Whether the license in force here (active, expiring or in grace) turns on
 * `feature`. False with none: no license, one past its grace, or only one dated
 * ahead. Unlike permission sync, no upgrade grace applies.
 */
export async function featureLicensed(
  store: LicenseStore,
  feature: string,
  clock: Date = new Date(),
): Promise<boolean> {
  const now = await trustedNow(store, clock);
  const { valid } = await loadLicenses(store, now);
  const license = evaluate(valid, now).effective;
  return license !== null && licenseGrants(license.payload, feature);
}

/** When the upgrade grace ends, or null for an install known not to need one. */
export function upgradeGraceEnd(upgrade: UpgradeRecord): Date | null {
  if (upgrade.affected === false) return null;
  return new Date(Date.parse(upgrade.upgradedAt) + UPGRADE_GRACE_MS);
}

/**
 * What the licenses alone decide, or null while none has ever started here
 * (none installed, or only valid ones dated ahead, with nothing stored). A
 * pending evaluation after a license stopped counting (an installed file no
 * longer verifies, or an answer is already stored, as when the file that
 * stopped verifying was replaced under its id) denies sync rather than leaving
 * that license's answer in place while its renewal waits.
 */
function licenseAnswer(
  evaluation: LicenseEvaluation,
  installed: number,
  valid: number,
  answerStored: boolean,
): PermissionSyncAnswer | null {
  if (installed === 0) return null;
  if (evaluation.status === 'pending' && valid === installed && !answerStored)
    return null;
  const license = evaluation.effective;
  if (!license || !licenseGrants(license.payload, PERMISSION_SYNC_FEATURE)) {
    return { allowed: false, until: null, status: evaluation.status };
  }
  return {
    allowed: true,
    until: license.graceEndsAt.toISOString(),
    status: evaluation.status,
  };
}

/**
 * The answer for the connectors, or null to write nothing.
 * - Enforcement off (`upgrade` null): the licenses decide once one has
 *   started; before that the key stays missing, which the connectors read as
 *   licensed, as before licenses existed.
 * - Enforcement on: through the upgrade grace, allowed whatever the licenses
 *   say, until the later of the grace end and the licenses' own `until`: a
 *   license (a trial, say) only ever extends access, never shortens the grace.
 *   After the grace, the licenses decide, and no license means not allowed.
 */
export function permissionSyncAnswer(
  evaluation: LicenseEvaluation,
  installed: number,
  valid: number,
  answerStored: boolean,
  upgrade: UpgradeRecord | null = null,
  now: Date = new Date(),
): PermissionSyncAnswer | null {
  const byLicense = licenseAnswer(evaluation, installed, valid, answerStored);
  if (!upgrade) return byLicense;
  const graceEnd = upgradeGraceEnd(upgrade);
  if (!graceEnd || now.getTime() >= graceEnd.getTime()) {
    return (
      byLicense ?? { allowed: false, until: null, status: evaluation.status }
    );
  }
  const licenseUntil = byLicense?.allowed ? byLicense.until : null;
  const until =
    licenseUntil !== null && Date.parse(licenseUntil) > graceEnd.getTime()
      ? licenseUntil
      : graceEnd.toISOString();
  return { allowed: true, until, status: evaluation.status };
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

const readUpgrade = async (
  store: LicenseStore,
): Promise<UpgradeRecord | null> => {
  const stored = (await store.read(UPGRADE_KEY)) as UpgradeRecord | null;
  return typeof stored?.upgradedAt === 'string' ? stored : null;
};

/**
 * How long before the upgrade record a connectors' report may be dated and still count as this boot's: the
 * connectors and this service start together, and either may finish first.
 */
export const AFFECTED_REPORT_SKEW_MS = 5 * 60 * 1000;

/**
 * The upgrade record, made at the first check with enforcement on. Its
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
  const record: UpgradeRecord = stored ?? {
    upgradedAt: now.toISOString(),
    affected: null,
  };
  let changed = stored === null;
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
  if (changed) await store.write(UPGRADE_KEY, record);
  return record;
}

export async function licenseStatus(
  store: LicenseStore,
  clock: Date = new Date(),
): Promise<LicenseStatusView> {
  const now = await trustedNow(store, clock);
  const { files, valid } = await loadLicenses(store, now);
  const evaluation = evaluate(valid, now);
  // Only enforcement writes the record, so with it off this is null.
  const upgrade = await readUpgrade(store);
  return {
    status: evaluation.status,
    license: viewOf(evaluation.effective ?? evaluation.latest),
    upcoming: viewOf(evaluation.upcoming),
    permissionSync: permissionSyncAnswer(
      evaluation,
      files.length,
      valid.length,
      isStored(await store.read(PERMISSION_SYNC_LICENCE_KEY)),
      upgrade,
      now,
    ),
    ignored: files.length - valid.length,
    upgradeGrace: upgrade && {
      endsAt: upgradeGraceEnd(upgrade)?.toISOString() ?? null,
      affected: upgrade.affected,
    },
  };
}

const sameAnswer = (stored: unknown, answer: PermissionSyncAnswer): boolean =>
  JSON.stringify(stored) === JSON.stringify(answer);

const isStored = (stored: unknown): boolean =>
  stored !== null && stored !== undefined;

let publishing: Promise<unknown> = Promise.resolve();

/**
 * Computes the connectors' answer and writes it when it changed. One pass at a
 * time in this process, so a periodic pass that read the files before an
 * install never writes its older answer after the install's.
 */
export function publishPermissionSync(
  store: LicenseStore,
  now: () => Date = () => new Date(),
  enforced: boolean = LICENSE_ENFORCED,
): Promise<PermissionSyncAnswer | null> {
  const pass = publishing.then(async () => {
    const clock = now();
    const { files, valid } = await loadLicenses(store, clock);
    // Only once a key is installed: an install that never had one writes nothing.
    if (files.length > 0) await recordClock(store, clock);
    const at = await trustedNow(store, clock);
    const upgrade = enforced ? await upgradeRecord(store, at) : null;
    const stored = await store.read(PERMISSION_SYNC_LICENCE_KEY);
    const answer = permissionSyncAnswer(
      evaluate(valid, at),
      files.length,
      valid.length,
      isStored(stored),
      upgrade,
      at,
    );
    if (answer && !sameAnswer(stored, answer)) {
      await store.write(PERMISSION_SYNC_LICENCE_KEY, answer);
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
): Promise<InstallResult> {
  // One install at a time in this process: each reads the stored files and writes them back with its own added.
  const run = installing.then(() => installOne(store, input, now));
  installing = run.catch(() => undefined);
  return run;
}

async function installOne(
  store: LicenseStore,
  input: unknown,
  clock: Date,
): Promise<InstallResult> {
  const now = await trustedNow(store, clock);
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
    checkLicense(input, at);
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
