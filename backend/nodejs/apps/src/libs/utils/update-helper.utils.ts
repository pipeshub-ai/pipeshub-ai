import { promises as fs } from 'fs';
import path from 'path';

/**
 * The one-click upgrade's folders, shared with deployment/docker-compose/scripts/pipeshub-updater.sh on the host:
 * the app may leave a release number in inbox/request, and reads outbox/, which Compose mounts read-only.
 */
export const UPDATES_DIR =
  process.env.PIPESHUB_UPDATES_DIR ?? '/pipeshub-updates';
export const HELPER_PROTOCOL = 1;
// The helper renews its "running" report every 5 minutes (HEARTBEAT_SECS in pipeshub-updater.sh); one silent
// for three times that ended without reporting (the host restarted mid-upgrade).
const STALE_RUN_MS = 15 * 60 * 1000;
const RELEASE = /^\d+\.\d+\.\d+$/;
const STATES = ['running', 'succeeded', 'failed', 'refused'] as const;

export type UpgradeState = (typeof STATES)[number];

export interface UpgradeReport {
  state: UpgradeState;
  version: string;
  reason: string;
  updatedAt: string;
}

export interface OneClickUpgrade {
  /** The host helper is set up, so the notice can offer "Upgrade now". */
  available: boolean;
  /** A request is waiting for the helper. */
  requested: boolean;
  /** The helper's last report. */
  report: UpgradeReport | null;
}

const readJson = async (file: string): Promise<unknown> => {
  try {
    return JSON.parse(await fs.readFile(file, 'utf8')) as unknown;
  } catch {
    return null;
  }
};

// Written by a script on the host: keep only fields of the expected shape.
export function parseReport(
  raw: unknown,
  now: number = Date.now(),
): UpgradeReport | null {
  if (raw === null || typeof raw !== 'object') return null;
  const r = raw as Record<string, unknown>;
  const state = STATES.find((s) => s === r.state);
  const version =
    typeof r.version === 'string' && RELEASE.test(r.version) ? r.version : '';
  const reason =
    typeof r.reason === 'string' && /^[a-z-]{0,40}$/.test(r.reason)
      ? r.reason
      : '';
  const updatedAt =
    typeof r.updatedAt === 'string' ? Date.parse(r.updatedAt) : NaN;
  if (state === undefined || Number.isNaN(updatedAt)) return null;
  const report = {
    state,
    version,
    reason,
    updatedAt: new Date(updatedAt).toISOString(),
  };
  return state === 'running' && now - updatedAt > STALE_RUN_MS
    ? { ...report, state: 'failed', reason: 'stopped-reporting' }
    : report;
}

export async function oneClickUpgrade(
  dir: string = UPDATES_DIR,
  now: number = Date.now(),
): Promise<OneClickUpgrade> {
  const helper = await readJson(path.join(dir, 'outbox', 'helper.json'));
  const available =
    helper !== null &&
    typeof helper === 'object' &&
    (helper as Record<string, unknown>).protocol === HELPER_PROTOCOL;
  const requested = await fs
    .lstat(path.join(dir, 'inbox', 'request'))
    .then(() => true)
    .catch(() => false);
  return {
    available,
    requested,
    report: parseReport(
      await readJson(path.join(dir, 'outbox', 'status.json')),
      now,
    ),
  };
}

/**
 * Leaves `version` for the host helper, which checks it again before upgrading. Written straight to its final name
 * (exclusive create, one small write): a temporary file beside it would wake the macOS watcher, which empties the inbox.
 */
export async function requestUpgrade(
  version: string,
  dir: string = UPDATES_DIR,
): Promise<void> {
  if (!RELEASE.test(version)) throw new Error(`not a release: ${version}`);
  await fs.writeFile(path.join(dir, 'inbox', 'request'), `${version}\n`, {
    flag: 'wx',
    mode: 0o600,
  });
}
