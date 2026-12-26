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
/** How many keys a conflict message names. */
const NAMED_KEYS = 20;

// An unreachable etcd is not copied from, so stopping it serves where ETCD_URL cannot be removed: Compose sets it
// itself, and the chart sets it with etcd.enabled.
const conflictMessage = (
  keys: readonly string[],
  lacking: number,
  prefix: string,
  /** Set where an earlier copy ran outside the namespace: without the flag, a later start copies and stops again. */
  flagToSet?: string,
): string =>
  [
    `Redis already holds other values than etcd for ${String(keys.length)} key(s) under ${prefix}: ${keys.slice(0, NAMED_KEYS).join(', ')}${keys.length > NAMED_KEYS ? ', ... (all of them are listed in the log above)' : ''}`,
    `Redis also lacks ${String(lacking)} of the keys etcd holds.`,
    'Nothing in Redis was overwritten, and which values are current cannot be told from here.',
    'If etcd holds the settings in use, delete the differing keys in Redis and start again (KV_STORE_TYPE=etcd goes on with etcd).',
    'If Redis does, stop etcd (Compose: stop the etcd service and leave out the kv-etcd profile; Helm: etcd.enabled=false)',
    'or remove ETCD_URL, and start: the keys Redis lacks are then left out. If that start prints a PIPESHUB_STORES_CHANGE code, set it.',
    ...(flagToSet === undefined
      ? []
      : [
          `Then set the Redis key ${flagToSet} to true, or a later start with etcd running stops here again.`,
        ]),
  ].join('\n');

/** For an install whose earlier copy ran without its namespace, when nothing could be copied now. */
export function copyOutsideNamespaceWarning(
  migration: KVStoreMigrationService,
): string {
  const { prefix, key } = migration.redisNames();
  return [
    `A copy from etcd to Redis was made without REDIS_KEY_NAMESPACE: this install reads under ${prefix}, and nothing was copied there now.`,
    'If this install moved from etcd, start etcd (Compose: the kv-etcd profile; Helm: etcd.enabled=true), with ETCD_URL set,',
    'and start again: the settings Redis lacks are copied and nothing is overwritten; where a value differs, the start',
    'stops and names the keys. If etcd is gone for good, the old copy is still in Redis without the namespace: see "The store',
    'record" in deployment/docker-compose/postgres/README.md before you use it.',
    `If it never used etcd (that copy is then another install's), or you chose to keep Redis as it is, set the Redis key`,
    `${key(MIGRATION_FLAG_KEY)} to true: nothing is then copied and this warning stops.`,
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
  async copiedOutsideNamespace(): Promise<boolean> {
    if (this.redisProvider().keyNamespace === '') return false;
    if (await this.isMigrationCompleted()) return false;
    const redis = this.redisProvider().createClient();
    try {
      const outside = redisKvNames('', this.config.redis.keyPrefix);
      return (await redis.get(outside.key(MIGRATION_FLAG_KEY))) === 'true';
    } catch (error) {
      // a Redis user held to its namespace: it cannot have written there either
      if ((error as Error).message.startsWith('NOPERM')) return false;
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
      for await (const _key of provider.scanKeys(
        `${this.redisNames().prefix}*`,
      )) {
        return true;
      }
      return false;
    } catch (error) {
      this.logger.error('Failed to check Redis data', { error });
      return false;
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
      // another start may set it at any moment: from then on Redis is in use
      const copied = async (): Promise<boolean> =>
        (await redis.get(names.key(MIGRATION_FLAG_KEY))) === 'true';
      const copiedByAnother = (): MigrationResult => {
        this.logger.info('Another start has copied etcd to Redis.');
        return { ...result, success: true };
      };

      // Get all keys from etcd
      const allKeys = await etcd.getAll().keys();
      this.logger.info(`Found ${allKeys.length} keys in etcd`);

      // Read everything first, so that a conflict or an unreadable key leaves Redis as it was
      const missing: [string, string][] = [];
      const conflicts: string[] = [];
      for (const key of allKeys) {
        try {
          // Get value from etcd (raw bytes)
          const value = await etcd.get(key).string();
          if (value === null) {
            result.skippedKeys.push(key);
            this.logger.debug(`Skipped key (null value): ${key}`);
            continue;
          }
          // the same key, with the value as it is (preserving encryption)
          const current = await redis.get(names.key(key));
          if (current === null) missing.push([key, value]);
          else if (current === value) result.migratedKeys.push(key);
          else conflicts.push(key);
        } catch (keyError) {
          result.failedKeys.push(key);
          this.logger.error(`Failed to read key: ${key}`, { error: keyError });
        }
      }

      if (conflicts.length === 0 && result.failedKeys.length === 0) {
        for (const [key, value] of missing) {
          try {
            if (await copied()) return copiedByAnother();
            const fullKey = names.key(key);
            if (
              (await redis.set(fullKey, value, 'NX')) === 'OK' ||
              (await redis.get(fullKey)) === value
            ) {
              result.migratedKeys.push(key);
              this.logger.debug(`Migrated key: ${key}`);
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
          missing.filter(([key]) => !settled.has(key)).length,
          names.prefix,
          (await this.copiedOutsideNamespace())
            ? names.key(MIGRATION_FLAG_KEY)
            : undefined,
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
