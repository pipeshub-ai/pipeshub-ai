import type { EtcdAuthAdmin } from './etcd-auth';
import { DistributedKeyValueStore, WriteGuard } from './keyValueStore';
import { ConfigStoreUnavailable } from '../errors/encryption.errors';

/** How long one store call may take before the request answers 503 instead of hanging (a paused store never answers). */
export const DEFAULT_KV_OPERATION_TIMEOUT_MS = 5000;

/** A listing walks the whole store (or a directory of it), so it gets this many times the per-call deadline. */
export const KV_LIST_TIMEOUT_FACTOR = 6;

export const kvOperationTimeoutMs = (): number => {
  const parsed = Number(process.env.KV_OPERATION_TIMEOUT_MS);
  return Number.isFinite(parsed) && parsed > 0
    ? parsed
    : DEFAULT_KV_OPERATION_TIMEOUT_MS;
};

const UNREACHABLE_CODES = new Set([
  'ECONNREFUSED',
  'ECONNRESET',
  'ECONNABORTED',
  'ETIMEDOUT',
  'EPIPE',
  'ENOTFOUND',
  'EAI_AGAIN',
  'EHOSTUNREACH',
  'ENETUNREACH',
  'ENETDOWN',
  'CONNECTION_REFUSED',
]);

// A client that lost, or never made, its connection: ioredis, node-redis, pg and etcd3 (gRPC) each word it their own way.
const UNREACHABLE_MESSAGE =
  /connection is closed|connection closed|connection terminated|stream isn't writeable|reached the max retries per request|connection timeout|connect etimedout|connect econnrefused|no connection established|not connected|client has encountered a connection error|timeout exceeded when trying to connect|the database system is (starting up|shutting down)|terminating connection|unavailable|deadline exceeded|socket (hang up|closed)|failed to connect|circuit breaker is open/i;

// Redis answers these while it loads its data or its cluster has no quorum: the store is up but cannot serve yet.
const UNREACHABLE_REDIS_REPLY = /^(LOADING|CLUSTERDOWN|MASTERDOWN|TRYAGAIN)\b/;

// gRPC: UNAVAILABLE (14), DEADLINE_EXCEEDED (4). Postgres: class 08 (connection), 57P0x (shutdown), 53300 (too many),
// 57014 (cancelled: statement_timeout).
const isUnreachableCode = (code: unknown): boolean => {
  if (typeof code === 'number') return code === 14 || code === 4;
  if (typeof code !== 'string') return false;
  return (
    UNREACHABLE_CODES.has(code) ||
    /^08/.test(code) ||
    /^57P0[1-3]$/.test(code) ||
    code === '53300' ||
    code === '57014'
  );
};

/** Whether `error` (or what it wraps) says the store could not be reached. Our own errors (a conflict, a missing key) never do. */
export const isStoreUnreachable = (error: unknown, depth = 0): boolean => {
  if (error instanceof ConfigStoreUnavailable) return true;
  if (typeof error !== 'object' || error === null || depth > 3) return false;
  const e = error as {
    code?: unknown;
    message?: unknown;
    name?: unknown;
    errors?: unknown;
    cause?: unknown;
  };
  if (isUnreachableCode(e.code)) return true;
  // etcd3 stops sending after repeated failures (cockatiel) and says so with this flag.
  if (
    e.name === 'MaxRetriesPerRequestError' ||
    (e as { isBrokenCircuitError?: unknown }).isBrokenCircuitError === true
  )
    return true;
  if (
    Array.isArray(e.errors) &&
    e.errors.some((x) => isStoreUnreachable(x, depth + 1))
  )
    return true;
  if (e.cause !== undefined && isStoreUnreachable(e.cause, depth + 1))
    return true;
  return (
    typeof e.message === 'string' &&
    (UNREACHABLE_MESSAGE.test(e.message) ||
      UNREACHABLE_REDIS_REPLY.test(e.message))
  );
};

/** Settles with `work`, or fails with `timedOut` after `ms`; the late result of a timed-out call is dropped. */
const withDeadline = <R>(
  work: Promise<R>,
  ms: number,
  onTimeout: () => Error,
): Promise<R> =>
  new Promise<R>((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(onTimeout());
    }, ms);
    work.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error: unknown) => {
        clearTimeout(timer);
        // eslint-disable-next-line @typescript-eslint/prefer-promise-reject-errors -- passed on as it came: the caller translates it
        reject(error);
      },
    );
  });

/**
 * Wraps a store so that an unreachable store answers `ConfigStoreUnavailable` (503) and a store that does not answer
 * within `KV_OPERATION_TIMEOUT_MS` does the same, instead of a 500 or a request that hangs. Only the calls that read or
 * write: `watchKey` is long-lived and `healthCheck` has its own answer. Anything else the store throws is passed on.
 */
export class OutageGuardedKeyValueStore<
  T,
> implements DistributedKeyValueStore<T> {
  constructor(
    private readonly inner: DistributedKeyValueStore<T>,
    private readonly timeoutMs: () => number = kvOperationTimeoutMs,
  ) {}

  private async call<R>(
    key: string | undefined,
    run: () => Promise<R>,
    deadlineFactor = 1,
  ): Promise<R> {
    let started: Promise<R>;
    try {
      started = run();
    } catch (error) {
      throw this.translate(key, error);
    }
    try {
      return await withDeadline(
        started,
        this.timeoutMs() * deadlineFactor,
        () => new ConfigStoreUnavailable(key, { timedOut: true }),
      );
    } catch (error) {
      throw this.translate(key, error);
    }
  }

  private translate(key: string | undefined, error: unknown): unknown {
    if (error instanceof ConfigStoreUnavailable) return error;
    return isStoreUnreachable(error)
      ? new ConfigStoreUnavailable(key, { cause: error })
      : error;
  }

  createKey(key: string, value: T): Promise<void> {
    return this.call(key, () => this.inner.createKey(key, value));
  }
  updateValue(key: string, value: T): Promise<void> {
    return this.call(key, () => this.inner.updateValue(key, value));
  }
  getKey(key: string): Promise<T | null> {
    return this.call(key, () => this.inner.getKey(key));
  }
  deleteKey(key: string): Promise<void> {
    return this.call(key, () => this.inner.deleteKey(key));
  }
  getAllKeys(): Promise<string[]> {
    return this.call(
      undefined,
      () => this.inner.getAllKeys(),
      KV_LIST_TIMEOUT_FACTOR,
    );
  }
  watchKey(key: string, callback: (value: T | null) => void): Promise<void> {
    return this.inner.watchKey(key, callback);
  }
  listKeysInDirectory(directory: string): Promise<string[]> {
    return this.call(
      directory,
      () => this.inner.listKeysInDirectory(directory),
      KV_LIST_TIMEOUT_FACTOR,
    );
  }
  compareAndSet(
    key: string,
    expectedValue: T | null,
    newValue: T,
    guard?: WriteGuard<T>,
  ): Promise<boolean> {
    return this.call(key, () =>
      this.inner.compareAndSet(key, expectedValue, newValue, guard),
    );
  }
  compareAndDelete(
    key: string,
    expectedValue: T,
    guard?: WriteGuard<T>,
  ): Promise<boolean> {
    return this.call(key, () =>
      this.inner.compareAndDelete(key, expectedValue, guard),
    );
  }
  setWithExpiry(key: string, value: T, ttlSeconds: number): Promise<void> {
    return this.call(key, () =>
      this.inner.setWithExpiry(key, value, ttlSeconds),
    );
  }
  healthCheck(): Promise<boolean> {
    return this.inner.healthCheck();
  }
  authAdmin(): EtcdAuthAdmin | null {
    return this.inner.authAdmin?.() ?? null;
  }
  publishCacheInvalidation(key: string): Promise<void> {
    // A store with no cache to tell (the service checked for the method before it was wrapped) has nothing to publish.
    if (typeof this.inner.publishCacheInvalidation !== 'function')
      return Promise.resolve();
    return this.call(key, () => this.inner.publishCacheInvalidation(key));
  }
}
