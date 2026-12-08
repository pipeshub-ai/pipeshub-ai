// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import {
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
}

/**
 * - `affected`: will be limited when the upgrade grace ends; listed only during the grace.
 * - `limited`: limited to its creator, as permission sync is not allowed.
 * - `restoring`: still limited, but a key now allows permission sync: the full sync that lifts it is owed or running.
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
  /** Whether connectors may copy access from their sources now; true while nothing is enforced. */
  permissionSync: boolean;
  /** A development key is in force. */
  notForProduction: boolean;
  /**
   * Limited and restoring connectors. For a member, only those created by someone else (the ones
   * that drop out of their results), and never their names: `items` is null.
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
  const graceEndsAt = keyTakesOver(view, grace)
    ? null
    : (grace?.endsAt ?? null);
  const permissionSync = view.permissionSync?.allowed ?? true;

  const states = (await storedConnectors(store))
    .filter((c) => c.orgId === viewer.orgId)
    .flatMap((c) => {
      const state: ConnectorNoticeState | null =
        c.accessLimit != null
          ? permissionSync
            ? 'restoring'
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
