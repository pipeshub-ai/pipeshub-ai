// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import {
  featureLicensedAt,
  licenseNow,
  licenseStatus,
  type LicenseStatusView,
  type LicenseStore,
} from './license.service';
import { PERMISSION_SYNC_FEATURE } from './license-policy';

/**
 * Written by the Python connectors (`licence_lift.publish_connector_states`): every company-wide
 * connector that copies access from its source, with its access limit, as
 * `{ connectors: StoredConnector[] }`. Storage and database connectors are never in it.
 */
export const LICENSE_CONNECTORS_KEY = '/services/licence/connectors';

/** As read back: written by the Python connectors, so each field is checked before use. */
interface StoredConnector {
  id: string;
  orgId: string;
  name?: string | null;
  type?: string | null;
  createdBy?: string | null;
  /** Set while the connector is limited (`CREATOR` or `ORG`); null while it copies access as before. */
  accessLimit?: string | null;
  /** Its sync status (`QUEUED`, `SYNCING`, `FULL_SYNCING`, `IDLE`, ...). */
  status?: string | null;
  /** False when a key alone will not end its limit: it is turned off, signed out, or cannot read its whole source. */
  restores?: boolean;
}

/**
 * - `affected`: will be limited when the upgrade grace ends; listed only during the grace.
 * - `limited`: limited to its creator, as permission sync is not allowed.
 * - `restoring`: still limited, but a key now allows permission sync: the full sync that lifts it is owed or running.
 *   Not one whose limit will not end by itself (`restores` false): that one is not listed for an admin, whose
 *   connector card says why. For a member it counts as `limited`, since it is missing from their results all the same.
 */
export type ConnectorNoticeState = 'affected' | 'limited' | 'restoring';

export interface ConnectorNotice {
  id: string;
  name: string;
  type: string;
  state: ConnectorNoticeState;
  status: string | null;
}

/** What every signed-in user may read about the license: no file, no signature, no licensee. */
export interface LicenseNotice {
  /** Set while no license key is in force and the upgrade grace runs. */
  upgradeGrace: UpgradeGraceNotice | null;
  /** Set when the key in force stops allowing permission sync soon and no key takes over. */
  syncEnding: SyncEndingNotice | null;
  /** Set when the last key has ended with its grace, no upgrade grace runs and none has replaced it: paid features are off. */
  ended: { keyDate: string } | null;
  /** Whether connectors may copy access from their sources now; true until the first check. */
  permissionSync: boolean;
  /** A development key is in force. */
  notForProduction: boolean;
  /**
   * Limited and restoring connectors. For a member, only those created by someone else (the ones
   * that drop out of their results), and never their names: `items` is null. A member's `limited` also counts
   * those whose limit a key alone does not end; an admin's does not, as a key is what its banner asks for.
   */
  connectors: {
    limited: number;
    restoring: number;
    items: ConnectorNotice[] | null;
  };
}

/**
 * The upgrade grace and what is keeping it in force: no key (`missing`), a key
 * dated ahead (`startsLater`, `keyDate` its start) or a key that ended inside
 * the grace (`ended`, `keyDate` its end).
 */
export interface UpgradeGraceNotice {
  endsAt: string;
  key: 'missing' | 'startsLater' | 'ended';
  keyDate: string | null;
  /** Whether the key dated ahead turns permission sync on; false with no such key. Without it, its start lifts no limit. */
  keyIncludesSync: boolean;
}

/** The upgrade grace while it runs with no key in force, and which key there is; else null. */
export function upgradeGraceNotice(
  view: LicenseStatusView,
  now: Date,
): UpgradeGraceNotice | null {
  const endsAt = upgradeGraceEndsAt(view, now);
  if (endsAt === null) return null;
  if (view.upcoming) {
    return {
      endsAt,
      key: 'startsLater',
      keyDate: view.upcoming.startDate,
      keyIncludesSync: view.upcoming.features.includes(PERMISSION_SYNC_FEATURE),
    };
  }
  if (view.license) {
    return {
      endsAt,
      key: 'ended',
      keyDate: view.license.endDate,
      keyIncludesSync: false,
    };
  }
  return { endsAt, key: 'missing', keyDate: null, keyIncludesSync: false };
}

/**
 * Whether a key dated ahead turns permission sync on and starts before the grace ends: it takes over with no gap,
 * so nothing will be limited and the grace needs no warning.
 */
export function keyTakesOver(
  view: LicenseStatusView,
  grace: UpgradeGraceNotice | null,
): boolean {
  return (
    grace?.key === 'startsLater' &&
    grace.keyDate !== null &&
    Date.parse(grace.keyDate) <= Date.parse(grace.endsAt) &&
    (view.upcoming?.features.includes(PERMISSION_SYNC_FEATURE) ?? false)
  );
}

/**
 * The key in force allows permission sync until `endsAt` (the end of its own grace), and no key takes over then.
 * `keyDate` is the key's end; `keyEnded` once that has passed and only its grace keeps sync on.
 */
export interface SyncEndingNotice {
  endsAt: string;
  keyType: string;
  keyDate: string;
  keyEnded: boolean;
}

/**
 * How many days before permission sync stops a key's end is announced. A trial or development key is not renewed,
 * so from 14 (the day a trial with the default grace ends). Any other key from 12, two days after it ends: a bought
 * key is renewed at its period's end, so it is briefly 14 days from the stop, but one not renewed by then needs help.
 */
export const syncEndingWarningDays = (keyType: string): number =>
  keyType === 'trial' || keyType === 'development' ? 14 : 12;

const DAY_MS = 24 * 60 * 60 * 1000;

/** Whole days, rounded up, until `iso`. */
export const daysLeftUntil = (iso: string, now: Date): number =>
  Math.ceil((Date.parse(iso) - now.getTime()) / DAY_MS);

/**
 * When permission sync stops because the key in force runs out, once that is close; else null. Only when that key
 * turns permission sync on and nothing outlasts its own grace: the upgrade grace can, and
 * then the upgrade grace's notice speaks once the key is out of force. Too many people can stop sync sooner; the seat
 * banner gives that date, and this one stays the key's, so its reminders are not sent again as people come and go. Says nothing about other keys installed;
 * `syncEndingFor` checks those.
 */
export function syncEndingNotice(
  view: LicenseStatusView,
  now: Date,
): SyncEndingNotice | null {
  if (upgradeGraceNotice(view, now) !== null) return null;
  const until = view.permissionSync?.allowed ? view.permissionSync.until : null;
  const license = view.license;
  if (
    !IN_FORCE.has(view.status) ||
    !license?.features.includes(PERMISSION_SYNC_FEATURE) ||
    until === null ||
    Date.parse(until) > Date.parse(license.graceEndsAt)
  )
    return null;
  const endsAt = license.graceEndsAt;
  if (daysLeftUntil(endsAt, now) > syncEndingWarningDays(license.type))
    return null;
  return {
    endsAt,
    keyType: license.type,
    keyDate: license.endDate,
    keyEnded: now.getTime() >= Date.parse(license.endDate),
  };
}

/**
 * `syncEndingNotice`, unless another installed key that turns permission sync on is in force when that key's grace
 * ends (one dated ahead, or an earlier one still running): sync then does not stop.
 */
export async function syncEndingFor(
  store: LicenseStore,
  view: LicenseStatusView,
  now: Date,
): Promise<SyncEndingNotice | null> {
  const ending = syncEndingNotice(view, now);
  return ending &&
    !(await featureLicensedAt(
      store,
      PERMISSION_SYNC_FEATURE,
      now,
      new Date(ending.endsAt),
    ))
    ? ending
    : null;
}

export interface NoticeViewer {
  userId: string;
  orgId: string;
  isAdmin: boolean;
}

const IN_FORCE = new Set(['active', 'expiring', 'grace']);

/**
 * When the upgrade grace ends, while it runs and no license key is in force;
 * else null. A key that ended inside the grace leaves the grace running: a
 * license only extends access (`permissionSyncAnswer`), never shortens it.
 */
export function upgradeGraceEndsAt(
  view: LicenseStatusView,
  now: Date,
): string | null {
  const endsAt = view.upgradeGrace?.endsAt;
  const noLicense = !IN_FORCE.has(view.status);
  return noLicense &&
    endsAt !== undefined &&
    endsAt !== null &&
    now.getTime() < Date.parse(endsAt)
    ? endsAt
    : null;
}

const storedConnectors = async (
  store: LicenseStore,
): Promise<StoredConnector[]> => {
  const raw = (await store.read(LICENSE_CONNECTORS_KEY)) as {
    connectors?: unknown;
  } | null;
  return Array.isArray(raw?.connectors)
    ? (raw.connectors as Array<Partial<StoredConnector> | null>).filter(
        (c): c is StoredConnector =>
          typeof c?.id === 'string' && typeof c.orgId === 'string',
      )
    : [];
};

export async function licenseNotice(
  store: LicenseStore,
  viewer: NoticeViewer,
  clock: Date = new Date(),
): Promise<LicenseNotice> {
  const now = await licenseNow(store, clock);
  const view = await licenseStatus(store, now);
  const grace = upgradeGraceNotice(view, now);
  const syncEnding = await syncEndingFor(store, view, now);
  // When permission sync stops for the connectors listed as affected: the upgrade grace's end or the key's.
  const graceEndsAt = keyTakesOver(view, grace)
    ? null
    : (grace?.endsAt ?? syncEnding?.endsAt ?? null);
  const permissionSync = view.permissionSync?.allowed ?? true;

  const states = (await storedConnectors(store))
    .filter((c) => c.orgId === viewer.orgId)
    .flatMap((c) => {
      const state: ConnectorNoticeState | null =
        c.accessLimit != null
          ? !permissionSync
            ? 'limited'
            : c.restores !== false
              ? 'restoring'
              : viewer.isAdmin
                ? null
                : 'limited'
          : graceEndsAt !== null
            ? 'affected'
            : null;
      return state === null ? [] : [{ stored: c, state }];
    });
  // A member's own limited connector stays in their results; only the others make them shrink.
  const counted = viewer.isAdmin
    ? states
    : states.filter(({ stored }) => stored.createdBy !== viewer.userId);
  const count = (state: ConnectorNoticeState): number =>
    counted.filter((entry) => entry.state === state).length;

  return {
    upgradeGrace: grace,
    syncEnding,
    ended:
      view.status === 'expired' && view.license && grace === null
        ? { keyDate: view.license.endDate }
        : null,
    permissionSync,
    notForProduction:
      IN_FORCE.has(view.status) && view.license?.notForProduction === true,
    connectors: {
      limited: count('limited'),
      restoring: count('restoring'),
      items: viewer.isAdmin
        ? states.map(({ stored, state }) => ({
            id: stored.id,
            name: stored.name ?? '',
            type: stored.type ?? '',
            state,
            status: stored.status ?? null,
          }))
        : null,
    },
  };
}

/** Warnings for the startup log: a development key, and the upgrade grace with its end. */
/** A start-up warning: a fixed message, with its dates in fields (the logging contract). */
export interface StartupWarning {
  message: string;
  fields: Record<string, string>;
}

export function startupWarnings(
  view: LicenseStatusView,
  now: Date,
): StartupWarning[] {
  const warnings: StartupWarning[] = [];
  if (IN_FORCE.has(view.status) && view.license?.notForProduction === true) {
    warnings.push({
      message:
        'A development license key is in force: this installation is not for production use.',
      fields: {},
    });
  }
  const grace = upgradeGraceNotice(view, now);
  if (grace !== null) {
    const keeps =
      'The upgrade grace keeps company-wide connectors copying access from their sources until it ends';
    const graceEndsAt = grace.endsAt;
    const keyDate = grace.keyDate ?? '';
    warnings.push(
      grace.key === 'startsLater' && grace.keyIncludesSync
        ? {
            message: `The installed license key starts later. ${keeps}; if the grace ends first, they are limited to their creators until the key starts.`,
            fields: { graceEndsAt, keyStartsAt: keyDate },
          }
        : grace.key === 'startsLater'
          ? {
              message: `The installed license key starts later but does not include copying access from sources. ${keeps}; after that they are limited to their creators, even once the key starts.`,
              fields: { graceEndsAt, keyStartsAt: keyDate },
            }
          : grace.key === 'ended'
            ? {
                message: `The license key has ended. ${keeps}; after that they are limited to their creators until a new key is installed.`,
                fields: { graceEndsAt, keyEndedAt: keyDate },
              }
            : {
                message: `No license key is installed. ${keeps}; after that they are limited to their creators until a key is installed.`,
                fields: { graceEndsAt },
              },
    );
  }
  return warnings;
}
