/**
 * An existing install is never started on a Redis that holds none of its settings. `/services/secretKeys` is written by
 * the first start of every working install; without it, a live organisation in the document store means the settings are
 * somewhere else or lost, and a start would write new signing secrets over the gap.
 */
import { createHash } from 'crypto';
import fs from 'fs';
import path from 'path';

import { redisKvNames } from '../keyValueStore/providers/redisKvNames';
import { configPaths } from '../../modules/configuration_manager/paths/paths';
import { Logger } from '../services/logger.service';
import { countLiveOrganisations } from './organisations';
import {
  CHANGES,
  CHANGE_ENV,
  StoreRecordRefused,
  declinesEtcd,
  readRecord,
  recordPath,
  writeRecord,
} from './store-record';

const prefixOf = (env: NodeJS.ProcessEnv): string =>
  redisKvNames(env.REDIS_KEY_NAMESPACE ?? '', env.REDIS_KV_PREFIX).prefix;

// where `recover regenerate` (backend/python/app/config/recover_main.py) keeps the entry it removes to be made again
const QUARANTINE = '/recovery/quarantine/';

const isSetAsideEntry = (key: string): boolean =>
  key.startsWith(QUARANTINE) &&
  key.slice(key.indexOf('/', QUARANTINE.length)) === configPaths.secretKeys;

/**
 * Whether the settings store lacks the entry and nothing there says that recovery removed it. The entry's value is not
 * looked at: one that cannot be read is another fault.
 */
export async function holdsNoSettings(store: {
  get<T>(key: string): Promise<T | null | undefined>;
  listKeysInDirectory(directory: string): Promise<string[]>;
}): Promise<boolean> {
  const held = await store.get<string>(configPaths.secretKeys);
  if (held !== null && held !== undefined) return false;
  return !(await store.listKeysInDirectory(QUARANTINE)).some(isSetAsideEntry);
}

/** Changes with each accepted empty start, so that the code of one does not accept the next. */
export function emptyStartCode(env: NodeJS.ProcessEnv): string {
  const record = readRecord(recordPath(env));
  const changes =
    (record.state === 'ok' ? record.fields.get(CHANGES) : undefined) ?? '0';
  const where = [env.REDIS_HOST, env.REDIS_DB, prefixOf(env)].join('|');
  const digest = createHash('sha256')
    .update(`${changes}|${where}`)
    .digest('hex');
  return `empty-${digest.slice(0, 10)}`;
}

export const emptyStartAccepted = (env: NodeJS.ProcessEnv): boolean =>
  env[CHANGE_ENV]?.trim() === emptyStartCode(env);

/** Whether the document store holds an organisation. Throws the refusal for a store that cannot be asked. */
export async function isExistingInstall(
  env: NodeJS.ProcessEnv,
): Promise<boolean> {
  try {
    return (await countLiveOrganisations(env)) > 0;
  } catch (error) {
    // the name only: a driver's message can carry the connection string
    throw new StoreRecordRefused(
      [
        `PipesHub will not start yet: Redis (${prefixOf(env)}) holds none of the settings, and whether this is a new install`,
        `cannot be told, because the document store could not be asked (${(error as Error).name}). Nothing was written.`,
        'Start the document store, or correct MONGO_URI and its password (PG_NODE_URL on PostgreSQL), and start again.',
      ].join('\n'),
    );
  }
}

/** Why a start would not copy etcd any more: the record names Redis, or the copy flag says `true`. */
interface CopyState {
  recorded?: boolean;
  doneFlag?: string;
}

const toCopyFromEtcd = ({ recorded, doneFlag }: CopyState): string[] => {
  if (recorded)
    return [
      '  stores.record says this install runs on Redis, so they are not copied from etcd again.',
    ];
  return [
    `  To copy them to Redis instead,${doneFlag ? ` delete the Redis key ${doneFlag}, which says it was done, then` : ''} keep`,
    '  KV_STORE_TYPE=redis, have etcd running and reachable at ETCD_URL, and start again (Docker Compose: add kv-etcd to',
    '  COMPOSE_PROFILES, or run install.sh; an etcd without TLS needs an http:// ETCD_URL. Helm: config.kvStoreType',
    '  and etcd.enabled=true).',
  ];
};

export function emptyInstallRefusal(
  env: NodeJS.ProcessEnv,
  copy: CopyState = {},
): StoreRecordRefused {
  return new StoreRecordRefused(
    [
      `PipesHub will not start: this install has an organisation, but Redis (${prefixOf(env)}) holds none of its settings`,
      `(there is no ${configPaths.secretKeys}). Nothing was written. Which of these is it?`,
      '- REDIS_DB, REDIS_KV_PREFIX or REDIS_KEY_NAMESPACE was changed, or REDIS_HOST names another Redis: set it back.',
      '- The settings are still in etcd: set KV_STORE_TYPE=etcd to go on with it.',
      ...toCopyFromEtcd(copy),
      "- Redis lost its data, or only the database was restored from a backup: restore Redis's data from the same time.",
      '- To start with empty settings on purpose (a seeded test database, a first set-up that was interrupted, or no copy',
      `  of the settings exists): set ${CHANGE_ENV}=${emptyStartCode(env)} where the app runs (Helm: extraEnv),`,
      '  and start the app. Nothing is copied from etcd on that start, unless stores.record says the settings are in etcd.',
      '  Connectors, AI models and mail settings must be entered again, and everyone signs in again. Remove the setting',
      '  after that start.',
    ].join('\n'),
  );
}

/** Refuses to make the entry from nothing for an existing install, unless a printed code accepts an empty one. */
export async function assertMayCreateSettings(
  env: NodeJS.ProcessEnv,
): Promise<void> {
  if (emptyStartAccepted(env) || declinesEtcd(env)) return;
  if (await isExistingInstall(env)) throw emptyInstallRefusal(env);
}

/** After the entry was made under an accepted code: the record counts it. Without one the code stays usable. */
export function countEmptyStart(env: NodeJS.ProcessEnv): void {
  if (!emptyStartAccepted(env)) return;
  const file = recordPath(env);
  if (!fs.existsSync(path.dirname(file))) return;
  const record = readRecord(file);
  if (record.state === 'newer' || record.state === 'unreadable') return;
  const fields =
    record.state === 'ok' ? record.fields : new Map<string, string>();
  fields.set(CHANGES, String((Number(fields.get(CHANGES)) || 0) + 1));
  try {
    writeRecord(file, fields);
  } catch (error) {
    // the settings are made by now: failing here would only stop a start that has nothing left to refuse
    Logger.getInstance({ service: 'EmptyRedisGuard' }).warn(
      `${file} could not be written (${(error as Error).message}): remove ${CHANGE_ENV} after this start, or its code is accepted again.`,
    );
  }
}
