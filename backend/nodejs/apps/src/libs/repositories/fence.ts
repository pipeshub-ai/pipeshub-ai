import {
  MongoClient,
  MongoOperationTimeoutError,
  type AnyClientBulkWriteModel,
  type ClientBulkWriteOptions,
  type ClientBulkWriteResult,
  type Document,
} from 'mongodb';
import { Logger } from '../services/logger.service';
import { ServiceUnavailableError } from '../errors/http.errors';
import { DocStoreFencedError, DocStoreReadOnlyError } from './errors';
import { docstoreMetrics } from './metrics';

/**
 * The Mongo half of the store fence. The cutover tooling writes one document,
 * `{ _id: 'fence', mode: 'active' | 'draining' | 'readonly' | 'retired', epoch }`, to the `docstore_fence` collection of the
 * application database; no document means `active`.
 *
 * Every collection write method of the driver is wrapped here, whichever Mongoose model or raw collection issued it
 * (bulk-operation builders, `db.command`, `$merge`/`$out` are not: a lint bans them in `src`; `client.bulkWrite` goes through
 * `fencedClientBulkWrite`):
 *  1. it first reads the fence from the primary, with a 2 s deadline for the read, and refuses unless `active`;
 *  2. while the store is being moved (`draining`) it carries `maxTimeMS: 5000` and a signal that aborts at 5 s, so a write blocked
 *     on the server, or still waiting in the driver (server selection, the connection queue, a socket, a retry), fails instead of
 *     landing after the fence moved. An `active` store puts no deadline on a write: a long multi-document
 *     write cut off by a client timeout could be left half applied;
 *  3. it carries the server-side `comment` FENCED_WRITE_COMMENT (in a transaction too), so the cutover can see in `$currentOp`
 *     which writes are still running.
 * The layer that does not trust this process: the migration tool takes the app user's write roles away at the switch (when the
 * application has a MongoDB user of its own).
 */
export const FENCE_COLLECTION = 'docstore_fence';
export const FENCE_READ_DEADLINE_MS = 2_000;
export const WRITE_TIMEOUT_MS = 5_000;

/**
 * `work`, or a rejection after `ms`. The driver's `timeoutMS` is a no-op from mongodb 7.8, and `maxTimeMS` bounds only the
 * server's work, not a stall in front of it (server selection, a dead socket): this is the client-side half of a read's deadline.
 * The work itself goes on, so it is for reads only: a late answer is discarded, and aborting a read mid I/O would close its socket.
 */
export async function withinMs<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer: NodeJS.Timeout | undefined;
  const expired = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      reject(new Error(`no answer within ${String(ms)} ms`));
    }, ms);
  });
  work.catch(() => undefined); // a late failure of the abandoned work is not an unhandled rejection
  try {
    return await Promise.race([work, expired]);
  } finally {
    clearTimeout(timer);
  }
}

/** `draining`: writes still proceed, but no new chat turn starts (see drain.ts). */
type Mode = 'active' | 'draining' | 'readonly' | 'retired';

/** Driver write methods and the position of their options argument. */
const WRITES: Record<string, number> = {
  insertOne: 1,
  insertMany: 1,
  bulkWrite: 1,
  updateOne: 2,
  updateMany: 2,
  replaceOne: 2,
  deleteOne: 1,
  deleteMany: 1,
  findOneAndDelete: 1,
  findOneAndReplace: 2,
  findOneAndUpdate: 2,
  drop: 0,
  rename: 1,
};

interface FenceDb {
  collection(name: string): FenceReader;
}
interface DriverCollection {
  collectionName: string;
  s: { db: FenceDb };
}
interface FenceReader {
  findOne(
    filter: object,
    options: object,
  ): Promise<{ mode?: Mode; epoch?: number } | null>;
}

/**
 * An `active` answer is trusted for this long, so a burst of writes pays for one read. A freeze or retirement then reaches a writer
 * at most this much later. Every other answer is read afresh each time.
 */
export const ACTIVE_FENCE_TRUST_MS = 500;
let trust = ACTIVE_FENCE_TRUST_MS;
/** Tests only: the trust window is a constant in production, so the cutover's wait cannot drift from it. */
export const setFenceTrustMsForTests = (ms: number): void => {
  trust = ms;
};
const trustMs = (): number => trust;
/** After `draining` is set, every writer has seen it once this long has passed (read deadline + trust window). */
export const FENCE_VISIBLE_MS = FENCE_READ_DEADLINE_MS + ACTIVE_FENCE_TRUST_MS;

/**
 * A write that passed the fence is handed to the driver at once, but the driver may wait before it sends: to find the primary
 * (`serverSelectionTimeoutMS`) and for a pooled connection (`waitQueueTimeoutMS`, unbounded by default; opening a new connection
 * happens inside this wait), and it retries a failed write (`retryWrites`). While the fence is armed the client bounds the wait
 * queue and makes no overload retries (`maxAdaptiveRetries: 0`, which would add attempts and backoff); everything else stays as the
 * deployment has it.
 */
export const FENCE_WAIT_QUEUE_MS = 10_000;
/**
 * The name an armed client gives its connections (`appName`), so that `$currentOp` shows which connected clients carry the fence: a
 * client without it is an application process that does not wrap its writes, and the cutover tool will not drain while one is connected.
 */
export const FENCED_APP_NAME = 'pipeshub-fenced';
const ARMED_CLIENT_OPTIONS = {
  waitQueueTimeoutMS: FENCE_WAIT_QUEUE_MS,
  maxAdaptiveRetries: 0,
  appName: FENCED_APP_NAME,
};
/** The MongoClient options to merge in while the fence is armed; empty when it is off. */
export const fenceClientOptions = (): {
  waitQueueTimeoutMS?: number;
  maxAdaptiveRetries?: number;
  appName?: string;
} => (mongoFenceArmed() ? { ...ARMED_CLIENT_OPTIONS } : {});

/**
 * The connection options the application's `MongoService` sets in code (it passes no others): the migration tool derives the
 * application's effective client options from these and the same MONGO_URI, so the two cannot drift apart.
 */
export const APP_MONGO_DEFAULT_OPTIONS = {
  serverSelectionTimeoutMS: 5000,
  socketTimeoutMS: 45000,
  family: 4,
  // One Node serves 16 sessions in step (the capacity model's N): their admissions, commits and stream reads reach
  // the driver in the same instant, and with 10 connections they queued in its wait queue (WP88-FU-5, ADR-PERF-01
  // D4). Connections still open only on demand.
  maxPoolSize: 64,
};

/** The client's resolved options (`mongoose.connection.getClient().options`), as far as the send bound needs them. */
export interface FenceSendOptions {
  waitQueueTimeoutMS: number;
  serverSelectionTimeoutMS: number;
  socketTimeoutMS: number;
  retryWrites: boolean;
  maxAdaptiveRetries: number;
}
/** The driver's longest wait before an overload retry (mongodb `operations/execute_operation.js`, MAX_BACKOFF_MS). */
export const DRIVER_MAX_BACKOFF_MS = 10_000;
/**
 * The longest a write can spend in the driver until its last attempt reaches the server, from what the driver does
 * (mongodb `operations/execute_operation.js`, `cmap/connection_pool.js`):
 *  - each attempt waits for server selection, then for a connection; the wait-queue timer also covers opening a new one, so
 *    `connectTimeoutMS` adds nothing;
 *  - with `retryWrites` a write has 2 attempts, or `maxAdaptiveRetries` + 1 when the server answers that it is overloaded;
 *  - an attempt that was sent can fail as late as `socketTimeoutMS` after it was sent (no answer), and an overload retry first
 *    backs off up to DRIVER_MAX_BACKOFF_MS; only then does the next attempt start.
 * Infinity when a wait that counts is unbounded (0): the wait queue when the fence is not armed, server selection, or the socket
 * timeout of a client that retries. A missing option gives NaN, which the cutover refuses as it refuses Infinity.
 */
export const fenceSendMs = (o: FenceSendOptions): number => {
  const tries = o.retryWrites ? Math.max(2, o.maxAdaptiveRetries + 1) : 1;
  if (
    o.waitQueueTimeoutMS === 0 ||
    o.serverSelectionTimeoutMS === 0 ||
    (tries > 1 && o.socketTimeoutMS === 0)
  )
    return Infinity;
  const between =
    o.socketTimeoutMS + (o.maxAdaptiveRetries > 0 ? DRIVER_MAX_BACKOFF_MS : 0);
  return (
    tries * (o.serverSelectionTimeoutMS + o.waitQueueTimeoutMS) +
    (tries - 1) * between
  );
};
/**
 * The rule for the cutover tool, after it sets `draining`:
 *  1. wait fenceCutoverWaitMs(client options) = FENCE_VISIBLE_MS + fenceSendMs: every writer has seen `draining`, and any write
 *     that passed the fence earlier has reached the server. With the armed application client (5 s selection, 10 s wait queue,
 *     45 s socket timeout, one retry) this is 2.5 + 2 x 15 + 45 = 77.5 s;
 *  2. poll `$currentOp` ({ allUsers: true, idleSessions: true }, match FENCED_WRITE_OP_MATCH) twice, FENCE_POLL_GAP_MS apart,
 *     and go on only when both polls (and every poll until then) show no such operation;
 *  3. only then set `readonly` or `retired`.
 * Writes that start after step 1 see `draining` and carry the 5 s write timeout. Revoking the app user's write role on the server
 * is the guard that does not depend on any of this.
 */
export const fenceCutoverWaitMs = (o: FenceSendOptions): number =>
  FENCE_VISIBLE_MS + fenceSendMs(o);
export const FENCE_POLL_GAP_MS = 1_000;

/**
 * The options the application's MongoDB client runs with while the fence is armed, resolved by the driver from the URI, the options
 * `MongoService` sets and the bounded wait queue (the URI's own `retryWrites` or `connectTimeoutMS` count, the driver defaults fill the
 * rest). Nothing is connected.
 */
export const appFenceSendOptions = (uri: string): FenceSendOptions => {
  const o = new MongoClient(uri, {
    ...APP_MONGO_DEFAULT_OPTIONS,
    ...ARMED_CLIENT_OPTIONS,
  }).options;
  return {
    waitQueueTimeoutMS: o.waitQueueTimeoutMS,
    serverSelectionTimeoutMS: o.serverSelectionTimeoutMS,
    socketTimeoutMS: o.socketTimeoutMS,
    retryWrites: o.retryWrites,
    maxAdaptiveRetries: o.maxAdaptiveRetries,
  };
};
/**
 * Every write the fence lets through carries the `comment` `{ tag: FENCED_WRITE_COMMENT, caller?: <the caller's own comment> }`.
 * In `$currentOp` match it with FENCED_WRITE_OP_MATCH, or test a comment with isFencedWriteComment.
 */
export const FENCED_WRITE_COMMENT = 'pipeshub:fenced-write';
export const FENCED_WRITE_OP_MATCH = {
  'command.comment.tag': FENCED_WRITE_COMMENT,
};
export const isFencedWriteComment = (c: unknown): boolean =>
  typeof c === 'object' &&
  c !== null &&
  (c as { tag?: unknown }).tag === FENCED_WRITE_COMMENT;
let activeUntil = 0;
// reads can finish out of order: a read that started before the last non-`active` answer must not re-trust `active`
let readSeq = 0;
let lastNotActiveSeq = 0;

/** Tests: forget a trusted `active` answer. */
export const forgetFenceCache = (): void => {
  activeUntil = 0;
  lastNotActiveSeq = 0;
};

/** The fence's mode (a trusted `active` without a read); `unreadable` or `late` when the read failed or came back too late to count. */
async function readFenceMode(
  db: FenceDb,
): Promise<Mode | 'unreadable' | 'late'> {
  if (Date.now() < activeUntil) return 'active';
  const seq = ++readSeq;
  const t0 = process.hrtime.bigint();
  let doc: Awaited<ReturnType<FenceReader['findOne']>>;
  try {
    doc = await withinMs(
      db
        .collection(FENCE_COLLECTION)
        .findOne(
          { _id: 'fence' },
          { readPreference: 'primary', maxTimeMS: FENCE_READ_DEADLINE_MS },
        ),
      FENCE_READ_DEADLINE_MS,
    );
  } catch (e) {
    Logger.getInstance({ service: 'MongoFence' }).error('fence unreadable', {
      error: (e as Error).message,
    });
    return 'unreadable';
  }
  const elapsedMs = Number(process.hrtime.bigint() - t0) / 1e6;
  docstoreMetrics.fenceCheck.observe({}, elapsedMs / 1000);
  // a read that came back late says nothing about now
  if (elapsedMs > FENCE_READ_DEADLINE_MS) return 'late';
  const mode = doc?.mode ?? 'active';
  // only `active` is trusted: `draining` still allows writes, so a cached one would let a write through after a move to `readonly`
  if (mode !== 'active') {
    // every read already started may have been served before the change: none of them may re-trust `active`
    lastNotActiveSeq = readSeq;
    activeUntil = 0;
  } else if (seq > lastNotActiveSeq) activeUntil = Date.now() + trustMs();
  return mode;
}

/**
 * Throws unless writes may proceed; otherwise says which mode allowed it.
 */
export async function assertMongoWritable(
  db: FenceDb,
): Promise<'active' | 'draining'> {
  const mode = await readFenceMode(db);
  if (mode === 'unreadable') {
    docstoreMetrics.fenceRefused.inc({ store: 'mongo', reason: 'unreadable' });
    throw new ServiceUnavailableError(
      'The document store fence could not be read',
    );
  }
  if (mode === 'late') {
    docstoreMetrics.fenceRefused.inc({ store: 'mongo', reason: 'deadline' });
    throw new ServiceUnavailableError('The document store fence read was late');
  }
  if (mode === 'readonly') {
    docstoreMetrics.fenceRefused.inc({ store: 'mongo', reason: 'readonly' });
    throw new DocStoreReadOnlyError();
  }
  if (mode === 'retired') {
    docstoreMetrics.fenceRefused.inc({ store: 'mongo', reason: 'retired' });
    throw new DocStoreFencedError('this store is no longer the live one');
  }
  return mode === 'draining' ? 'draining' : 'active';
}

let installed = false;

/** Whether this process wrapped the driver's writes (`installMongoFence` ran): only then do units of work fence their commits. */
export const mongoFenceInstalled = (): boolean => installed;

let pauseDb: FenceDb | undefined;
/** The database background consumers read the fence from: set by the connection that installed the fence, nowhere else. */
export const setConsumerPauseDb = (db: FenceDb | undefined): void => {
  pauseDb = installed ? db : undefined;
};
export const CONSUMER_PAUSE_POLL_MS = 2_000;

/**
 * Whether background work should hold off: the fence of this process's MongoDB is not `active` (a move is draining or frozen, or the
 * store was moved away). False when the fence is off here, and when it cannot be read (writes are still refused then, as before).
 */
export async function mongoStoreMoving(): Promise<boolean> {
  if (!pauseDb) return false;
  const mode = await readFenceMode(pauseDb);
  return mode === 'draining' || mode === 'readonly' || mode === 'retired';
}

/**
 * Step F3 of a move (the background writers pause): waits while mongoStoreMoving(), so a consumer takes no message whose writes the
 * fence would refuse (a PostgreSQL queue dead-letters it after its attempts, a Redis entry stays pending until a restart). Resolves
 * true when the store is writable again, false as soon as `running()` turns false (the consumer is stopping).
 */
export async function untilMongoWritable(
  running: () => boolean,
  pollMs = CONSUMER_PAUSE_POLL_MS,
): Promise<boolean> {
  let paused = false;
  while (running() && pauseDb) {
    const mode = await readFenceMode(pauseDb);
    if (mode === 'active') break;
    // before a pause, an unreadable fence lets the work go on (its writes are refused anyway); once paused, only `active` ends it
    if (!paused && (mode === 'unreadable' || mode === 'late')) break;
    if (!paused)
      Logger.getInstance({ service: 'MongoFence' }).info(
        'consumer paused: the document store is being moved',
      );
    paused = true;
    await new Promise((r) => setTimeout(r, pollMs));
  }
  if (paused && running())
    Logger.getInstance({ service: 'MongoFence' }).info(
      'consumer resumed: the document store is writable',
    );
  return running();
}

/**
 * The Mongo fence is off unless `DOC_STORE_FENCE=on`. Switching it on makes every collection write read a one-document collection
 * first (an `active` answer is trusted for a short time), so that the cutover tooling can freeze the store. It must be on in every
 * process before a move to PostgreSQL starts: an application that still has Mongo open when the old store is retired would
 * otherwise go on writing to it.
 */
export const mongoFenceArmed = (): boolean =>
  ['on', '1', 'true'].includes(
    (process.env.DOC_STORE_FENCE ?? '').trim().toLowerCase(),
  );

/**
 * Wraps the driver's write methods once per process. Safe to call again. The caller passes the driver's `Collection`
 * class (`mongoose.mongo.Collection`) so that Mongoose stays imported only where the ratchet allows it.
 */
export function installMongoFence(collectionClass: {
  prototype: object;
}): void {
  if (installed || !mongoFenceArmed()) return;
  installed = true;
  const proto = collectionClass.prototype as unknown as Record<
    string,
    (this: DriverCollection, ...a: unknown[]) => Promise<unknown>
  >;
  for (const [method, optsAt] of Object.entries(WRITES)) {
    const original = proto[method];
    if (!original) throw new Error(`driver Collection.${method} not found`);
    proto[method] = async function (
      this: DriverCollection,
      ...args: unknown[]
    ) {
      if (this.collectionName === FENCE_COLLECTION)
        return original.apply(this, args);
      const mode = await assertMongoWritable(this.s.db);
      // the driver sends no `comment` with these two commands, so the cutover could not see them in `$currentOp`
      if (mode === 'draining' && (method === 'drop' || method === 'rename'))
        throw new DocStoreFencedError(
          `${method} cannot be tagged, so it is refused while the store is being moved`,
        );
      // shortcut: filter/doc may be omitted by callers of deleteOne()/deleteMany(); pad so options land at optsAt
      while (args.length < optsAt) args.push(undefined);
      args[optsAt] = fencedWriteOptions(mode, args[optsAt] as WriteOptions);
      return original.apply(this, args);
    };
  }
}

/**
 * A signal that aborts `ms` from now, or when the caller's own does. The driver stops the operation wherever it is (waiting for a
 * server or a connection, or on the socket) and rejects with the reason, which `mapMongoError` answers as a timeout.
 */
export function deadlineSignal(ms: number, caller?: AbortSignal): AbortSignal {
  const own = new AbortController();
  setTimeout(() => {
    own.abort(
      new MongoOperationTimeoutError(`no answer within ${String(ms)} ms`),
    );
  }, ms).unref();
  return caller ? AbortSignal.any([own.signal, caller]) : own.signal;
}

interface WriteOptions {
  maxTimeMS?: number;
  signal?: AbortSignal;
  comment?: unknown;
  session?: { inTransaction(): boolean };
}

/** The options a write the fence let through is sent with: tagged, and bounded while the store is being moved. */
function fencedWriteOptions<O extends WriteOptions>(
  mode: 'active' | 'draining',
  options: O | undefined,
): O {
  const opts = (options ?? {}) as O;
  // inside a transaction the deadline belongs to the transaction, not to a statement; and only a store that is being moved has one
  const bounded =
    mode === 'draining' &&
    opts.maxTimeMS === undefined &&
    !opts.session?.inTransaction();
  const comment = isFencedWriteComment(opts.comment)
    ? opts.comment
    : {
        tag: FENCED_WRITE_COMMENT,
        ...(opts.comment === undefined ? {} : { caller: opts.comment }),
      };
  return {
    ...opts,
    comment,
    ...(bounded
      ? {
          maxTimeMS: WRITE_TIMEOUT_MS,
          signal: deadlineSignal(WRITE_TIMEOUT_MS, opts.signal),
        }
      : {}),
  };
}

/**
 * MongoDB 8's client-level `bulkWrite` (one command over several collections), which the per-collection wrapper above cannot see:
 * it reads the fence and is tagged and bounded as every collection write is. Unfenced when this process did not install the fence.
 */
export async function fencedClientBulkWrite(
  client: MongoClient,
  db: FenceDb,
  models: readonly AnyClientBulkWriteModel<Document>[],
  options: ClientBulkWriteOptions,
): Promise<ClientBulkWriteResult> {
  if (!installed) return client.bulkWrite(models, options);
  const mode = await assertMongoWritable(db);
  return client.bulkWrite(models, fencedWriteOptions(mode, options));
}
