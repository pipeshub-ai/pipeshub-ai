import { randomUUID } from 'crypto';
import { Etcd3 } from 'etcd3';
import { etcdCredentials, type EtcdTlsFiles } from '../etcd-tls';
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
}

// Migration flag key (without prefix - prefix is added when accessing)
export const MIGRATION_FLAG_KEY = '/migrations/etcd_to_redis';
/** Held by the one start that copies. It expires, so that a copy that died does not block the next. */
// not under /migrations/: that namespace holds recorded flags that the services read
const MIGRATION_LOCK_KEY = '/locks/etcd_to_redis';
const LOCK_MS = 60_000;
// Each acts on the lock only while it is still this start's; the lock is one key, so this also works on a cluster.
const RENEW_LOCK =
  "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('pexpire', KEYS[1], ARGV[2]) end return 0";
const RELEASE_LOCK =
  "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0";

interface CopyLock {
  /** A copy finished since this start last looked. */
  copied: boolean;
  /** Extends the lock; false once it is another's. */
  keep: () => Promise<boolean>;
  release: () => Promise<void>;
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

  /**
   * Whether the completed flag is set. Throws when it cannot be read: taken as "not completed", a passing Redis error
   * would copy etcd over settings saved since the copy.
   */
  async isMigrationCompleted(): Promise<boolean> {
    let redis: RedisClient | null = null;
    try {
      redis = this.redisProvider().createClient();

      const keyPrefix = this.config.redis.keyPrefix || 'pipeshub:kv:';
      const flagKey = `${keyPrefix}${MIGRATION_FLAG_KEY}`;
      const value = await redis.get(flagKey);

      return value === 'true';
    } catch (error) {
      this.logger.error('Failed to check migration flag', { error });
      throw new Error(
        `Could not read the etcd copy flag in Redis, so nothing was copied: ${(error as Error).message}`,
        { cause: error },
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
    const keyPrefix = this.config.redis.keyPrefix || 'pipeshub:kv:';
    const flagKey = `${keyPrefix}${MIGRATION_FLAG_KEY}`;
    await this.redisClient!.set(flagKey, 'true');
    this.logger.info(`Migration flag set at ${flagKey}`);
  }

  /**
   * One start copies at a time: a second would write etcd's values over settings saved in Redis once the first had
   * finished and started serving. Null when another start holds the lock.
   */
  private async lockCopy(redis: RedisClient): Promise<CopyLock | null> {
    const keyPrefix = this.config.redis.keyPrefix || 'pipeshub:kv:';
    const key = `${keyPrefix}${MIGRATION_LOCK_KEY}`;
    const token = randomUUID();
    if ((await redis.set(key, token, 'PX', LOCK_MS, 'NX')) !== 'OK')
      return null;
    // read again under the lock: the flag may have been set after this start's first look
    const copied =
      (await redis.get(`${keyPrefix}${MIGRATION_FLAG_KEY}`)) === 'true';
    return {
      copied,
      keep: async () =>
        (await redis.eval(RENEW_LOCK, 1, key, token, LOCK_MS)) === 1,
      release: async () => {
        await redis.eval(RELEASE_LOCK, 1, key, token).catch(() => undefined);
      },
    };
  }

  /**
   * Publish cache invalidation message to clear all in-memory caches.
   * This notifies all services (including Python) to clear their local caches
   * so they can pick up the new configuration from Redis.
   */
  private async publishCacheInvalidation(): Promise<void> {
    try {
      const channel = 'pipeshub:cache:invalidate';
      const message = '__CLEAR_ALL__';
      await this.redisClient!.publish(channel, message);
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
      const keyPrefix = this.config.redis.keyPrefix || 'pipeshub:kv:';
      // `provider.scanKeys()`, not a raw KEYS/single-client SCAN (R2): KEYS
      // blocks the whole server and, on Redis Cluster / MemoryDB, only
      // reaches whichever single node the client happens to be routed to.
      // One match answers the question, so stop there rather than walking
      // the whole prefix.
      for await (const _key of provider.scanKeys(`${keyPrefix}*`)) {
        return true;
      }
      return false;
    } catch (error) {
      this.logger.error('Failed to check Redis data', { error });
      return false;
    }
  }

  /**
   * Migrate all data from etcd to Redis. `markEmpty`: an etcd that held no keys still counts as done, so that it is not
   * asked again and copied over settings saved in Redis since. False where etcd is known to hold the settings.
   */
  async migrate({ markEmpty = true } = {}): Promise<MigrationResult> {
    const result: MigrationResult = {
      success: false,
      migratedKeys: [],
      failedKeys: [],
      skippedKeys: [],
    };

    let lock: CopyLock | null = null;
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
      lock = await this.lockCopy(redis);
      if (!lock) {
        result.error =
          'another start is copying etcd to Redis, so this one copied nothing. Start again.';
        this.logger.error(result.error);
        return result;
      }
      if (lock.copied) {
        this.logger.info('Another start has copied etcd to Redis.');
        result.success = true;
        return result;
      }

      // Get all keys from etcd
      const allKeys = await etcd.getAll().keys();
      this.logger.info(`Found ${allKeys.length} keys in etcd`);

      // Migrate each key
      for (const key of allKeys) {
        try {
          // Get value from etcd (raw bytes)
          const value = await etcd.get(key).string();

          if (value !== null) {
            // Store in Redis with the same key (preserving encryption)
            const keyPrefix = this.config.redis.keyPrefix || 'pipeshub:kv:';
            const fullKey = `${keyPrefix}${key}`;
            if (!(await lock.keep()))
              throw new Error(
                'the copy lock was lost: another start may be copying',
              );
            await redis.set(fullKey, value);

            result.migratedKeys.push(key);
            this.logger.debug(`Migrated key: ${key}`);
          } else {
            result.skippedKeys.push(key);
            this.logger.debug(`Skipped key (null value): ${key}`);
          }
        } catch (keyError) {
          result.failedKeys.push(key);
          this.logger.error(`Failed to migrate key: ${key}`, {
            error: keyError,
          });
        }
      }

      result.success = result.failedKeys.length === 0;

      // Set migration flag if successful
      if (result.success && (markEmpty || result.migratedKeys.length > 0)) {
        await this.setMigrationCompleted();
        await this.publishCacheInvalidation();
      }

      this.logger.info('Migration completed', {
        migrated: result.migratedKeys.length,
        failed: result.failedKeys.length,
        skipped: result.skippedKeys.length,
      });

      return result;
    } catch (error: any) {
      result.error = error.message;
      this.logger.error('Migration failed', { error });
      return result;
    } finally {
      await lock?.release();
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
