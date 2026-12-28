/**
 * The store record: which stores this install has been running on, kept in the data volume, so that a changed setting or
 * default cannot silently start the application on another, empty store. One file, `stores.record`: `format=1`, then one
 * `key=value` line per kind of store (documents, graph, vectors, key-value), and `changes`, the number of moves recorded
 * so far. Keys this release does not know are kept.
 *
 * It holds kind names only, so it does not notice a move to another, empty server of the same kind.
 */
import { createHash, randomBytes } from 'crypto';
import fs from 'fs';
import os from 'os';
import path from 'path';

import { docStore } from '../repositories/store-select';
import { kvStoreName } from './kv-store-name';
import { applyStoreUmbrella } from './storeUmbrella';

export const RECORD_FILE = 'stores.record';
export const RECORD_FORMAT = 1;
/** Counts the recorded moves, so that the code of one move does not work again. */
export const CHANGES = 'changes';
/** Set to the code the refusal prints to accept that one move. */
export const CHANGE_ENV = 'PIPESHUB_STORES_CHANGE';
export const DEFAULT_DATA_DIR = '/data/pipeshub';

export type StoreKind = 'documents' | 'graph' | 'vectors' | 'key-value';
export type Stores = Record<StoreKind, string>;

/**
 * Each kind: the setting that picks it, the names the application resolves it to, and how: exactly as the service that
 * opens the store does, so a value it reads otherwise never passes. The cases and the code's defaults are in
 * contracts/deployment/store-settings.json; tests keep them equal.
 */
export const KINDS: Readonly<
  Record<
    StoreKind,
    {
      setting: string;
      names: readonly string[];
      resolve: (env: NodeJS.ProcessEnv) => string;
    }
  >
> = {
  documents: {
    setting: 'DOC_STORE',
    names: ['mongo', 'postgres'],
    resolve: (env) => docStore(env),
  },
  graph: {
    setting: 'DATA_STORE',
    names: ['arangodb', 'neo4j', 'postgres'],
    // the Python graph factory: not trimmed, and a blank value is refused
    resolve: (env) => (env.DATA_STORE ?? 'arangodb').toLowerCase(),
  },
  vectors: {
    setting: 'VECTOR_DB_TYPE',
    names: ['qdrant', 'opensearch', 'redis', 'pgvector'],
    // the Python vector factory
    resolve: (env) => (env.VECTOR_DB_TYPE ?? 'qdrant').trim().toLowerCase(),
  },
  'key-value': {
    setting: 'KV_STORE_TYPE',
    names: ['redis', 'postgres', 'etcd'],
    resolve: kvStoreName,
  },
};
const ALL = Object.keys(KINDS) as StoreKind[];

export function configuredStores(env: NodeJS.ProcessEnv): Stores {
  const filled = { ...env };
  applyStoreUmbrella(filled);
  return Object.fromEntries(
    ALL.map((k) => [k, KINDS[k].resolve(filled)]),
  ) as Stores;
}

export const recordPath = (env: NodeJS.ProcessEnv): string =>
  // The directory is the operator's own environment setting and the file name is fixed: no request reaches either.
  // nosemgrep: javascript.lang.security.audit.path-traversal.path-join-resolve-traversal.path-join-resolve-traversal
  path.join(env.PIPESHUB_DATA_DIR || DEFAULT_DATA_DIR, RECORD_FILE);

export type StoreRecord =
  | { state: 'none' }
  | { state: 'unreadable'; why: string }
  /** `fields`: what it records, where its format is one this release reads. */
  | { state: 'newer'; why: string; fields?: Map<string, string> }
  | { state: 'ok'; fields: Map<string, string> };

export function readRecord(file: string): StoreRecord {
  let text: string;
  try {
    text = fs.readFileSync(file, 'utf8');
  } catch (error) {
    const e = error as NodeJS.ErrnoException;
    return e.code === 'ENOENT'
      ? { state: 'none' }
      : { state: 'unreadable', why: e.message };
  }
  const lines = text.split('\n');
  // the writer ends every record with a newline, so a file without one was cut short
  if (lines.pop() !== '')
    return { state: 'unreadable', why: 'its last line is incomplete' };
  const [first = '', ...rest] = lines;
  const format = /^format=(\d+)\s*$/.exec(first);
  if (!format) return { state: 'unreadable', why: 'it has no format line' };
  if (Number(format[1]) > RECORD_FORMAT)
    return { state: 'newer', why: `format ${Number(format[1])}` };
  const fields = new Map<string, string>();
  for (const line of rest) {
    const at = line.indexOf('=');
    if (at > 0) fields.set(line.slice(0, at).trim(), line.slice(at + 1).trim());
  }
  const bad = ALL.filter((k) => {
    const v = fields.get(k);
    return v !== undefined && !KINDS[k].names.includes(v);
  });
  // A name in a whole record is a store a later release knows, met after a rollback. Rewritten here, the record would
  // lose its count of moves and a used code would work again. Anything else is damage.
  const later = bad.find((k) => /^[a-z][a-z0-9_-]*$/.test(fields.get(k) ?? ''));
  if (later)
    return {
      state: 'newer',
      why: `${later}=${fields.get(later) ?? ''}`,
      fields,
    };
  return bad.length
    ? { state: 'unreadable', why: `its ${bad[0]} value names no store` }
    : { state: 'ok', fields };
}

/** So that a rename in it survives a crash. Not every file system allows it, and the rename has happened either way. */
export function syncDirectory(dir: string): void {
  try {
    const fd = fs.openSync(dir, 'r');
    try {
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    // nothing to do
  }
}

/** A temporary file, flushed, then renamed over the record: a reader sees the old record or the new one. */
export function writeRecord(file: string, fields: Map<string, string>): void {
  // replicas on one volume can share a process id
  const temp = `${file}.${os.hostname()}.${process.pid}.${randomBytes(4).toString('hex')}.tmp`;
  const text = [
    `format=${RECORD_FORMAT}`,
    ...[...fields].map(([k, v]) => `${k}=${v}`),
    '',
  ].join('\n');
  try {
    const fd = fs.openSync(temp, 'w', 0o644);
    try {
      fs.writeFileSync(fd, text);
      fs.fsyncSync(fd);
    } finally {
      fs.closeSync(fd);
    }
    fs.renameSync(temp, file);
    syncDirectory(path.dirname(file));
  } catch (error) {
    fs.rmSync(temp, { force: true });
    throw error;
  }
}

/**
 * The kinds the record names that are configured differently now. `etcdCopied`: the application has copied, or is
 * about to copy, etcd into Redis itself (kvStoreMigration.service.ts), so that change is not one to refuse.
 */
function differences(
  fields: Map<string, string>,
  now: Stores,
  etcdCopied: boolean,
): StoreKind[] {
  return ALL.filter((k) => {
    const was = fields.get(k);
    if (was === undefined || was === now[k]) return false;
    return !(
      etcdCopied &&
      k === 'key-value' &&
      was === 'etcd' &&
      now[k] === 'redis'
    );
  });
}

/** Names one move, from the recorded set to the configured one. */
export function moveCode(fields: Map<string, string>, now: Stores): string {
  const kinds = ALL.filter((k) => fields.has(k));
  const from = kinds.map((k) => `${k}=${fields.get(k) ?? ''}`).join(',');
  const to = kinds.map((k) => `${k}=${now[k]}`).join(',');
  const seen = `${fields.get(CHANGES) ?? '0'}|${from}>${to}`;
  return `move-${createHash('sha256').update(seen).digest('hex').slice(0, 10)}`;
}

const accepted = (
  env: NodeJS.ProcessEnv,
  fields: Map<string, string>,
  now: Stores,
): boolean => env[CHANGE_ENV]?.trim() === moveCode(fields, now);

function described(stores: Partial<Stores>): string {
  const name = (v: string | undefined): string =>
    v === 'mongo' ? 'mongodb' : (v ?? '');
  const known = ALL.filter((k) => stores[k] !== undefined);
  const pairs = known.map((k) => `${k}=${stores[k] ?? ''}`).join(' ');
  // the deployment's name needs all four kinds
  return known.length === ALL.length
    ? `${ALL.map((k) => name(stores[k])).join('-')}  (${pairs})`
    : pairs;
}

export interface StoreCheck {
  /** Why the application must not start. */
  refusal?: string;
  warning?: string;
}

/** Sets a kind in the record, counting it when it replaces a recorded one. */
function setKind(
  fields: Map<string, string>,
  kind: StoreKind,
  to: string,
): void {
  if (fields.has(kind))
    fields.set(CHANGES, String((Number(fields.get(CHANGES)) || 0) + 1));
  fields.set(kind, to);
}

/**
 * What this start may do about copying etcd into Redis, going by the record:
 * - `required`: the record says etcd. The start goes on only after a copy made now.
 * - `never`: the record names another store, or the code accepts Redis as it is. A copy would write over newer settings.
 * - `allowed`: nothing is recorded, so the application decides as it always has.
 * A newer release's record still counts when it names another key-value store; one whose format this release does not
 * read allows nothing.
 */
export function etcdCopy(
  env: NodeJS.ProcessEnv,
): 'required' | 'never' | 'allowed' {
  const record = readRecord(recordPath(env));
  if (record.state === 'newer') {
    const was = record.fields?.get('key-value');
    return record.fields && (was === undefined || was === 'etcd')
      ? 'allowed'
      : 'never';
  }
  if (record.state !== 'ok') return 'allowed';
  const was = record.fields.get('key-value');
  if (was === undefined) return 'allowed';
  return was === 'etcd' && !accepted(env, record.fields, configuredStores(env))
    ? 'required'
    : 'never';
}

/** Whether this start accepts, by the printed code, Redis as it is instead of a copy of etcd. */
export function declinesEtcd(env: NodeJS.ProcessEnv): boolean {
  const record = readRecord(recordPath(env));
  return (
    record.state === 'ok' &&
    record.fields.get('key-value') === 'etcd' &&
    accepted(env, record.fields, configuredStores(env))
  );
}

export class StoreRecordRefused extends Error {}

/** The code that accepts, on this start, the move the record does not show yet. */
export function pendingMoveCode(env: NodeJS.ProcessEnv): string {
  const record = readRecord(recordPath(env));
  return record.state === 'ok'
    ? moveCode(record.fields, configuredStores(env))
    : '';
}

function etcdRefused(
  env: NodeJS.ProcessEnv,
  why: readonly string[],
): StoreRecordRefused {
  const code = pendingMoveCode(env);
  return new StoreRecordRefused(
    [
      ...why,
      'Set KV_STORE_TYPE=etcd to go on with etcd.',
      `To start on Redis as it is, without copying etcd, set ${CHANGE_ENV}=${code}.`,
    ].join('\n'),
  );
}

export const etcdNotCopied = (env: NodeJS.ProcessEnv): StoreRecordRefused =>
  etcdRefused(env, [
    'This install keeps its configuration in etcd, and it was not copied to Redis: etcd could not be reached, or held nothing.',
    'Nothing was recorded. To copy it, start etcd (or check ETCD_URL) and start again.',
    'Redis may hold a part of it, from a copy that was cut off: the code below then gives up the rest.',
  ]);

export const etcdCopiedEarlier = (
  env: NodeJS.ProcessEnv,
  prefix: string,
  differences: readonly string[] = [],
): StoreRecordRefused =>
  etcdRefused(env, [
    `This install is recorded as keeping its configuration in etcd, but Redis (${prefix}) is already marked as done with it`,
    'and does not hold exactly what etcd holds: an earlier start copied etcd, or accepted Redis as it is, or one side has',
    'changed since.',
    ...differences,
    'Nothing was recorded. Stop whatever still runs on etcd (old pods of a rolling upgrade) and start',
    'again: while it writes, the two never match. To carry newer etcd settings over, see "To move from etcd a second',
    'time" in deployment/docker-compose/postgres/README.md. If it has run on Redis since then,',
    'Redis is current: use the code below.',
    'If it went back to etcd, settings saved there since are not in Redis.',
  ]);

export const etcdNotCompared = (
  env: NodeJS.ProcessEnv,
  prefix: string,
): StoreRecordRefused =>
  etcdRefused(env, [
    `This install is recorded as keeping its configuration in etcd and Redis (${prefix}) is already marked as done with it,`,
    'but etcd could not be reached, so the two were not compared. Nothing was recorded.',
    'Start etcd (or check ETCD_URL) and start again. If Redis is known to be current, use the code below.',
  ]);

/** A damaged record is kept: rewritten from a start that had also lost a setting, it would record the wrong stores. */
const unreadable = (file: string, why: string): string =>
  `${file} cannot be read (${why}), so it was left as it is and the stores are not checked. ` +
  'Make sure the store settings are the ones in use, then delete the file: the next start records them.';

/** Compares the configuration with the record. Reads the record only: no store is opened. */
export function checkStores(env: NodeJS.ProcessEnv): StoreCheck {
  const file = recordPath(env);
  const record = readRecord(file);
  if (record.state === 'none') return {};
  if (record.state === 'unreadable')
    return { warning: unreadable(file, record.why) };
  if (record.state === 'newer')
    return {
      warning: `${file} was written by a newer release (${record.why}); it is left as it is and the stores were not checked`,
    };
  const now = configuredStores(env);
  // a set ETCD_URL only lets the copy be tried: preInitMigration stops the start unless it happened
  const changed = differences(record.fields, now, Boolean(env.ETCD_URL));
  if (changed.length === 0 || accepted(env, record.fields, now)) return {};
  const recorded = Object.fromEntries(
    ALL.flatMap((k) => {
      const v = record.fields.get(k);
      return v === undefined ? [] : [[k, v]];
    }),
  ) as Partial<Stores>;
  // the message names every move, also the one a set ETCD_URL lets through
  const named = differences(record.fields, now, false);
  const fromEtcd =
    named.includes('key-value') &&
    record.fields.get('key-value') === 'etcd' &&
    now['key-value'] === 'redis';
  return {
    refusal: [
      'The stores this install is configured with differ from the ones it has been running on.',
      `  recorded:   ${described(recorded)}`,
      `  configured: ${described(now)}`,
      'Starting now would read and write an empty or out-of-date store. Nothing was changed.',
      `Put ${named.map((k) => KINDS[k].setting).join(', ')} back to the recorded value. If you have moved the data and mean`,
      `to switch, set ${CHANGE_ENV}=${moveCode(record.fields, now)} and start again (it accepts this move only).`,
      ...(fromEtcd
        ? [
            'Nothing has been copied from etcd. With the code the app starts on Redis as it is, without the etcd settings.',
            'To have them copied, leave the code out, put every other setting back and start with ETCD_URL set.',
          ]
        : []),
      `The record is ${file}.`,
    ].join('\n'),
  };
}

/**
 * Records the stores in use, once the configured document store is known to hold an organisation: an empty store never
 * writes the record. Missing kinds are added; a recorded value changes only for the move PIPESHUB_STORES_CHANGE names.
 * Returns a warning when the record could not be kept; never throws.
 */
export async function recordStores(
  env: NodeJS.ProcessEnv,
  hasOrganisation: () => Promise<boolean>,
): Promise<string | undefined> {
  const file = recordPath(env);
  try {
    // without a data directory (a developer or native run) there is nothing to keep it on
    if (!fs.existsSync(path.dirname(file))) return undefined;
    if (!(await hasOrganisation())) return undefined;
    const record = readRecord(file);
    if (record.state === 'newer') return undefined;
    if (record.state === 'unreadable') return unreadable(file, record.why);
    const fields =
      record.state === 'ok' ? record.fields : new Map<string, string>();
    const now = configuredStores(env);
    const move =
      accepted(env, fields, now) ||
      differences(fields, now, false).length === 0;
    let changed = false;
    for (const k of ALL) {
      const was = fields.get(k);
      // a name the application does not resolve is never written
      if (was === now[k] || !KINDS[k].names.includes(now[k])) continue;
      if (was !== undefined && !move) continue;
      setKind(fields, k, now[k]);
      changed = true;
    }
    if (changed) writeRecord(file, fields);
    return undefined;
  } catch (error) {
    return `The store record ${file} could not be written: ${(error as Error).message}`;
  }
}

/** After a move the application or a tool made and checked: the record, if there is one, names where the data now is. */
function recordMoved(
  env: NodeJS.ProcessEnv,
  kind: StoreKind,
  to: string,
): string | undefined {
  const file = recordPath(env);
  const record = readRecord(file);
  if (record.state === 'none') return undefined;
  // a start does not check the stores against such a record, so it prints no code
  if (record.state !== 'ok')
    return `The store record ${file} was left as it is (${record.why}); a start does not check the stores against it.`;
  try {
    if (record.fields.get(kind) === to) return undefined;
    setKind(record.fields, kind, to);
    writeRecord(file, record.fields);
    return undefined;
  } catch (error) {
    return [
      `The data has moved, but the store record ${file} could not be written: ${(error as Error).message}.`,
      `Do not run the move again. Switch ${KINDS[kind].setting} and start; if the start refuses and prints a code, set ${CHANGE_ENV} to it.`,
    ].join(' ');
  }
}

/** For the tool that moves the documents. */
export const recordDocumentsMove = (
  env: NodeJS.ProcessEnv,
  to: Stores['documents'],
): string | undefined => recordMoved(env, 'documents', to);

/** As soon as etcd is copied, before anything can change the Redis settings. */
export const recordEtcdCopy = (env: NodeJS.ProcessEnv): string | undefined =>
  recordMoved(env, 'key-value', 'redis');
