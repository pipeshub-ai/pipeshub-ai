/**
 * An existing install is never started on a Redis that holds none of its settings. `/services/secretKeys` is written by
 * the first start of every working install; without it, a live organisation in the document store means the settings are
 * somewhere else or lost, and a start would write new signing secrets over the gap.
 */
import { createHash } from 'crypto';
import fs from 'fs';
import path from 'path';

import { redisPrefixOf as prefixOf } from '../keyValueStore/redisPrefix';
import { configPaths } from '../../modules/configuration_manager/paths/paths';
import { RECOVER_COMMAND } from '../secrets/bootKeys';
import { countLiveOrganisations } from './organisations';
import {
  CHANGES,
  CHANGE_ENV,
  StoreRecordRefused,
  declinesEtcd,
  etcdCopy,
  pendingMoveCode,
  readRecord,
  recordPath,
  syncDirectory,
} from './store-record';

/** How long a start waits for the entry that a start which used the same code is writing. */
export const OTHER_START_WAIT = { attempts: 20, ms: 500 };

interface Settings {
  get<T>(key: string): Promise<T | null | undefined>;
}

/**
 * What this process's own start settled. Only the app's start (preInitMigration) sets it: it alone can copy etcd and
 * mark the copy done, so no other caller takes a code or makes the entry of an existing install.
 */
export const appStart = {
  env: undefined as NodeJS.ProcessEnv | undefined,
  mayMake: false,
};

/**
 * Whether the settings store lacks the entry. Its value is not looked at: `recover regenerate` leaves an empty one to
 * be filled, and one that cannot be read is another fault.
 */
export async function holdsNoSettings(store: Settings): Promise<boolean> {
  return ((await store.get<string>(configPaths.secretKeys)) ?? null) === null;
}

// A code is used by making a file named after it, which only one process of those sharing the directory can do
const claimFile = (env: NodeJS.ProcessEnv, code: string): string =>
  // The directory is the operator's own environment setting. The code is always one computed here (ten hex digits):
  // what the environment holds is compared with it first. No request reaches either. The record's path is already
  // normal (store-record.ts builds it with `path.join`), so the name is put beside it as it is.
  path.format({
    dir: path.dirname(recordPath(env)),
    base: `stores.empty-start.${code.replace('empty-', '')}`,
  });

/** The code that would be accepted now, and those used before it. */
function emptyStartCodes(env: NodeJS.ProcessEnv): {
  code: string;
  used: string[];
} {
  const record = readRecord(recordPath(env));
  const changes =
    (record.state === 'ok' ? record.fields.get(CHANGES) : undefined) ?? '0';
  // the Redis the code is for: one printed for another server, port or database accepts nothing on this one
  const where = [
    env.REDIS_HOST?.trim() || 'localhost',
    env.REDIS_PORT?.trim() || '6379',
    env.REDIS_MODE?.trim() || 'standalone',
    env.REDIS_CLUSTER_ENDPOINTS?.trim() ?? '',
    env.REDIS_DB?.trim() || '0',
    prefixOf(env),
  ].join('|');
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

/**
 * Which code accepts empty settings on this install: where stores.record says they are in etcd, only the one for the
 * move to Redis (declinesEtcd), else an empty- code.
 */
const moveDecides = (env: NodeJS.ProcessEnv): boolean =>
  etcdCopy(env) === 'required' || declinesEtcd(env);

/** The code a refusal prints for the next start to accept. */
export const printedCode = (env: NodeJS.ProcessEnv): string =>
  moveDecides(env) ? pendingMoveCode(env) : emptyStartCode(env);

export const emptyStartAccepted = (env: NodeJS.ProcessEnv): boolean =>
  !moveDecides(env) && env[CHANGE_ENV]?.trim() === emptyStartCode(env);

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
  if (code === undefined || !emptyStartAccepted(env)) return false;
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

/**
 * For the app's start: takes what the code set accepts, marking the copy from etcd as done in the same act, and lets
 * this process make the entry if it is missing now: one that goes away later is asked about. False where no accepted
 * code is set, or another process used it first.
 */
export async function acceptAtStart(
  env: NodeJS.ProcessEnv,
  lacksEntry: () => Promise<boolean>,
  markDone: () => Promise<void>,
): Promise<boolean> {
  const missing = await lacksEntry();
  if (!declinesEtcd(env) && !claimEmptyStart(env)) return false;
  await markDone();
  appStart.env = env;
  appStart.mayMake = missing;
  return true;
}

/** Ends what the start was given: the next missing entry is asked about again. */
export function endEmptyStart(env: NodeJS.ProcessEnv): void {
  if (appStart.env === env) appStart.mayMake = false;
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
    '  COMPOSE_PROFILES; an etcd without TLS needs an http:// ETCD_URL. Helm: config.kvStoreType',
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
      '- A recovery run set them aside and left none: bring them back with `recover restore` and the run id that',
      `  "${RECOVER_COMMAND}" shows.`,
      ...(moveDecides(env)
        ? [
            '- To start on Redis with empty settings, without copying etcd (stores.record says the settings are there):',
            `  set ${CHANGE_ENV}=${printedCode(env)} where the app runs (Helm: extraEnv), and start the app.`,
          ]
        : [
            '- To start with empty settings on purpose (a seeded test database, a first set-up that was interrupted, or no copy',
            `  of the settings exists): set ${CHANGE_ENV}=${printedCode(env)} where the app runs (Helm: extraEnv),`,
            '  and start the app. Nothing is copied from etcd on that start.',
          ]),
      '  Stop every other instance first: one that is copying from etcd may still finish the setting it is writing.',
      '  Connectors, AI models and mail settings must be entered again, and everyone signs in again. Remove the setting',
      '  after that start.',
    ].join('\n'),
  );
}

/** For a tool or a service beside the app: it must not settle what only the app's start can. */
const startTheAppFirst = (env: NodeJS.ProcessEnv): StoreRecordRefused =>
  new StoreRecordRefused(
    [
      `PipesHub will not create the settings from here: this install has an organisation, but Redis (${prefixOf(env)})`,
      `holds none of them (there is no ${configPaths.secretKeys}). Nothing was written. Start the app first: it says how`,
      'to go on.',
    ].join('\n'),
  );

/** Why a missing entry is not made here. */
export const settingsRefusal = (env: NodeJS.ProcessEnv): StoreRecordRefused =>
  appStart.env === env ? emptyInstallRefusal(env) : startTheAppFirst(env);

/**
 * Refuses to make the entry from nothing for an existing install, unless the app's start took a code for it. A code set
 * now is not taken here: the next start takes it. False where the start that used a code has made the entry meanwhile.
 */
export async function assertMayCreateSettings(
  env: NodeJS.ProcessEnv,
  store: Settings,
): Promise<boolean> {
  if (appStart.env === env && appStart.mayMake) return true;
  await waitForOtherStart(env, store);
  if (!(await holdsNoSettings(store))) return false;
  if (!(await isExistingInstall(env))) return true;
  throw settingsRefusal(env);
}
