import { injectable } from 'inversify';
import type { RedisClient } from './redis/connectionProvider.interface';
import { Logger } from './logger.service';
import { OutageLevel } from '../utils/outage-level';

import { RedisCacheError } from '../errors/redis.errors';
import { CacheOptions, RedisConfig } from '../types/redis.types';
import {
  defaultRedisMode,
  getRedisProvider,
} from './redis/connectionProviderFactory';
import { redisConnectionConfigFromHostPort } from './redis/connectionConfig';
import { IRedisConnectionProvider } from './redis/connectionProvider.interface';
import { ICacheService } from './cache/cacheService.interface';
import { PostgresCacheService } from './cache/postgresCache.service';

@injectable()
export class RedisService implements ICacheService {
  private client!: RedisClient;
  private connected = false;
  private readonly outage = new OutageLevel();
  private readonly logger: Logger;
  private readonly defaultTTL = 3600; // 1 hour
  private readonly keyPrefix: string;
  private readonly config: RedisConfig;

  constructor(config: RedisConfig, logger: Logger) {
    this.config = config;
    this.logger = logger;
    const provider = getRedisProvider(
      redisConnectionConfigFromHostPort({
        host: this.config.host,
        port: this.config.port,
        username: this.config.username,
        password: this.config.password,
        db: this.config.db,
        tls: this.config.tls,
      }),
    );
    // REDIS_KEY_NAMESPACE is applied here, not as an ioredis
    // `keyPrefix`, so it also covers `SCAN`/pattern-based lookups.
    this.keyPrefix = provider.keyNamespace
      ? `${provider.keyNamespace}:${config.keyPrefix ?? 'app:'}`
      : (config.keyPrefix ?? 'app:');
    this.initializeClient(provider);
  }

  private initializeClient(provider: IRedisConnectionProvider): void {
    // A dedicated, non-shared client (never the provider's `getClient()`):
    // this instance owns its own connect/error/ready lifecycle and is
    // `disconnect()`-ed independently of every other Redis-backed feature
    // in the process.
    this.client = provider.createClient({
      connectTimeoutMs: this.config.connectTimeout,
      maxRetriesPerRequest: this.config.maxRetriesPerRequest,
      enableOfflineQueue: this.config.enableOfflineQueue,
    });

    this.client.on('connect', () => {
      this.connected = true;
      this.logger.info('Redis client connected');
    });

    // The client reconnects by itself, reporting each failed attempt: a WARNING each, one ERROR if it stays down.
    this.client.on('error', (error) => {
      this.connected = false;
      this.logger[this.outage.failed()]('Redis client error', {
        error,
        down_ms: this.outage.downMs(),
      });
    });

    this.client.on('ready', () => {
      this.outage.recovered();
      this.logger.info('Redis client ready');
    });
  }

  async disconnect(): Promise<void> {
    // Evicted before the quit, not after: this instance is shared between
    // containers (see getSharedRedisService), and both dispose paths call
    // disconnect(). Whichever disposes first would otherwise leave a dead
    // client in the shared map for the other container to keep using.
    evictSharedRedisService(this);
    try {
      await this.client.quit();
      this.connected = false;
      this.logger.info('Redis client disconnected');
    } catch (error) {
      this.logger.error('Error disconnecting Redis client', { error });
    }
  }
  isConnected(): boolean {
    return this.connected;
  }

  /**
   * Whether `other` describes the same connection this instance was built
   * for. Kept as a method rather than exposing the credentials so nothing
   * has to read them back out to make the comparison.
   */
  matchesConnection(other: RedisConfig): boolean {
    return (
      this.config.username === other.username &&
      this.config.password === other.password &&
      (this.config.tls ?? false) === (other.tls ?? false)
    );
  }

  private buildKey(key: string, namespace?: string): string {
    const namespacePrefix =
      namespace !== undefined && namespace !== '' ? `${namespace}:` : '';
    return `${this.keyPrefix}${namespacePrefix}${key}`;
  }

  async get<T>(key: string, options: CacheOptions = {}): Promise<T | null> {
    try {
      const fullKey = this.buildKey(key, options.namespace);
      const value = await this.client.get(fullKey);

      if (value === null) {
        return null;
      }

      return JSON.parse(value) as T;
    } catch (error) {
      throw new RedisCacheError('Failed to get cached value', {
        key,
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async set(
    key: string,
    value: unknown,
    options: CacheOptions = {},
  ): Promise<void> {
    try {
      const fullKey = this.buildKey(key, options.namespace);
      const serializedValue = JSON.stringify(value);
      const ttl = options.ttl ?? this.defaultTTL;

      await this.client.set(fullKey, serializedValue, 'EX', ttl);
    } catch (error) {
      throw new RedisCacheError('Failed to set cached value', {
        key,
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async delete(key: string, options: CacheOptions = {}): Promise<void> {
    try {
      const fullKey = this.buildKey(key, options.namespace);
      await this.client.del(fullKey);
    } catch (error) {
      throw new RedisCacheError('Failed to delete cached value', {
        key,
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async take<T>(key: string, options: CacheOptions = {}): Promise<T | null> {
    try {
      // GETDEL: the read and the delete are one command, so a value is given to one caller only.
      const value = await this.client.getdel(
        this.buildKey(key, options.namespace),
      );
      return value === null ? null : (JSON.parse(value) as T);
    } catch (error) {
      throw new RedisCacheError('Failed to take cached value', {
        key,
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  async setIfAbsent(
    key: string,
    value: unknown,
    options: CacheOptions = {},
  ): Promise<boolean> {
    try {
      const result = await this.client.set(
        this.buildKey(key, options.namespace),
        JSON.stringify(value),
        'EX',
        options.ttl ?? this.defaultTTL,
        'NX',
      );
      return result === 'OK';
    } catch (error) {
      throw new RedisCacheError('Failed to set cached value', {
        key,
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }

  /** Adds `by` (one when not given) to a counter and returns it. */
  async increment(
    key: string,
    options: CacheOptions & { by?: number } = {},
  ): Promise<number> {
    try {
      const fullKey = this.buildKey(key, options.namespace);
      const result =
        options.by === undefined
          ? await this.client.incr(fullKey)
          : await this.client.incrby(fullKey, options.by);

      if (options.ttl !== undefined) {
        await this.client.expire(fullKey, options.ttl);
      }

      return result;
    } catch (error) {
      throw new RedisCacheError('Failed to increment value', {
        key,
        error: error instanceof Error ? error.message : 'Unknown error',
      });
    }
  }
}

// --- Process-level shared instance (R11) ------------------------------------
//
// `RedisService` opens its own dedicated client, and both the auth and
// token-manager containers used to build one each -- two connections doing
// identical session/cache traffic, and on Redis Cluster two full topology
// clients with a socket to every node. Cached by connection identity so the
// common case (both containers reading the same stored Redis config)
// collapses onto one instance.

const cacheServices = new Map<string, RedisService>();

/**
 * A cache in this process's memory, for `REDIS_MODE=inprocess` (one process, no database either: tests, a local run).
 * Holds sessions, the SAML desktop hand-off and the e-mail rate-limit counters, all lost on a restart. Not shared
 * between processes: do not run two API replicas on it. `REDIS_MODE=postgres` uses PostgresCacheService instead.
 */
export class InProcessCacheService implements ICacheService {
  private readonly entries = new Map<
    string,
    { value: string; expiresAt: number }
  >();
  private readonly defaultTTL = 3600;
  private connected = true;

  private key(key: string, namespace?: string): string {
    return namespace !== undefined && namespace !== ''
      ? `${namespace}:${key}`
      : key;
  }

  private live(key: string): { value: string; expiresAt: number } | undefined {
    const e = this.entries.get(key);
    if (e !== undefined && e.expiresAt <= Date.now()) {
      this.entries.delete(key);
      return undefined;
    }
    return e;
  }

  private lastSweep = Number.NEGATIVE_INFINITY;

  private sweep(): void {
    const now = Date.now();
    // a full scan on every write would block the event loop once the map is large: at most one scan a minute
    if (this.entries.size < 1000 || now - this.lastSweep < 60_000) return;
    this.lastSweep = now;
    for (const [k, e] of this.entries)
      if (e.expiresAt <= now) this.entries.delete(k);
  }

  get<T>(key: string, options: CacheOptions = {}): Promise<T | null> {
    const e = this.live(this.key(key, options.namespace));
    return Promise.resolve(e === undefined ? null : (JSON.parse(e.value) as T));
  }

  set(key: string, value: unknown, options: CacheOptions = {}): Promise<void> {
    this.sweep();
    this.entries.set(this.key(key, options.namespace), {
      value: JSON.stringify(value),
      expiresAt: Date.now() + (options.ttl ?? this.defaultTTL) * 1000,
    });
    return Promise.resolve();
  }

  delete(key: string, options: CacheOptions = {}): Promise<void> {
    this.entries.delete(this.key(key, options.namespace));
    return Promise.resolve();
  }

  take<T>(key: string, options: CacheOptions = {}): Promise<T | null> {
    const k = this.key(key, options.namespace);
    const e = this.live(k);
    this.entries.delete(k);
    return Promise.resolve(e === undefined ? null : (JSON.parse(e.value) as T));
  }

  setIfAbsent(
    key: string,
    value: unknown,
    options: CacheOptions = {},
  ): Promise<boolean> {
    // Serialized before the check, so nothing runs between the check and the write.
    const serialized = JSON.stringify(value);
    const k = this.key(key, options.namespace);
    if (this.live(k) !== undefined) return Promise.resolve(false);
    this.sweep();
    this.entries.set(k, {
      value: serialized,
      expiresAt: Date.now() + (options.ttl ?? this.defaultTTL) * 1000,
    });
    return Promise.resolve(true);
  }

  /** INCR whose expiry is set when the counter is created; later increments do not extend it (RedisService.increment refreshes the TTL on every call). */
  increment(
    key: string,
    options: CacheOptions & { by?: number } = {},
  ): Promise<number> {
    this.sweep();
    const k = this.key(key, options.namespace);
    const e = this.live(k);
    const next = (e === undefined ? 0 : Number(e.value)) + (options.by ?? 1);
    this.entries.set(k, {
      value: String(next),
      // No ttl: no expiry, as RedisService.increment (INCR alone sets none). A finite expiry is fixed when the counter is created, but a
      // counter that has none takes the first ttl it is given, as EXPIRE on a key without one does in Redis.
      expiresAt:
        e?.expiresAt !== undefined && Number.isFinite(e.expiresAt)
          ? e.expiresAt
          : options.ttl === undefined
            ? Number.POSITIVE_INFINITY
            : Date.now() + options.ttl * 1000,
    });
    return Promise.resolve(next);
  }

  disconnect(): Promise<void> {
    this.connected = false;
    this.entries.clear();
    return Promise.resolve();
  }

  isConnected(): boolean {
    return this.connected;
  }
}

let inProcessCache: InProcessCacheService | undefined;
let postgresCache: PostgresCacheService | undefined;

/** True when no Redis server is configured: `REDIS_MODE` is `postgres` or `inprocess`, or both the key-value store and the broker are PostgreSQL. */
export function usesInProcessCache(
  env: NodeJS.ProcessEnv = process.env,
): boolean {
  // `postgres` and `inprocess` both mean no Redis server; any other value names one (standalone, cluster, an edition's)
  const mode = defaultRedisMode(env).toLowerCase();
  return mode === 'inprocess' || mode === 'postgres';
}

/**
 * Endpoint identity only. Credentials are deliberately NOT part of the key:
 * hashing them here protected nothing (the cached `RedisService` retains the
 * cleartext config for its lifetime, so an attacker who can read this map can
 * already read the password through its value), while a plain SHA-256 over a
 * password is what `js/insufficient-password-hash` flags. A KDF would be
 * absurd on a cache lookup. Credential differences are caught by comparing
 * against the cached instance instead — see `getSharedRedisService`.
 */
function endpointKey(config: RedisConfig): string {
  return JSON.stringify([
    config.host,
    config.port,
    config.db ?? 0,
    config.keyPrefix ?? 'app:',
  ]);
}

/** True when the cache is in PostgreSQL: `REDIS_MODE=postgres`, or the key-value store and the broker both PostgreSQL. */
export function usesPostgresCache(): boolean {
  return defaultRedisMode().toLowerCase() === 'postgres';
}

export function getSharedRedisService(
  config: RedisConfig,
  logger: Logger,
): ICacheService {
  if (usesPostgresCache()) {
    // shared by every API process and kept across a restart, as Redis is: a restart does not sign everyone out
    if (!postgresCache?.isConnected())
      postgresCache = new PostgresCacheService(config.keyPrefix ?? 'app:');
    return postgresCache;
  }
  if (usesInProcessCache()) {
    if (!inProcessCache?.isConnected())
      inProcessCache = new InProcessCacheService();
    return inProcessCache;
  }
  const key = endpointKey(config);
  const existing = cacheServices.get(key);
  // Same endpoint is not the same connection: a cached instance built with
  // different credentials or TLS must not be handed out, or the second caller
  // silently inherits the first one's authenticated client. The comparison
  // lives on the instance so its credentials are never copied back out.
  if (existing?.matchesConnection(config)) {
    return existing;
  }
  const service = new RedisService(config, logger);
  cacheServices.set(key, service);
  return service;
}

/**
 * Drop a disconnected instance so the next caller builds a live one rather
 * than inheriting a closed client.
 */
function evictSharedRedisService(service: RedisService): void {
  for (const [key, cached] of cacheServices) {
    if (cached === service) {
      cacheServices.delete(key);
      return;
    }
  }
}

/** Test-only: drop the shared instances between test cases. */
export function resetSharedRedisServices(): void {
  cacheServices.clear();
}
