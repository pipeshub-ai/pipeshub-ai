import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { parseKvObject } from '../../../libs/utils/kv-object.utils';
import { storageTypes } from '../../configuration_manager/constants/constants';
import { storageEtcdPaths } from '../constants/constants';

/**
 * Local storage keeps files on the app's own disk. With more than one app
 * replica (Helm) each pod has a different disk, so files saved by one pod are
 * missing on the others and vanish when a pod restarts. The Helm chart tells
 * the app how many replicas it may run as through PIPESHUB_APP_MAX_REPLICAS.
 */
export function appReplicaCeiling(
  env: NodeJS.ProcessEnv = process.env,
): number {
  const replicas = Number.parseInt(env.PIPESHUB_APP_MAX_REPLICAS ?? '', 10);
  return Number.isFinite(replicas) && replicas > 1 ? replicas : 1;
}

/**
 * Whether every app replica keeps local storage in the same folder. The Helm chart sets PIPESHUB_LOCAL_STORAGE_SHARED
 * to `true` only when the data volume all its app pods mount is ReadWriteMany, and PIPESHUB_LOCAL_STORAGE_DIR (the
 * local storage folder) on that volume; without the folder the files stay under each pod's home directory. The flag is
 * read trimmed and case-insensitively, like the other on/off switches the chart sets; only `true` counts, so `1` or
 * `yes` do not.
 */
export function localStorageIsShared(
  env: NodeJS.ProcessEnv = process.env,
): boolean {
  return (
    (env.PIPESHUB_LOCAL_STORAGE_SHARED ?? '').trim().toLowerCase() === 'true' &&
    (env.PIPESHUB_LOCAL_STORAGE_DIR ?? '').trim() !== ''
  );
}

/**
 * The problem with local storage on several app replicas (null for one). On a volume every replica shares the files
 * are the same everywhere, but the lock that keeps a folder move or a purge from interleaving with another is held in
 * one container, so the text says that: it stays a warning, and `localStorageSaveRefusal` is what refuses.
 */
export function localStorageReplicaProblem(
  env: NodeJS.ProcessEnv = process.env,
): string | null {
  const replicas = appReplicaCeiling(env);
  if (replicas <= 1) return null;
  if (localStorageIsShared(env)) {
    return (
      `Local storage is on a volume all ${replicas} app replicas share, so each sees the same files. ` +
      `Moving or deleting a folder is not coordinated across replicas, though: two replicas doing it at once ` +
      `can leave records pointing at files that are no longer there. Use S3, Azure Blob or Google Cloud Storage, ` +
      `or run a single replica.`
    );
  }
  return (
    `Local storage keeps files on each server's own disk, and this deployment runs up to ` +
    `${replicas} app replicas: each would see different files, and files are lost when a ` +
    `replica restarts. Use S3, Azure Blob or Google Cloud Storage, or run a single replica.`
  );
}

/** Why saving local storage is refused: several replicas that do not share one volume (null otherwise). */
export function localStorageSaveRefusal(
  env: NodeJS.ProcessEnv = process.env,
): string | null {
  return localStorageIsShared(env) ? null : localStorageReplicaProblem(env);
}

/** The replica problem when the saved storage is local (or none is saved yet, which means local). */
export async function configuredLocalStorageReplicaProblem(
  keyValueStoreService: KeyValueStoreService,
  env: NodeJS.ProcessEnv = process.env,
): Promise<string | null> {
  const problem = localStorageReplicaProblem(env);
  if (!problem) return null;
  const raw =
    (await keyValueStoreService.get<string>(storageEtcdPaths)) || '{}';
  let storageType: string | undefined;
  try {
    storageType = (parseKvObject(raw) as { storageType?: string }).storageType;
  } catch {
    // A parser's message quotes the text, and this value can hold storage credentials: say only what is wrong.
    throw new Error('The saved storage setting is not valid JSON');
  }
  return !storageType || storageType === storageTypes.LOCAL ? problem : null;
}

/**
 * Who a storage warning is for. `install` is the whole installation: an instance admin and the server's own start-up
 * log. `org` is one org's admin, who may be told about that org's storage and nothing else. `anonymous` is a caller
 * with no verified admin identity. A reader that tells orgs apart answers each of them with what that audience may
 * know; the shared default has one setting, so every audience gets the same answer.
 */
export type StorageWarningAudience =
  | { scope: 'install' }
  | { scope: 'org'; orgId: string }
  | { scope: 'anonymous' };

/** Answers the replica problem for the storage settings the app saved (null when there is none). */
export type StorageReplicaProblemReader = (
  keyValueStoreService: KeyValueStoreService,
  env?: NodeJS.ProcessEnv,
  audience?: StorageWarningAudience,
) => Promise<string | null>;

let readStorageReplicaProblem: StorageReplicaProblemReader =
  configuredLocalStorageReplicaProblem;

/**
 * Replaces how the replica check reads the saved storage settings, for a build whose settings are kept elsewhere
 * than the one `/services/storage` key. app.ts calls it with `EditionBoot.storageReplicaProblemReader` before the
 * storage container starts (whose start-up log reads it), not from a boot hook that runs later. No argument restores
 * the default, `configuredLocalStorageReplicaProblem`.
 */
export function setStorageReplicaProblemReader(
  reader: StorageReplicaProblemReader = configuredLocalStorageReplicaProblem,
): void {
  readStorageReplicaProblem = reader;
}

/**
 * The replica problem for the saved storage settings, read as the app saves them: the /health warning and the
 * start-up log. The audience defaults to the whole install (the server's log); /health passes the caller's.
 * Async so that a replacement reader that throws before it returns a promise still rejects, which both callers
 * handle, rather than throwing at the call.
 */
export async function storageReplicaProblem(
  keyValueStoreService: KeyValueStoreService,
  env: NodeJS.ProcessEnv = process.env,
  audience: StorageWarningAudience = { scope: 'install' },
): Promise<string | null> {
  return readStorageReplicaProblem(keyValueStoreService, env, audience);
}
