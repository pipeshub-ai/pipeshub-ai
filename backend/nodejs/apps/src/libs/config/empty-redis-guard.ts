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
import { RECOVER_COMMAND } from '../secrets/bootKeys';
import { Logger } from '../services/logger.service';
import { countLiveOrganisations } from './organisations';
import {
  CHANGES,
  CHANGE_ENV,
  StoreRecordRefused,
  declinesEtcd,
  readRecord,
  recordPath,
  syncDirectory,
} from './store-record';

const prefixOf = (env: NodeJS.ProcessEnv): string =>
  redisKvNames(env.REDIS_KEY_NAMESPACE ?? '', env.REDIS_KV_PREFIX).prefix;

// where `recover regenerate` (backend/python/app/config/recover_main.py) keeps the entry it removes to be made again,
// under the run's stamp
const QUARANTINE = '/recovery/quarantine/';
/**
 * The newest of those stamps there was when the entry was last made or first seen ('0': none). A record up to it has
 * been used: it no longer says that the entry may be missing.
 */
export const USED_REGENERATION = '/recovery/usedRegeneration';
const NONE_YET = '0';
/** How long a start waits for the entry that a start which used the same code is writing. */
export const OTHER_START_WAIT = { attempts: 20, ms: 500 };

interface Settings {
  get<T>(key: string): Promise<T | null | undefined>;
  listKeysInDirectory(directory: string): Promise<string[]>;
}

const held = async (store: Settings, key: string): Promise<string | null> =>
  (await store.get<string>(key)) ?? null;

const setAsideStamps = async (store: Settings): Promise<string[]> =>
  (await store.listKeysInDirectory(QUARANTINE)).flatMap((key) => {
    const end = key.indexOf('/', QUARANTINE.length);
    return key.startsWith(QUARANTINE) &&
      key.slice(end) === configPaths.secretKeys
      ? [key.slice(QUARANTINE.length, end)]
      : [];
  });

/**
 * Whether the settings store lacks the entry and no unused record there says that recovery removed it. The entry's
 * value is not looked at: one that cannot be read is another fault.
 */
export async function holdsNoSettings(store: Settings): Promise<boolean> {
  if ((await held(store, configPaths.secretKeys)) !== null) return false;
  const used = (await held(store, USED_REGENERATION)) ?? NONE_YET;
  return !(await setAsideStamps(store)).some((stamp) => stamp > used);
}

/**
 * Notes as used the records there are, once the entry is there: just made, or first seen by a start. A start that
 * finds the note reads one key and looks no further. A failed write is only logged: a later start writes it.
 */
export async function noteEntryHeld(
  store: Settings & { set(key: string, value: string): Promise<void> },
  justMade = false,
): Promise<void> {
  try {
    if (!justMade) {
      if ((await held(store, USED_REGENERATION)) !== null) return;
      if ((await held(store, configPaths.secretKeys)) === null) return;
    }
    const newest = (await setAsideStamps(store)).sort().pop() ?? NONE_YET;
    await store.set(USED_REGENERATION, newest);
  } catch (error) {
    Logger.getInstance({ service: 'EmptyRedisGuard' }).warn(
      `Could not note the recovery records as used (${USED_REGENERATION}): ${(error as Error).message}`,
    );
  }
}

// A code is used by making a file named after it, which only one process of those sharing the directory can do
const claimFile = (env: NodeJS.ProcessEnv, code: string): string =>
  // The directory is the operator's own environment setting. The code is always one computed here (ten hex digits):
  // what the environment holds is compared with it first. No request reaches either.
  // nosemgrep: javascript.lang.security.audit.path-traversal.path-join-resolve-traversal.path-join-resolve-traversal
  path.join(
    path.dirname(recordPath(env)),
    `stores.empty-start.${code.replace('empty-', '')}`,
  );

/** The code that would be accepted now, and those used before it. */
function emptyStartCodes(env: NodeJS.ProcessEnv): {
  code: string;
  used: string[];
} {
  const record = readRecord(recordPath(env));
  const changes =
    (record.state === 'ok' ? record.fields.get(CHANGES) : undefined) ?? '0';
  const where = [env.REDIS_HOST, env.REDIS_DB, prefixOf(env)].join('|');
  const used: string[] = [];
  for (;;) {
    const digest = createHash('sha256')
      .update(`${changes}|${used.length}|${where}`)
      .digest('hex');
    const code = `empty-${digest.slice(0, 10)}`;
    if (!fs.existsSync(claimFile(env, code))) return { code, used };
    used.push(code);
  }
}

/** Changes with each accepted empty start, so that the code of one does not accept the next. */
export const emptyStartCode = (env: NodeJS.ProcessEnv): string =>
  emptyStartCodes(env).code;

export const emptyStartAccepted = (env: NodeJS.ProcessEnv): boolean =>
  env[CHANGE_ENV]?.trim() === emptyStartCode(env);

const codeWasUsed = (env: NodeJS.ProcessEnv): boolean =>
  emptyStartCodes(env).used.includes(env[CHANGE_ENV]?.trim() ?? '');

/** Where the code that is set has been used, gives the start that used it time to write the entry. */
export async function waitForOtherStart(
  env: NodeJS.ProcessEnv,
  store: Settings,
): Promise<void> {
  if (!codeWasUsed(env)) return;
  for (let i = 0; i < OTHER_START_WAIT.attempts; i++) {
    if (!(await holdsNoSettings(store))) return;
    await new Promise((resolve) => setTimeout(resolve, OTHER_START_WAIT.ms));
  }
}

/**
 * Uses the code that is set, before anything is made under it: a start that stops in between asks for a new one.
 * False where no accepted code is set, or another process used it first. Without a data directory there is nothing to
 * count on, and the code holds while it is set.
 */
export function claimEmptyStart(env: NodeJS.ProcessEnv): boolean {
  const code = env[CHANGE_ENV]?.trim();
  if (code !== emptyStartCode(env)) return false;
  const dir = path.dirname(recordPath(env));
  if (!fs.existsSync(dir)) return true;
  try {
    fs.closeSync(fs.openSync(claimFile(env, code), 'wx'));
    syncDirectory(dir);
    return true;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'EEXIST') return false;
    throw new StoreRecordRefused(
      [
        `PipesHub will not start: the code in ${CHANGE_ENV} cannot be marked as used, because ${dir} cannot be written`,
        `by user id ${String(process.getuid?.() ?? 'unknown')} (${(error as NodeJS.ErrnoException).code ?? 'unknown error'}). No settings were written.`,
        'Make that directory writable for that user, and start again with the code still set.',
      ].join('\n'),
    );
  }
}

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
      ...(codeWasUsed(env)
        ? [
            `- The code in ${CHANGE_ENV} was already used by a start; the one below is new.`,
          ]
        : []),
      "- Redis lost its data, or only the database was restored from a backup: restore Redis's data from the same time.",
      '- `recover restore` stopped before it was done: run it again with the same run id, which',
      `  "${RECOVER_COMMAND}" shows.`,
      '- To start with empty settings on purpose (a seeded test database, a first set-up that was interrupted, or no copy',
      `  of the settings exists): set ${CHANGE_ENV}=${emptyStartCode(env)} where the app runs (Helm: extraEnv),`,
      '  and start the app. Nothing is copied from etcd on that start, unless stores.record says the settings are in etcd.',
      '  Connectors, AI models and mail settings must be entered again, and everyone signs in again. Remove the setting',
      '  after that start.',
    ].join('\n'),
  );
}

/**
 * Asked before the entry is made where it is missing. Where a record is the leave for that, the note goes first: a start
 * that stops between the entry and the next note then leaves none, and a later one writes it. The record stays newer
 * than no note, so an entry that is then not written may still be made.
 */
export async function prepareToMakeSettings(
  env: NodeJS.ProcessEnv,
  store: Settings & { delete(key: string): Promise<void> },
): Promise<void> {
  if ((await held(store, configPaths.secretKeys)) !== null) return;
  if (await holdsNoSettings(store)) await assertMayCreateSettings(env, store);
  else if ((await held(store, USED_REGENERATION)) !== null)
    await store.delete(USED_REGENERATION);
}

/** Refuses to make the entry from nothing for an existing install, unless a printed code accepts an empty one. */
export async function assertMayCreateSettings(
  env: NodeJS.ProcessEnv,
  store: Settings,
): Promise<void> {
  if (declinesEtcd(env) || claimEmptyStart(env)) return;
  await waitForOtherStart(env, store);
  if (!(await holdsNoSettings(store))) return;
  if (await isExistingInstall(env)) throw emptyInstallRefusal(env);
}
