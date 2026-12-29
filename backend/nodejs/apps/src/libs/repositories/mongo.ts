import {
  discardAfterCommit,
  runAfterCommit,
} from '../utils/transaction-follow-up';
import mongoose, { ClientSession } from 'mongoose';
import type { CreateIndexesOptions, Db, Document } from 'mongodb';
import { UniqueConstraintError, VersionConflictError } from './errors';
import {
  FENCE_COLLECTION,
  FENCE_READ_DEADLINE_MS,
  WRITE_TIMEOUT_MS,
  deadlineSignal,
  assertMongoWritable,
  mongoFenceArmed,
  mongoFenceInstalled,
} from './fence';
import {
  GatewayTimeoutError,
  InternalServerError,
  ServiceUnavailableError,
} from '../errors/http.errors';
import { withCause } from '../errors/base.error';
import { currentOrgContext } from '../context/orgContext';
import type { Tx, UnitOfWork } from './uow';

export class MongoTx implements Tx {
  readonly store = 'mongo' as const;
  constructor(readonly session?: ClientSession) {}
}

/** The session behind a `Tx`, for Mongo repositories only. Undefined outside a transaction. */
export const sessionOf = (tx?: Tx): ClientSession | undefined =>
  (tx as MongoTx | undefined)?.session;

/**
 * The org the call acts for, as PostgreSQL's unit of work takes it (`inUnit`): throws when no org or a system context
 * is bound. A method that names no org filters by this one, so another org's id matches nothing.
 */
export const ambientOrgId = (): string => currentOrgContext().orgId as string;

/** The ambient org, refusing an org the caller names that differs from it, as PostgreSQL's `assertOrg` does. */
export function ambientOrgAs(orgId?: string): string {
  const ambient = ambientOrgId();
  if (orgId !== undefined && orgId !== ambient)
    throw new InternalServerError(
      'the organisation of the call differs from the one the unit of work runs as',
    );
  return ambient;
}

/** MaxTimeMSExpired, and WriteConcernTimeout (WriteConcernFailed before MongoDB 8.1). A write concern error carries its code as `.code`. */
const MONGO_TIMEOUT_CODES: ReadonlySet<number> = new Set([50, 64]);

/**
 * Typed form of a Mongo driver error; anything else is returned unchanged.
 * Only the key names are kept for a duplicate, never the values (they can be emails).
 *
 * A timeout (`maxTimeMS`, a write concern wait, a driver-side operation timeout) is a 504, as PostgreSQL's statement timeout is,
 * so callers retry. Unlike PostgreSQL's, it does not always mean nothing was applied: a write concern error, or a
 * client-side timeout, can come after the write applied, unconfirmed. So only idempotent or keyed work may be
 * retried on it.
 */
export function mapMongoError(error: unknown): unknown {
  const e = error as
    | { code?: unknown; name?: unknown; keyPattern?: Record<string, unknown> }
    | null
    | undefined;
  if (e?.code === 11000) {
    return new UniqueConstraintError('Duplicate key', {
      key: Object.keys(e.keyPattern ?? {}).join(','),
    });
  }
  if (e?.name === 'VersionError') {
    return new VersionConflictError('Document was modified concurrently');
  }
  if (
    (typeof e?.code === 'number' && MONGO_TIMEOUT_CODES.has(e.code)) ||
    e?.name === 'MongoOperationTimeoutError'
  ) {
    return withCause(new GatewayTimeoutError('Database timed out'), error);
  }
  return error;
}

/** MongoDB's refusal of a hint that names an index the collection does not have, or whose build is not finished. */
export const isMissingHintIndex = (error: unknown): boolean =>
  error instanceof Error &&
  error.message.includes(
    'hint provided does not correspond to an existing index',
  );

/**
 * Builds one index of a model, or answers at once when it is there. Not `Model.init()`: that waits for every index of
 * the collection, and a new one takes minutes on a large collection, or outlives the driver's socket timeout and leaves
 * `init()` rejected until the process restarts.
 */
export async function buildIndex(
  model: Pick<mongoose.Model<unknown>, 'collection'>,
  [key, options]: readonly [Record<string, 1>, CreateIndexesOptions],
): Promise<void> {
  await model.collection.createIndex(key, options, {});
}

const TRANSIENT_RETRY_MS = 120_000; // the driver's own limit for withTransaction

const labelled = (e: unknown, label: string): boolean =>
  (e as { hasErrorLabel?: (l: string) => boolean }).hasErrorLabel?.(label) ===
  true;

/**
 * COMMIT with a client-side deadline. `maxCommitTimeMS` bounds the server's work, not a stall in front of it, so at the
 * deadline the session is killed on the server (which aborts a transaction that has not committed) before reporting.
 */
export async function commitWithin(
  session: ClientSession,
  ms: number,
): Promise<void> {
  let timer: NodeJS.Timeout | undefined;
  const commit = session.commitTransaction();
  commit.catch(() => undefined);
  const expired = new Promise<'expired'>((resolve) => {
    timer = setTimeout(() => {
      resolve('expired');
    }, ms);
  });
  try {
    if (
      (await Promise.race([commit.then(() => 'done' as const), expired])) ===
      'done'
    )
      return;
  } finally {
    clearTimeout(timer);
  }
  // `db.command`, not `admin().command`: the driver stops only the former on a signal, and a kill left waiting for a server could
  // later abort the next user of this session id
  await mongoose.connection.db
    ?.command(
      {
        killSessions: session.id ? [session.id] : [],
        maxTimeMS: WRITE_TIMEOUT_MS,
      },
      { signal: deadlineSignal(WRITE_TIMEOUT_MS) },
    )
    .catch(() => undefined);
  throw new ServiceUnavailableError(
    'The commit did not finish in time; its outcome is unknown',
  );
}

/**
 * `withTransaction` for an armed fence. Each write was fenced when it was sent, but COMMIT is not a write, and the
 * driver retries an unknown commit result on its own, long after a freeze. So: the fence is read again just before
 * every commit attempt, a commit is retried only for 5 s after it was first sent, and an expired one is reported (its
 * outcome is unknown) instead of being retried. The whole transaction is re-run on a transient error, as the driver does.
 */
async function fencedTransaction<T>(
  session: ClientSession,
  body: () => Promise<T>,
  writes: boolean,
): Promise<T> {
  const started = Date.now();
  const fence = async (): Promise<void> => {
    const db = mongoose.connection.db;
    // no connection: the commit itself will fail
    if (writes && db) await assertMongoWritable(db);
  };
  for (;;) {
    session.startTransaction({ maxCommitTimeMS: WRITE_TIMEOUT_MS });
    let out: T;
    try {
      out = await body();
      await fence();
    } catch (e) {
      await session.abortTransaction().catch(() => undefined);
      if (
        labelled(e, 'TransientTransactionError') &&
        Date.now() - started < TRANSIENT_RETRY_MS
      )
        continue;
      throw e;
    }
    const commitSent = Date.now();
    for (;;) {
      try {
        await commitWithin(session, WRITE_TIMEOUT_MS);
        return out;
      } catch (e) {
        if (
          labelled(e, 'UnknownTransactionCommitResult') &&
          Date.now() - commitSent < WRITE_TIMEOUT_MS
        ) {
          await fence();
          continue;
        }
        if (
          labelled(e, 'TransientTransactionError') &&
          Date.now() - started < TRANSIENT_RETRY_MS
        )
          break;
        throw e;
      }
    }
  }
}

/**
 * Transaction when the deployment is a replica set, otherwise today's
 * non-transactional path (`rsAvailable` is `REPLICA_SET_AVAILABLE`).
 */
export class MongoUnitOfWork implements UnitOfWork {
  constructor(private readonly rsAvailable: boolean) {}

  async run<T>(
    fn: (tx: Tx) => Promise<T>,
    opts?: { readOnly?: boolean },
  ): Promise<T> {
    try {
      if (!this.rsAvailable) {
        return await fn(new MongoTx());
      }
      const session = await mongoose.startSession();
      try {
        // Each attempt starts with nothing registered for after the commit; what the committed one registered runs once.
        const body = (): Promise<T> => {
          discardAfterCommit(session);
          return fn(new MongoTx(session));
        };
        const out =
          !mongoFenceArmed() || !mongoFenceInstalled()
            ? await session.withTransaction(body)
            : await fencedTransaction(session, body, !opts?.readOnly);
        await runAfterCommit(session);
        return out;
      } finally {
        await session.endSession();
      }
    } catch (error) {
      throw mapMongoError(error);
    }
  }
}

/** A driver or Mongoose failure that may pass by itself, such as an election. */
export const isTransientMongoError = (error: unknown): boolean =>
  error instanceof mongoose.mongo.MongoError ||
  // An operation buffered while the connection is down times out as a plain MongooseError.
  (error instanceof mongoose.Error && error.name === 'MongooseError');

/** MongoDB could not be reached, or the connection to it broke. An error the server answered with is not one. */
export const isMongoConnectionLost = (error: unknown): boolean =>
  error instanceof mongoose.mongo.MongoNetworkError ||
  error instanceof mongoose.mongo.MongoServerSelectionError ||
  error instanceof mongoose.mongo.MongoNotConnectedError ||
  error instanceof mongoose.mongo.MongoTopologyClosedError ||
  // An operation Mongoose held back while the connection was down.
  (error instanceof mongoose.Error &&
    error.message.includes('buffering timed out'));

/** The application's MongoDB database, once connected: for repository code that uses the driver directly. */
export const mongoDb = (): Db | undefined => mongoose.connection.db;

/**
 * The default connection for a one-shot operator command, opened on `uri` without building indexes (the migrations own
 * them): its database, and how to close it.
 */
export async function connectMongo(
  uri: string,
  dbName: string,
): Promise<{ db: Db; close: () => Promise<void> }> {
  await mongoose.connect(uri, { dbName, autoIndex: false });
  const db = mongoose.connection.db;
  if (!db) throw new Error('No database connection');
  return { db, close: () => mongoose.disconnect() };
}

/** A connection of its own (the default one untouched), for a command that works on one database through the driver. */
export async function openMongoConnection(
  uri: string,
  dbName: string,
): Promise<{ db: Db; close: () => Promise<void> }> {
  const connection = await mongoose
    .createConnection(uri, { dbName })
    .asPromise();
  const db = connection.db;
  if (!db) throw new Error('No database connection');
  return { db, close: () => connection.close() };
}

/** Whether a string is a well-formed document id for this store. */
export const isValidId = (id: string): boolean =>
  mongoose.Types.ObjectId.isValid(id);

/** The store's own id object for a well-formed id string, for typed schema fields that still need one. */
export const toDriverId = (id: string): mongoose.Types.ObjectId =>
  new mongoose.Types.ObjectId(id);

/**
 * Whether the cutover tooling asked for no new chat turns (fence mode `draining`). Read afresh at each turn's admission (one `_id` read of a one-document
 * collection), so a change is seen by the very next turn; an unreadable fence is not a reason to refuse a turn (the write fence has its own answer).
 */
export async function mongoDrainRequested(): Promise<boolean> {
  let draining: boolean;
  try {
    const doc = await mongoose.connection.db
      ?.collection<{ _id: string; mode?: string }>(FENCE_COLLECTION)
      .findOne(
        { _id: 'fence' },
        {
          readPreference: 'primary',
          maxTimeMS: FENCE_READ_DEADLINE_MS,
          signal: deadlineSignal(FENCE_READ_DEADLINE_MS),
        },
      );
    // every mode but `active` refuses the turn: after `draining` the writes are refused too, so a stream would only fail late
    draining = doc?.mode !== undefined && doc.mode !== 'active';
  } catch {
    draining = false;
  }
  return draining;
}

/**
 * The server's `hello` reply (topology, wire version, clock): read-only, so the store fence has nothing to wrap. The admin
 * commands repository code outside this file sends go through here and `mongoReplicaSetConfig`, so the write lint can tell
 * them from an unfenced write.
 */
export async function mongoHello(
  db: Db | undefined = mongoose.connection.db,
): Promise<Document> {
  if (!db) throw new Error('MongoDB is not connected');
  return db.admin().command({ hello: 1 });
}

/** The replica-set config (`replSetGetConfig`): read-only. A login without the privilege gets a `MongoServerError`. */
export async function mongoReplicaSetConfig(
  db: Db | undefined = mongoose.connection.db,
): Promise<Document> {
  if (!db) throw new Error('MongoDB is not connected');
  return db.admin().command({ replSetGetConfig: 1 });
}
