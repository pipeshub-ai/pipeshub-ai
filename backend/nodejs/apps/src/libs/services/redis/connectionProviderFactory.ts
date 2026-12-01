/**
 * Factory + process-level singleton registry for `IRedisConnectionProvider`.
 *
 * An extension repo adds MemoryDB support entirely through this module's
 * extension points, with zero changes to any file in this package:
 *
 * 1. Implement `IRedisConnectionProvider` (or extend `ClusterRedisProvider`).
 * 2. Call `RedisConnectionProviderFactory.register('memorydb', (config) => new MemoryDBProvider(config))`
 *    at import time.
 * 3. Set `REDIS_PROVIDER_MODULE=@pipeshub-ee/redis-memorydb-provider` (or any
 *    module resolvable from this process) and `REDIS_MODE=memorydb`.
 */
import {
  RedisConnectionConfig,
  redisConnectionConfigFromEnv,
} from './connectionConfig';
import type { Cluster } from 'ioredis';
import { ClusterRedisProvider } from './clusterRedisProvider';
import {
  IRedisConnectionProvider,
  RedisClient,
} from './connectionProvider.interface';
import { StandaloneRedisProvider } from './standaloneRedisProvider';
import { NoRedisProvider } from './noRedisProvider';
import { Logger } from '../logger.service';

const logger = Logger.getInstance({ service: 'redis-provider-factory' });

/**
 * `REDIS_MODE`, or `postgres` when the key-value store and the broker are both PostgreSQL (nothing then needs a Redis server).
 * `postgres` and `inprocess` name deployments with no Redis: the provider they give out refuses to open a connection.
 */
export function defaultRedisMode(env: NodeJS.ProcessEnv = process.env): string {
  const explicit = env.REDIS_MODE;
  if (explicit) return explicit;
  if (
    (env.KV_STORE_TYPE ?? '').toLowerCase() === 'postgres' &&
    (env.MESSAGE_BROKER ?? '').toLowerCase() === 'postgres'
  )
    return 'postgres';
  return 'standalone';
}

type ProviderCtor = (config: RedisConnectionConfig) => IRedisConnectionProvider;

export class RedisConnectionProviderFactory {
  private static registry = new Map<string, ProviderCtor>();
  private static discoveredModules = new Set<string>();

  static register(mode: string, providerFactory: ProviderCtor): void {
    this.registry.set(mode, providerFactory);
  }

  static registeredModes(): string[] {
    return Array.from(this.registry.keys()).sort();
  }

  /** Synchronous creation for the common case: OSS modes are registered eagerly below. */
  static create(
    config?: RedisConnectionConfig,
    mode?: string,
  ): IRedisConnectionProvider {
    const resolvedConfig = config ?? redisConnectionConfigFromEnv();
    const resolvedMode = mode ?? defaultRedisMode();

    const providerFactory = this.registry.get(resolvedMode);
    if (!providerFactory) {
      throw new Error(
        `Unknown REDIS_MODE '${resolvedMode}'; registered modes: ` +
          `${this.registeredModes().join(', ')}. If this mode ships in an extension ` +
          'module, call ensureProviderModuleLoaded() during app bootstrap ' +
          'before creating the provider.',
      );
    }

    // Credentials over an unauthenticated channel (CWE-295). TLS with
    // verification off is encrypted but *unauthenticated*: any MITM can
    // present a self-signed cert, terminate the session, and harvest the
    // password. Enforced here rather than in each provider so every
    // implementation -- including one registered by an extension repo -- is covered.
    if (
      resolvedConfig.tls &&
      !resolvedConfig.tlsRejectUnauthorized &&
      (resolvedConfig.password || resolvedConfig.username)
    ) {
      throw new Error(
        'REDIS_TLS_REJECT_UNAUTHORIZED=false with Redis credentials set: the ' +
          'connection would be encrypted but not authenticated, so the password ' +
          'is exposed to anyone who can intercept it. Point REDIS_TLS_CA_PATH at ' +
          'the CA that signed your Redis certificate instead of disabling ' +
          'verification.',
      );
    }

    if (resolvedMode !== 'standalone' && resolvedConfig.db) {
      throw new Error(
        'REDIS_DB is not supported outside standalone mode ' +
          `(REDIS_MODE=${resolvedMode}); use REDIS_KEY_NAMESPACE for deployment ` +
          'isolation instead.',
      );
    }

    return providerFactory(resolvedConfig);
  }

  /**
   * Import `REDIS_PROVIDER_MODULE` so an extension provider can self-register (R10).
   * Node has no dependency-free entry-point mechanism equivalent to Python's
   * `importlib.metadata.entry_points`, so this single env-driven hook is the
   * only discovery path; call it once during app bootstrap (`preInit`)
   * before any Redis-backed service is constructed.
   */
  static async ensureProviderModuleLoaded(): Promise<void> {
    const moduleName = process.env.REDIS_PROVIDER_MODULE;
    if (!moduleName || this.discoveredModules.has(moduleName)) {
      return;
    }
    // Same lazy semantics as the Python factory: the module's only job is to
    // register REDIS_MODE, so skip it when that mode is already registered
    // (e.g. an edition switch imported the provider). The Docker image runs
    // Node and Python from one .env, so this value is often a Python dotted
    // path that Node could never resolve.
    const mode = process.env.REDIS_MODE ?? 'standalone';
    if (this.registry.has(mode)) {
      return;
    }
    this.discoveredModules.add(moduleName);
    try {
      await import(moduleName);
      logger.info(`Loaded Redis provider module '${moduleName}'`);
    } catch (error) {
      logger.error(`Failed to import REDIS_PROVIDER_MODULE '${moduleName}'`, {
        error,
      });
    }
  }

  /** Test-only: drop registrations added by a test so later tests are isolated. */
  static resetForTests(modes: string[]): void {
    for (const mode of modes) {
      this.registry.delete(mode);
    }
    this.discoveredModules.clear();
  }
}

// --- Process-level singleton accessor (R11) ---------------------------------
//
// Every Redis-backed service in Node today constructs its own client
// independently (RedisService, RedisDistributedKeyValueStore, redis-streams
// producer/consumer/admin). Cache by config fingerprint so the common case
// -- every caller sharing the same REDIS_* env -- collapses onto one
// provider (and, on cluster, one connection to every node) per process.

const providerCache = new Map<string, IRedisConnectionProvider>();

function fingerprint(config: RedisConnectionConfig, mode: string): string {
  // Every field consumed by StandaloneRedisProvider.connectionOptions() /
  // ClusterRedisProvider.clusterOptions() must be here: two configs that
  // differ in any of these need distinct provider instances, or the second
  // caller silently reuses the first caller's connections (wrong creds/TLS).
  return JSON.stringify([
    mode,
    config.host,
    config.port,
    config.username,
    config.password,
    config.tls,
    config.tlsRejectUnauthorized,
    config.tlsCaPath,
    config.db,
    config.keyNamespace,
    config.connectTimeoutMs,
    config.clusterEndpoints,
    config.scaleReads,
  ]);
}

export function getRedisProvider(
  config?: RedisConnectionConfig,
  mode?: string,
): IRedisConnectionProvider {
  const resolvedConfig = config ?? redisConnectionConfigFromEnv();
  const resolvedMode = mode ?? defaultRedisMode();
  const key = fingerprint(resolvedConfig, resolvedMode);

  const existing = providerCache.get(key);
  if (existing) {
    return existing;
  }
  const provider = RedisConnectionProviderFactory.create(
    resolvedConfig,
    resolvedMode,
  );
  providerCache.set(key, provider);
  return provider;
}

const preparedProviders = new WeakSet<IRedisConnectionProvider>();

/**
 * `getRedisProvider()` plus a one-time `await provider.prepare()` (F1).
 *
 * Use this from any async startup path -- `app.ts` calls it immediately
 * after `ensureProviderModuleLoaded()` and before
 * `loadConfigurationManagerConfig()` builds the KV store, so an extension provider
 * with rotating credentials (MemoryDB IAM tokens -- R21) resolves them
 * before the first client is built. Sync call sites can keep using
 * `getRedisProvider()`; both share the same cached instance either way.
 */
export async function getPreparedRedisProvider(
  config?: RedisConnectionConfig,
  mode?: string,
): Promise<IRedisConnectionProvider> {
  const provider = getRedisProvider(config, mode);
  if (!preparedProviders.has(provider)) {
    await provider.prepare();
    preparedProviders.add(provider);
  }
  return provider;
}

/**
 * Close every provider this process built, releasing their connections.
 * Call once from application shutdown -- without it the shared clients (and,
 * on cluster, a socket to every node) stay open for the process's lifetime
 * and can keep the event loop alive past `stop()`.
 */
export async function closeAllRedisProviders(): Promise<void> {
  const providers = Array.from(providerCache.values());
  providerCache.clear();
  await Promise.all(
    providers.map(async (provider) => {
      try {
        await provider.close();
      } catch (error) {
        logger.warn('Error closing Redis provider during shutdown', { error });
      }
    }),
  );
}

/**
 * Start-up check of the main Redis, which holds the key-value store, broker
 * streams, leases and counters (caches may move to `REDIS_CACHE_URL`). Same
 * rules as Python's `replay_set.check_eviction_policy`: `allkeys-*` can drop
 * stored configuration and queued events (their keys have no TTL), so it
 * throws; `volatile-*` only evicts expiring keys and is a warning. Reads
 * `INFO memory` because managed Redis often blocks `CONFIG GET`; a Redis that
 * cannot be read is not a reason to stop.
 */
async function withDeadline<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer: NodeJS.Timeout | undefined;
  try {
    return await Promise.race([
      work,
      new Promise<never>((_, reject) => {
        timer = setTimeout(
          () => reject(new Error('Redis did not answer in time')),
          ms,
        );
      }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

export async function checkRedisEvictionPolicy(
  provider: IRedisConnectionProvider,
  deadlineMs = 10_000,
): Promise<void> {
  if (provider instanceof NoRedisProvider) {
    return;
  }
  const policies: string[] = [];
  try {
    const client = provider.getClient();
    let nodes: RedisClient[] = [client];
    if (provider.isCluster) {
      // An untargeted INFO reaches one node, and any primary can hold any key. `nodes()` is the cached
      // topology, empty until the cluster has connected; an empty list is unreadable, never safe.
      const cluster = client as Cluster;
      // With every endpoint down the ping never settles; start-up must not wait out the outage.
      if (cluster.status !== 'ready') {
        await withDeadline(cluster.ping(), deadlineMs);
      }
      nodes = cluster.nodes('master');
      if (nodes.length === 0)
        throw new Error('Redis Cluster reported no primaries');
    }
    // Each primary on its own, with its own deadline: one that fails or hangs must not hide another's answer.
    const reads = await Promise.allSettled(
      nodes.map((node) => withDeadline(node.info('memory'), deadlineMs)),
    );
    const failed = reads.filter((r) => r.status === 'rejected').length;
    if (failed > 0) {
      logger.warn('Redis eviction policy not read', { nodes: failed });
    }
    for (const read of reads) {
      if (read.status === 'fulfilled') {
        policies.push(
          /^maxmemory_policy:(\S+)/m.exec(read.value)?.[1]?.toLowerCase() ?? '',
        );
      }
    }
  } catch (error) {
    logger.warn('Redis eviction policy not read', {
      error: (error as Error).name,
    });
    return;
  }
  const unsafe = policies.filter((p) => p && p !== 'noeviction');
  const policy =
    unsafe.find((p) => p.startsWith('allkeys-')) ?? unsafe[0] ?? '';
  if (policy.startsWith('allkeys-')) {
    throw new Error(
      `Redis maxmemory-policy is '${policy}' on the Redis that holds the ` +
        'key-value store, broker streams, leases and counters: it can drop ' +
        "stored configuration and queued events. Set it to 'noeviction' (or a " +
        'volatile-* policy), and put caches on their own Redis with ' +
        'REDIS_CACHE_URL if they need an evicting policy.',
    );
  }
  if (policy) {
    logger.warn(
      `Redis maxmemory-policy is '${policy}': Redis may evict leases and ` +
        "other expiring keys under memory pressure. Use 'noeviction'.",
    );
  }
}

/** Test-only: drop cached singleton providers between test cases. */
export function resetRedisProviderRegistry(): void {
  providerCache.clear();
}

// Self-registration: importing this factory module is enough for both OSS modes.
RedisConnectionProviderFactory.register(
  'standalone',
  (config) => new StandaloneRedisProvider(config),
);
RedisConnectionProviderFactory.register(
  'cluster',
  (config) => new ClusterRedisProvider(config),
);
// No Redis server: nothing to connect to, and a clear refusal if something tries.
RedisConnectionProviderFactory.register(
  'postgres',
  (config) => new NoRedisProvider(config, 'postgres'),
);
RedisConnectionProviderFactory.register(
  'inprocess',
  (config) => new NoRedisProvider(config, 'inprocess'),
);
