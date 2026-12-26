import { Etcd3 } from 'etcd3';
import { etcdCredentials, type EtcdTlsFiles } from '../etcd-tls';
import { redisKvNames, type RedisKvNames } from '../providers/redisKvNames';
import { withCause } from '../../errors/base.error';
import { Logger } from '../../services/logger.service';
import { getRedisProvider } from '../../services/redis/connectionProviderFactory';
import { redisConnectionConfigFromHostPort } from '../../services/redis/connectionConfig';
import type {
  IRedisConnectionProvider,
  RedisClient,
} from '../../services/redis/connectionProvider.interface';

export interface MigrationConfig {
  etcd: {
    host: string;
    port: number;
    dialTimeout?: number;
    tls?: EtcdTlsFiles;
  };
  redis: {
    host: string;
    port: number;
    username?: string;
    password?: string;
    db?: number;
    tls?: boolean;
    keyPrefix?: string;
  };
}

export interface MigrationResult {
  success: boolean;
  migratedKeys: string[];
  failedKeys: string[];
  skippedKeys: string[];
  error?: string;
  /** Keys where Redis holds another value than etcd: nothing is copied over them. */
  conflicts?: string[];
}

// Migration flag key (redisKvNames adds the namespace and the prefix)
export const MIGRATION_FLAG_KEY = '/migrations/etcd_to_redis';
/**
 * Keys a service makes for itself when it starts, where either store's value serves: a parse pod on Redis can make one
 * before the copy runs. Copied where Redis lacks it (jobs and holds in Redis are filed under digests made with the
 * spend guard's key), but a difference in one, or one in Redis alone, is no difference between the stores.
 * contracts/deployment/generated-keys.json lists them; a test keeps the two equal.
 */
export const GENERATED_KEYS: readonly string[] = [
  '/services/indexing/spendGuard/hmacKey',
];

/** The names etcd holds, without their values: every value at once would be held in memory for nothing. */
async function etcdKeys(etcd: Etcd3): Promise<string[]> {
  const names = await etcd.getAll().keys();
  return names.filter((name) => name !== MIGRATION_FLAG_KEY);
}

/**
 * The value of a setting; null where the key is gone or has a lease. A leased key expires by itself (a claim, a sign-in
 * state): copied, it would stay.
 */
async function etcdSetting(etcd: Etcd3, key: string): Promise<string | null> {
  const [kv] = (await etcd.get(key).exec()).kvs;
  return kv && String(kv.lease || 0) === '0' ? kv.value.toString() : null;
}

/** etcd stopped answering while it was being compared with Redis. */
class EtcdLost extends Error {}
const orEtcdLost = (error: unknown): never => {
  throw new EtcdLost((error as Error).message);
};

/** How the settings in Redis differ from etcd's, by key name. */
interface EtcdDifference {
  etcdSettings: number;
  /** Only etcd holds them. */
  missing: string[];
  /** Both hold them, with other values. */
  changed: string[];
  /** Only Redis holds them. */
  extra: string[];
}

/** `unknown`: the Redis user may not read outside its namespace. */
export type CopiedOutside = boolean | 'unknown';
/** How many keys a message names. */
const NAMED_KEYS = 20;

const named = (keys: readonly string[]): string =>
  `${keys.slice(0, NAMED_KEYS).join(', ')}${keys.length > NAMED_KEYS ? `, and ${String(keys.length - NAMED_KEYS)} more` : ''}`;

// An unreachable etcd is not copied from, so stopping it serves where ETCD_URL cannot be removed: Compose sets it
// itself, and the chart sets it with etcd.enabled.
const conflictMessage = (
  keys: readonly string[],
  lacking: number,
  prefix: string,
): string =>
  [
    `Redis already holds other values than etcd for ${String(keys.length)} key(s) under ${prefix}: ${keys.slice(0, NAMED_KEYS).join(', ')}${keys.length > NAMED_KEYS ? ', ... (all of them are listed in the log above)' : ''}`,
    `Redis also lacks ${String(lacking)} of the keys etcd holds.`,
    'Nothing in Redis was overwritten, and which values are current cannot be told from here.',
    'Where processes still run on etcd (old pods of a rolling upgrade), stop them first: they keep changing it.',
    'If etcd holds the settings in use, delete the differing keys in Redis and start again (KV_STORE_TYPE=etcd goes on with etcd).',
    'If Redis does, stop etcd (Compose: stop the etcd service and leave out the kv-etcd profile; Helm: etcd.enabled=false)',
    'or remove ETCD_URL, and start: the keys Redis lacks are then left out. If that start prints a PIPESHUB_STORES_CHANGE code, set it.',
  ].join('\n');

/** For a Redis user that may not read where an earlier release could have copied to. */
export function unreadableOutsideNamespaceWarning(
  migration: KVStoreMigrationService,
): string {
  const { prefix, key } = migration.redisNames();
  const outside = migration.flagOutsideNamespace();
  return [
    `Whether an earlier release copied etcd outside REDIS_KEY_NAMESPACE cannot be told: the Redis user may not read ${outside}.`,
    `Nothing is copied from etcd over what is under ${prefix}. If this install moved from etcd and its settings are missing,`,
    'let the user read that key and start again: the next warning says how to take the old copy. Otherwise set the Redis',
    `key ${key(MIGRATION_FLAG_KEY)} to true, which stops this warning.`,
  ].join('\n');
}

/** For an install whose earlier copy ran without its namespace, where nothing was taken from it now. */
export function copyOutsideNamespaceWarning(
  migration: KVStoreMigrationService,
): string {
  const { prefix, key } = migration.redisNames();
  return [
    `A copy from etcd to Redis was made without REDIS_KEY_NAMESPACE, and this install reads under ${prefix}. The old copy was not used.`,
    'To take it, follow "The copy made without the namespace" in deployment/docker-compose/postgres/README.md. Settings',
    'deleted since that copy may come back.',
    `To keep Redis as it is, or if this install never used etcd (that copy is then another install's), set the Redis key`,
    `${key(MIGRATION_FLAG_KEY)} to true: this warning then stops.`,
  ].join('\n');
}

/**
 * Service to migrate configuration data from etcd to Redis.
 * This is used when transitioning from etcd to Redis as the KV store backend.
 */
export class KVStoreMigrationService {
  private logger = Logger.getInstance({ service: 'KVStoreMigrationService' });
  private etcdClient: Etcd3 | null = null;
  private redisClient: RedisClient | null = null;
  private config: MigrationConfig;

  constructor(config: MigrationConfig) {
    this.config = config;
  }

  private redisProvider(): IRedisConnectionProvider {
    return getRedisProvider(
      redisConnectionConfigFromHostPort({
        host: this.config.redis.host,
        port: this.config.redis.port,
        username: this.config.redis.username,
        password: this.config.redis.password,
        db: this.config.redis.db,
        tls: this.config.redis.tls,
      }),
    );
  }

  /** The names the application's own store uses, so that the copy goes where the application reads. */
  redisNames(): RedisKvNames {
    return redisKvNames(
      this.redisProvider().keyNamespace,
      this.config.redis.keyPrefix,
    );
  }

  /** The completed flag as releases without the namespace wrote it. */
  flagOutsideNamespace(): string {
    return redisKvNames('', this.config.redis.keyPrefix).key(
      MIGRATION_FLAG_KEY,
    );
  }

  /**
   * Sets the completed flag for an install that takes Redis as it is, so that no later start copies etcd into it,
   * whatever the record says by then. Throws when Redis does not acknowledge it.
   */
  async markCompleted(): Promise<void> {
    const redis = this.redisProvider().createClient();
    try {
      await redis.set(this.redisNames().key(MIGRATION_FLAG_KEY), 'true');
    } finally {
      await redis.quit().catch(() => undefined);
    }
  }

  /**
   * Whether an earlier release copied etcd without REDIS_KEY_NAMESPACE: its flag is outside the namespace and the
   * namespace has none. That flag may as well be another install's in the same Redis, so it is only a reason to copy
   * this install's own etcd; nothing outside the namespace is taken or written.
   */
  async copiedOutsideNamespace(): Promise<CopiedOutside> {
    if (this.redisProvider().keyNamespace === '') return false;
    if (await this.isMigrationCompleted()) return false;
    const redis = this.redisProvider().createClient();
    try {
      return (await redis.get(this.flagOutsideNamespace())) === 'true';
    } catch (error) {
      // a Redis user held to its namespace now may not have been when the copy ran
      if ((error as Error).message.startsWith('NOPERM')) return 'unknown';
      throw error;
    } finally {
      await redis.quit().catch(() => undefined);
    }
  }

  /**
   * Whether the completed flag is set. Throws when it cannot be read: taken as "not completed", a passing Redis error
   * would copy etcd over settings saved since the copy.
   */
  async isMigrationCompleted(): Promise<boolean> {
    let redis: RedisClient | null = null;
    try {
      redis = this.redisProvider().createClient();

      const flagKey = this.redisNames().key(MIGRATION_FLAG_KEY);
      const value = await redis.get(flagKey);

      return value === 'true';
    } catch (error) {
      this.logger.error('Failed to check migration flag', { error });
      throw withCause(
        new Error(
          `Could not read the etcd copy flag in Redis, so nothing was copied: ${(error as Error).message}`,
        ),
        error,
      );
    } finally {
      // a client that failed to read may fail to close too, and that error must not replace the first
      await redis?.quit().catch(() => undefined);
    }
  }

  /**
   * Set the migration completed flag
   */
  private async setMigrationCompleted(): Promise<void> {
    const flagKey = this.redisNames().key(MIGRATION_FLAG_KEY);
    await this.redisClient!.set(flagKey, 'true');
    this.logger.info(`Migration flag set at ${flagKey}`);
  }

  /**
   * Publish cache invalidation message to clear all in-memory caches.
   * This notifies all services (including Python) to clear their local caches
   * so they can pick up the new configuration from Redis.
   */
  private async publishCacheInvalidation(): Promise<void> {
    try {
      await this.redisClient!.publish(
        this.redisNames().invalidationChannel,
        '__CLEAR_ALL__',
      );
      this.logger.debug(
        'Published cache invalidation message to clear all caches',
      );
    } catch (error) {
      this.logger.error('Failed to publish cache invalidation message', {
        error,
      });
    }
  }

  /**
   * Check if etcd is available and has data
   */
  async isEtcdAvailable(): Promise<boolean> {
    try {
      const hostWithPort = `${this.config.etcd.host}:${this.config.etcd.port}`;
      const credentials = etcdCredentials(this.config.etcd.tls);
      const client = new Etcd3({
        hosts: [hostWithPort],
        dialTimeout: this.config.etcd.dialTimeout || 5000,
        ...(credentials ? { credentials } : {}),
      });

      // Try to get maintenance status
      await client.maintenance.status();
      await client.close();
      return true;
    } catch (error) {
      this.logger.warn('etcd is not available', { error });
      return false;
    }
  }

  /**
   * Check if Redis already has configuration data
   */
  async hasRedisData(): Promise<boolean> {
    try {
      const provider = this.redisProvider();
      // `provider.scanKeys()`, not a raw KEYS/single-client SCAN (R2): KEYS
      // blocks the whole server and, on Redis Cluster / MemoryDB, only
      // reaches whichever single node the client happens to be routed to.
      // One match answers the question, so stop there rather than walking
      // the whole prefix.
      for await (const _key of provider.scanKeys(this.redisNames().pattern())) {
        return true;
      }
      return false;
    } catch (error) {
      this.logger.error('Failed to check Redis data', { error });
      return false;
    }
  }

  /**
   * Whether anything was saved in Redis: a key that etcd does not hold with that very value. An empty store and a copy
   * that stopped part-way hold nothing but etcd's own bytes. True when etcd cannot be asked about the keys there.
   * Throws when Redis cannot be read: taken as "not in use", etcd would be copied into a store in use.
   */
  async isRedisInUse(): Promise<boolean> {
    const held = await this.redisSettings();
    if (held.every((name) => GENERATED_KEYS.includes(name))) return false;
    const difference = await this.compareWithEtcd(held);
    return (
      difference === null ||
      difference.changed.length + difference.extra.length > 0
    );
  }

  /**
   * What keeps Redis and etcd from holding the same settings, neither having one the other lacks: a line for each kind,
   * with key names and no values. None where they hold the same; null where etcd cannot be reached.
   */
  async differencesFromEtcd(): Promise<string[] | null> {
    const difference = await this.compareWithEtcd(await this.redisSettings());
    if (difference === null) return null;
    const lines = (
      [
        ['Only etcd holds', difference.missing],
        ['Only Redis holds', difference.extra],
        ['Redis holds another value for', difference.changed],
      ] as const
    )
      .filter(([, keys]) => keys.length > 0)
      .map(
        ([what, keys]) =>
          `${what} ${String(keys.length)} key(s): ${named(keys)}`,
      );
    if (difference.etcdSettings === 0) lines.unshift('etcd holds no settings.');
    return lines;
  }

  /** The settings Redis holds. One with an expiry is a lease of a service already running there. */
  private async redisSettings(): Promise<string[]> {
    const names = this.redisNames();
    const provider = this.redisProvider();
    const redis = provider.createClient();
    try {
      const held: string[] = [];
      let noTtl = false;
      for await (const key of provider.scanKeys(names.pattern())) {
        const name = key.slice(names.prefix.length);
        if (name === MIGRATION_FLAG_KEY) continue;
        // -1: no expiry. The app needs no TTL right of its own, so a user without it has every key counted, which
        // can only stop or warn more.
        const expiry = await redis.ttl(key).catch((error: unknown) => {
          if (!(error as Error).message.startsWith('NOPERM')) throw error;
          if (!noTtl)
            this.logger.warn(
              'The Redis user may not run TTL, so keys that expire are compared as settings',
            );
          noTtl = true;
          return -1;
        });
        if (expiry === -1) held.push(name);
      }
      return held;
    } finally {
      await redis.quit().catch(() => undefined);
    }
  }

  /** Reads both stores and writes neither. null when etcd cannot be reached, or stops answering before the end. */
  private async compareWithEtcd(
    held: readonly string[],
  ): Promise<EtcdDifference | null> {
    if (!(await this.isEtcdAvailable())) return null;
    try {
      await this.connect();
      const { etcdClient: etcd, redisClient: redis } = this;
      if (!etcd || !redis) throw new Error('etcd or Redis is not connected');
      const names = this.redisNames();
      const unmatched = new Set(held);
      const difference: EtcdDifference = {
        etcdSettings: 0,
        missing: [],
        changed: [],
        extra: [],
      };
      for (const key of await etcdKeys(etcd).catch(orEtcdLost)) {
        const value = await etcdSetting(etcd, key).catch(orEtcdLost);
        if (value === null) continue;
        difference.etcdSettings += 1;
        if (!unmatched.delete(key)) difference.missing.push(key);
        else if (
          !GENERATED_KEYS.includes(key) &&
          (await redis.get(names.key(key))) !== value
        )
          difference.changed.push(key);
      }
      difference.extra = [...unmatched].filter(
        (name) => !GENERATED_KEYS.includes(name),
      );
      return difference;
    } catch (error) {
      if (!(error instanceof EtcdLost)) throw error;
      this.logger.warn('etcd stopped answering while it was compared', {
        error,
      });
      return null;
    } finally {
      await this.disconnect();
    }
  }

  /**
   * Migrate all data from etcd to Redis. It only adds: a key Redis holds is never written, so a late or repeated copy
   * cannot undo a setting saved there. Where Redis holds another value than etcd nothing tells which is current, so the
   * copy stops and names the keys. Once the completed flag is set nothing more is written. `success` means Redis holds
   * etcd's values and, where the flag is due, has acknowledged it.
   * `markEmpty`: an etcd that held no keys still counts as done, so that it is not
   * asked again and copied over settings saved in Redis since. False where etcd is known to hold the settings.
   */
  async migrate({ markEmpty = true } = {}): Promise<MigrationResult> {
    const result: MigrationResult = {
      success: false,
      migratedKeys: [],
      failedKeys: [],
      skippedKeys: [],
    };

    try {
      this.logger.info('Starting etcd to Redis migration...');

      // Check if etcd is available
      const etcdAvailable = await this.isEtcdAvailable();
      if (!etcdAvailable) {
        result.error = 'etcd is not available. Cannot migrate data.';
        this.logger.error(result.error);
        return result;
      }

      // Connect to both stores
      await this.connect();
      const { etcdClient: etcd, redisClient: redis } = this;
      if (!etcd || !redis) throw new Error('etcd or Redis is not connected');
      const names = this.redisNames();
      // Another start may set it at any moment: from then on Redis is in use. Checked before each write, not atomically
      // with it (the two keys may be in different Cluster slots): a setting deleted in the moment between another start's
      // flag and our SET NX comes back. The write is not undone: that start may have counted the key as copied.
      const copied = async (): Promise<boolean> =>
        (await redis.get(names.key(MIGRATION_FLAG_KEY))) === 'true';
      const copiedByAnother = (): MigrationResult => {
        this.logger.info('Another start has copied etcd to Redis.');
        return { ...result, success: true };
      };

      // Get all keys from etcd
      const allKeys = await etcdKeys(etcd);
      this.logger.info(`Found ${allKeys.length} keys in etcd`);

      // Read everything first, so that a conflict or an unreadable key leaves Redis as it was. Only names are kept: the
      // values together may not fit in memory.
      const missing: string[] = [];
      const conflicts: string[] = [];
      for (const key of allKeys) {
        try {
          const value = await etcdSetting(etcd, key);
          if (value === null) {
            result.skippedKeys.push(key);
            this.logger.debug(`Skipped key (gone or leased): ${key}`);
            continue;
          }
          // the same key, with the value as it is (preserving encryption)
          const current = await redis.get(names.key(key));
          if (current === null) missing.push(key);
          else if (current === value) result.migratedKeys.push(key);
          else if (GENERATED_KEYS.includes(key)) result.skippedKeys.push(key);
          else conflicts.push(key);
        } catch (keyError) {
          result.failedKeys.push(key);
          this.logger.error(`Failed to read key: ${key}`, { error: keyError });
        }
      }

      if (conflicts.length === 0 && result.failedKeys.length === 0) {
        for (const key of missing) {
          try {
            const value = await etcdSetting(etcd, key);
            if (value === null) {
              result.skippedKeys.push(key);
              continue;
            }
            if (await copied()) return copiedByAnother();
            const fullKey = names.key(key);
            if (
              (await redis.set(fullKey, value, 'NX')) === 'OK' ||
              (await redis.get(fullKey)) === value
            ) {
              result.migratedKeys.push(key);
              this.logger.debug(`Migrated key: ${key}`);
            } else if (GENERATED_KEYS.includes(key)) {
              result.skippedKeys.push(key);
            } else {
              conflicts.push(key);
            }
          } catch (keyError) {
            result.failedKeys.push(key);
            this.logger.error(`Failed to migrate key: ${key}`, {
              error: keyError,
            });
          }
        }
      }

      if (conflicts.length > 0) {
        // saved there by a start that has copied since this one looked
        if (await copied()) return copiedByAnother();
        result.conflicts = conflicts;
        // names only: a value is a secret, and the message below has room for a few names
        this.logger.error('Keys where Redis differs from etcd', {
          names: conflicts,
        });
        const settled = new Set([...result.migratedKeys, ...conflicts]);
        result.error = conflictMessage(
          conflicts,
          missing.filter((key) => !settled.has(key)).length,
          names.prefix,
        );
        return result;
      }
      if (result.failedKeys.length > 0) return result;

      // Set the migration flag
      if (markEmpty || result.migratedKeys.length > 0) {
        await this.setMigrationCompleted();
        await this.publishCacheInvalidation();
      }
      result.success = true;

      this.logger.info('Migration completed', {
        migrated: result.migratedKeys.length,
        skipped: result.skippedKeys.length,
      });

      return result;
    } catch (error: any) {
      result.error = error.message;
      this.logger.error('Migration failed', { error });
      return result;
    } finally {
      await this.disconnect();
    }
  }

  private async connect(): Promise<void> {
    // Connect to etcd
    const hostWithPort = `${this.config.etcd.host}:${this.config.etcd.port}`;
    const credentials = etcdCredentials(this.config.etcd.tls);
    this.etcdClient = new Etcd3({
      hosts: [hostWithPort],
      dialTimeout: this.config.etcd.dialTimeout || 5000,
      ...(credentials ? { credentials } : {}),
      // no limit: the list of names alone can pass gRPC's 4 MiB, and the copy would then fail at every start
      grpcOptions: { 'grpc.max_receive_message_length': -1 },
    });

    // Connect to Redis
    this.redisClient = this.redisProvider().createClient();
  }

  private async disconnect(): Promise<void> {
    if (this.etcdClient) {
      await this.etcdClient.close();
      this.etcdClient = null;
    }
    if (this.redisClient) {
      await this.redisClient.quit();
      this.redisClient = null;
    }
  }
}

/**
 * Check if migration is needed and perform it if necessary.
 * This should be called during application startup when using Redis as KV store.
 *
 * Migration is only performed if:
 * 1. Migration has not already been completed (flag not set)
 * 2. etcd is available and has data
 *
 * When KV_STORE_TYPE=redis, Redis is expected to already have configuration data
 * (either from admin panel setup or previous migration).
 */
export async function checkAndMigrateIfNeeded(
  config: MigrationConfig,
  options: { markEmpty?: boolean } = {},
): Promise<MigrationResult | null> {
  const logger = Logger.getInstance({ service: 'KVStoreMigration' });
  const migrationService = new KVStoreMigrationService(config);

  // Check if migration has already been completed
  const migrationCompleted = await migrationService.isMigrationCompleted();
  if (migrationCompleted) {
    logger.info('Migration already completed. Skipping.');
    return null;
  }

  // Check if etcd is available for migration
  const etcdAvailable = await migrationService.isEtcdAvailable();
  if (!etcdAvailable) {
    logger.info('etcd is not available. Skipping migration check.');
    return null;
  }

  // etcd is available
  logger.info('etcd is available. Checking for data to migrate...');
  return await migrationService.migrate(options);
}
