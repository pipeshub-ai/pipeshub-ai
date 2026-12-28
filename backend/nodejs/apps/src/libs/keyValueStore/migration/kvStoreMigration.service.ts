import { lookup } from 'dns/promises';
import { connect, isIPv6 } from 'net';
import { Etcd3, GRPCDeadlineExceededError, type IOptions } from 'etcd3';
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
    /** How long one attempt of a call may take, in milliseconds. */
    callTimeout?: number;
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

export interface MigrateOptions {
  markEmpty?: boolean;
  requires?: string;
  moveCode?: string;
}

export interface MigrationResult {
  success: boolean;
  migratedKeys: string[];
  failedKeys: string[];
  skippedKeys: string[];
  error?: string;
  /** Keys where Redis holds another value than etcd: nothing is copied over them. */
  conflicts?: string[];
  /** etcd stopped answering during the copy: what the rest of it holds is not known. */
  silent?: EtcdLost;
}

// For one attempt; the etcd client makes three before it gives up. The whole start has about a minute.
const ETCD_CALL_TIMEOUT_MS = 5_000;
/** For the list of every name, all attempts together: a slow etcd that does answer must still be copied. */
const ETCD_LIST_TIMEOUT_MS = 30_000;

const ETCD_CONNECT_TIMEOUT_MS = 2_000;

// Migration flag key (redisKvNames adds the namespace and the prefix)
export const MIGRATION_FLAG_KEY = '/migrations/etcd_to_redis';
/**
 * The flag key says `true` once the copy is done. From before the first write until then it says `copying`, so that a
 * later start knows that what Redis holds came from a copy and not from use. Any value but `true` is read as that: the
 * start completes the copy or stops. Only the copy, or the admin, writes `true` over it: an etcd that is away must not.
 */
const COPYING = 'copying';
// One key, and compared where it is written: the mark never replaces the `true` another start set.
export const SET_COPYING = `if redis.call('GET', KEYS[1]) == 'true' then return 0 end
redis.call('SET', KEYS[1], '${COPYING}')
return 1`;

const unfinished = (flag: string | null): boolean =>
  flag !== null && flag !== 'true';

/** The command that says the copy is done, for the Redis the deployments bundle. */
const setFlagCommands = (flag: string, db: number | undefined): string[] => {
  const cli = `redis-cli ${db ? `-n ${String(db)} ` : ''}SET`;
  return [
    `  Compose: docker compose exec redis ${cli} '${flag}' true`,
    `  Helm: kubectl exec <redis pod> -- sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" ${cli} "${flag}" true'`,
  ];
};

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
  const names = await etcd
    .getAll()
    .options({ deadline: Date.now() + ETCD_LIST_TIMEOUT_MS })
    .keys()
    .catch((error: unknown) => {
      // the client's own words are those of its last attempt, which had no time left and blames the name resolution
      const silent = error instanceof GRPCDeadlineExceededError;
      const why = silent
        ? `no answer within ${String(ETCD_LIST_TIMEOUT_MS / 1000)} s`
        : (error as Error).message;
      const message = `etcd did not list its keys: ${why}`;
      throw withCause(
        silent ? new EtcdLost(message) : new Error(message),
        error,
      );
    });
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

/** What etcd holds cannot be asked: something may be there, or it stopped answering. */
export class EtcdLost extends Error {}
const orEtcdLost = (error: unknown): never => {
  throw new EtcdLost(
    `etcd stopped answering while it was compared with Redis: ${(error as Error).message}`,
  );
};

/** The host of an etcd address, which may be a URL: without the user and password one can carry. '' where it is none. */
function etcdHostName(host: string): string {
  const given = isIPv6(host) ? `[${host}]` : host;
  const url = given.includes('://') ? given : `http://${given}`;
  if (!URL.canParse(url)) return '';
  const { hostname, pathname, search, hash } = new URL(url);
  // an @ after the host: a raw / ? or # in the password ended the host early, and what looks like one is the password
  return `${pathname}${search}${hash}`.includes('@') ? '' : hostname;
}

/** How a connection there ends: `connect` where one is made, else the error's code, `ETIMEDOUT` for silence. */
function connectionEnds(host: string, port: number): Promise<string> {
  return new Promise((resolve) => {
    const socket = connect({ host, port });
    const answer = (end: string): void => {
      socket.destroy();
      resolve(end);
    };
    socket.setTimeout(ETCD_CONNECT_TIMEOUT_MS, () => answer('ETIMEDOUT'));
    socket.once('connect', () => answer('connect'));
    socket.once('error', (error: NodeJS.ErrnoException) =>
      answer(error.code ?? error.message),
    );
  });
}

/**
 * Whether there is evidence that no etcd is at an address: its name does not resolve, or each address it has refuses
 * the connection. Anything else (silence, dropped packets, no route, a port that is open) may be an etcd. An address
 * this host does not have (::1 without IPv6: EADDRNOTAVAIL, or EAFNOSUPPORT) says nothing either way.
 */
async function nothingThere(host: string, port: number): Promise<boolean> {
  const name = etcdHostName(host).replace(/^\[|\]$/g, '');
  let addresses: string[];
  try {
    addresses = (await lookup(name, { all: true })).map((a) => a.address);
  } catch (error) {
    // EAI_AGAIN: what Docker's DNS answers for a stopped service where it cannot ask further
    const { code } = error as NodeJS.ErrnoException;
    return code === 'ENOTFOUND' || code === 'EAI_AGAIN';
  }
  const ends = (
    await Promise.all(addresses.map((a) => connectionEnds(a, port)))
  ).filter((end) => end !== 'EADDRNOTAVAIL' && end !== 'EAFNOSUPPORT');
  return ends.length > 0 && ends.every((end) => end === 'ECONNREFUSED');
}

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
  unread: { etcd: number; redis: number },
  prefix: string,
  keepRedis: readonly string[],
): string =>
  [
    `Redis already holds other values than etcd for ${String(keys.length)} key(s) under ${prefix}: ${keys.slice(0, NAMED_KEYS).join(', ')}${keys.length > NAMED_KEYS ? ', ... (all of them are listed in the log above)' : ''}`,
    `Redis also lacks ${unread.etcd + unread.redis > 0 ? 'at least ' : ''}${String(lacking)} of the keys etcd holds.`,
    ...(unread.etcd > 0
      ? [
          `${String(unread.etcd)} more key(s) could not be read from etcd, so Redis may lack them or hold other values for them. Start again with an etcd that answers to have them all compared before you choose.`,
        ]
      : []),
    ...(unread.redis > 0
      ? [
          `${String(unread.redis)} more key(s) could not be read from Redis, so they were not compared with etcd's. Start again with a Redis that answers to have them all compared before you choose.`,
        ]
      : []),
    'Nothing in Redis was overwritten, and which values are current cannot be told from here.',
    'Where processes still run on etcd (old pods of a rolling upgrade), stop them first: they keep changing it.',
    'If etcd holds the settings in use, delete the differing keys in Redis and start again (KV_STORE_TYPE=etcd goes on with etcd).',
    ...keepRedis,
  ].join('\n');

const STOP_ETCD = [
  'If Redis does, stop etcd (Compose: stop the etcd service and leave out the kv-etcd profile; Helm: etcd.enabled=false)',
  'or remove ETCD_URL, and start: the keys Redis lacks are then left out. If that start prints a PIPESHUB_STORES_CHANGE code, set it.',
];

// over the mark, stopping etcd does not start the app: it cannot be told from an etcd that happens to be away
const markedDoneByHand = (flag: string, db: number | undefined): string[] => [
  'If Redis does, a copy from etcd was started and not finished, so say that it is done: set the Redis key',
  `${flag} to true, and start: the keys Redis lacks are then left out.`,
  ...setFlagCommands(flag, db),
  'If that start prints a PIPESHUB_STORES_CHANGE code, set it.',
];

/**
 * For a start that found the mark of a copy and could not complete it. `recorded`: the record says the install runs on
 * Redis, so etcd is not copied again whether or not it can be reached.
 */
export function unfinishedCopyMessage(
  migration: KVStoreMigrationService,
  recorded: boolean,
  db?: number,
  emptyCode?: string,
  moveCode?: string,
): string {
  const { prefix, key } = migration.redisNames();
  const flag = key(MIGRATION_FLAG_KEY);
  return [
    `PipesHub will not start: a copy of the settings from etcd to Redis was started and not finished, so Redis (${prefix})`,
    'may hold only a part of them.',
    // one way on: without /services/secretKeys the flag alone would not start the app, the printed code does both
    ...(emptyCode
      ? [
          'It also has no /services/secretKeys, so what it holds cannot be run on as it is.',
        ]
      : []),
    ...(recorded
      ? [
          'This install is recorded as running on Redis, so nothing is copied from etcd again.',
        ]
      : [
          'To finish it, have etcd running and reachable at ETCD_URL, and start again (Docker Compose: add kv-etcd to',
          'COMPOSE_PROFILES; Helm: etcd.enabled=true; an etcd without TLS needs an http:// ETCD_URL).',
        ]),
    // recorded on etcd, only the move code leaves it: a flag set by hand or an empty- code does not
    ...(moveCode
      ? [
          'If etcd is gone for good, to run on what Redis holds and give up what was not copied (new signing secrets where',
          `Redis has none, so everyone signs in again), set PIPESHUB_STORES_CHANGE=${moveCode} where the app runs (Helm:`,
          'extraEnv), and start.',
        ]
      : emptyCode
        ? [
            `${recorded ? 'To' : 'If etcd is gone for good, to'} run on what Redis holds with new signing secrets (everyone signs in again), set`,
            `PIPESHUB_STORES_CHANGE=${emptyCode} where the app runs (Helm: extraEnv), and start.`,
          ]
        : [
            `${recorded ? 'To' : 'If etcd is gone for good, to'} run on what Redis holds, set the Redis key ${flag} to true, and start:`,
            ...setFlagCommands(flag, db),
          ]),
    'Stop every other instance first: one that is still copying may write a setting after that. What was not copied is',
    'then missing and must be entered again.',
  ].join('\n');
}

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

/** A refusal that something else decided, with why etcd could not be asked where that is known. */
export const withEtcdReason = (refusal: string, error?: EtcdLost): string =>
  error ? `${refusal}\netcd could not be asked: ${error.message}` : refusal;

/** For a start that would otherwise go on with Redis: what only this etcd holds would then never be copied. */
export const etcdSilentMessage = (error: EtcdLost, address: string): string =>
  [
    `PipesHub will not start: the etcd at ${address} (ETCD_HOST, ETCD_PORT) cannot be asked for its settings, so whether`,
    'it holds settings that Redis lacks cannot be told. Nothing was recorded.',
    `Reason: ${error.message}`,
    'Restart etcd, or correct ETCD_URL and its certificate files, and start again once it answers.',
    'To run on what Redis holds instead, stop etcd (Compose: stop the etcd service and leave out the kv-etcd profile;',
    'Helm: etcd.enabled=false) or remove ETCD_URL, and start: settings that only etcd holds are then left out.',
  ].join('\n');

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

  /** Whether a copy was started and is not done. */
  async isCopyUnfinished(): Promise<boolean> {
    const redis = this.redisProvider().createClient();
    try {
      return unfinished(
        await redis.get(this.redisNames().key(MIGRATION_FLAG_KEY)),
      );
    } catch (error) {
      throw withCause(
        new Error(
          `Could not read the etcd copy flag in Redis: ${(error as Error).message}`,
        ),
        error,
      );
    } finally {
      await redis.quit().catch(() => undefined);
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

  /** host:port of the etcd asked, for messages. */
  etcdAddress(): string {
    const { host, port } = this.config.etcd;
    return `${etcdHostName(host) || '(not a host name)'}:${String(port)}`;
  }

  /**
   * Whether etcd answers. False only where there is evidence that none is there, which is how an operator leaves it
   * (nothingThere). Throws EtcdLost for every other failure: such an etcd may hold settings that Redis lacks.
   */
  async isEtcdAvailable(): Promise<boolean> {
    const { host, port } = this.config.etcd;
    if (!etcdHostName(host)) throw new EtcdLost('ETCD_HOST is not a host name');
    if (!(Number.isInteger(port) && port > 0 && port < 65_536))
      throw new EtcdLost('ETCD_PORT is not a port number');
    let client: Etcd3 | undefined;
    try {
      client = new Etcd3(this.etcdOptions());
      await client.maintenance.status();
      return true;
    } catch (error) {
      if (await nothingThere(host, port)) {
        this.logger.warn('etcd is not available', { error });
        return false;
      }
      const why =
        error instanceof GRPCDeadlineExceededError
          ? 'no answer in time'
          : (error as Error).message;
      throw withCause(new EtcdLost(`etcd cannot be asked: ${why}`), error);
    } finally {
      client?.close();
    }
  }

  private etcdOptions(): IOptions {
    const { host, tls, dialTimeout, callTimeout } = this.config.etcd;
    const credentials = etcdCredentials(tls);
    return {
      // not the host as given: the client puts its address, password included, into its errors
      hosts: [`${/^[a-z]+:\/\//i.exec(host)?.[0] ?? ''}${this.etcdAddress()}`],
      dialTimeout: dialTimeout || 5000,
      ...(credentials ? { credentials } : {}),
      // no limit: the list of names alone can pass gRPC's 4 MiB, and the copy would then fail at every start
      grpcOptions: { 'grpc.max_receive_message_length': -1 },
      // the client sets no limit of its own: an etcd that takes the call and never answers would hold the start for ever
      defaultCallOptions: (context) =>
        context.isStream
          ? {}
          : { deadline: Date.now() + (callTimeout ?? ETCD_CALL_TIMEOUT_MS) },
    };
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
   * that stopped part-way hold nothing but etcd's own bytes. True when etcd cannot be reached to ask about the keys there.
   * Throws when Redis cannot be read: taken as "not in use", etcd would be copied into a store in use. Throws too when
   * etcd stops answering part-way: taken as "in use", a start would go on with a part of the settings.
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
   * with key names and no values. None where they hold the same; null where etcd cannot be reached,
   * and why where it cannot be asked or stops answering before the end.
   */
  async differencesFromEtcd(): Promise<string[] | EtcdLost | null> {
    const difference = await this.compareWithEtcd(
      await this.redisSettings(),
    ).catch((error: unknown) => {
      if (!(error instanceof EtcdLost)) throw error;
      this.logger.warn(error.message);
      return error;
    });
    if (difference === null || difference instanceof EtcdLost)
      return difference;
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

  /** Reads both stores and writes neither. null when etcd cannot be reached; EtcdLost when it stops answering later. */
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
   * `requires`: an etcd without this key is not this install's: nothing is written, and it does not count as done.
   */
  async migrate({
    markEmpty = true,
    requires,
    moveCode,
  }: MigrateOptions = {}): Promise<MigrationResult> {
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
      // Another start may set the flag at any moment: from then on Redis is in use. Asked before each write, not
      // atomically with it (the two keys may be in different Cluster slots): a setting deleted in the moment between
      // another start's flag and our SET NX comes back. The write is not undone: that start may have counted the key as
      // copied.
      const flagKey = names.key(MIGRATION_FLAG_KEY);
      const copied = async (): Promise<boolean> =>
        (await redis.get(flagKey)) === 'true';
      // False where the copy is done. Said again before each write: the flag may have been removed since.
      const markCopying = async (): Promise<boolean> =>
        (await redis.eval(SET_COPYING, 1, flagKey)) !== 0;
      const copiedByAnother = (): MigrationResult => {
        this.logger.info('Another start has copied etcd to Redis.');
        return { ...result, success: true };
      };

      // Get all keys from etcd
      const allKeys = await etcdKeys(etcd);
      this.logger.info(`Found ${allKeys.length} keys in etcd`);
      // listed is not enough: a key that goes, or comes under a lease, gives no value
      let given: string | null = null;
      if (requires !== undefined && allKeys.includes(requires)) {
        try {
          given = await etcdSetting(etcd, requires);
        } catch (error) {
          if (error instanceof GRPCDeadlineExceededError)
            result.silent = new EtcdLost(
              `etcd stopped answering at ${requires}`,
            );
          result.error = `etcd stopped answering at ${requires}: ${(error as Error).message}. Nothing was copied. Start again with etcd running and reachable at ETCD_URL.`;
          return result;
        }
      }
      if (requires !== undefined && given === null) {
        this.logger.warn(
          `etcd holds no ${requires}, so nothing was copied from it`,
        );
        return { ...result, success: true };
      }

      // Read everything first, so that a conflict or an unreadable key found here leaves Redis as it was. Only names are
      // kept: the values together may not fit in memory. A read or write that fails in the second pass leaves a part of
      // the copy in Redis under the `copying` mark: the next start finds those keys equal and copies the rest.
      const missing: string[] = [];
      const conflicts: string[] = [];
      const unreadInRedis = new Set<string>();
      const notRead = (
        key: string,
        store: 'etcd' | 'redis',
        error: unknown,
      ): void => {
        result.failedKeys.push(key);
        this.logger.error('Failed to read key', { key, store, error });
      };
      for (const [at, key] of allKeys.entries()) {
        let value: string | null;
        try {
          value = await etcdSetting(etcd, key);
        } catch (keyError) {
          if (keyError instanceof GRPCDeadlineExceededError) {
            // each later read would wait as long, and log a line of its own
            const rest = allKeys.slice(at);
            result.failedKeys = result.failedKeys.concat(rest);
            result.silent = new EtcdLost(`etcd stopped answering at ${key}`);
            this.logger.error(
              'etcd stopped answering: the remaining keys were not read',
              { key, remaining_keys: rest.length, error: keyError },
            );
            break;
          }
          notRead(key, 'etcd', keyError);
          continue;
        }
        if (value === null) {
          result.skippedKeys.push(key);
          this.logger.debug(`Skipped key (gone or leased): ${key}`);
          continue;
        }
        // the same key, with the value as it is (preserving encryption)
        let current: string | null;
        try {
          current = await redis.get(names.key(key));
        } catch (keyError) {
          unreadInRedis.add(key);
          notRead(key, 'redis', keyError);
          continue;
        }
        if (current === null) missing.push(key);
        else if (current === value) result.migratedKeys.push(key);
        else if (GENERATED_KEYS.includes(key)) result.skippedKeys.push(key);
        else conflicts.push(key);
      }

      const vanished: string[] = [];
      if (
        conflicts.length === 0 &&
        result.failedKeys.length === 0 &&
        missing.length > 0
      ) {
        // before the first write, so that a copy that stops anywhere after it is known to be one
        if (!(await markCopying())) return copiedByAnother();
        for (const [at, key] of missing.entries()) {
          let value: string | null;
          try {
            value = await etcdSetting(etcd, key);
          } catch (etcdError) {
            // every later read would fail the same way, one log line each
            const rest = missing.slice(at);
            result.failedKeys = result.failedKeys.concat(rest);
            if (etcdError instanceof GRPCDeadlineExceededError)
              result.silent = new EtcdLost(`etcd stopped answering at ${key}`);
            this.logger.error(
              'etcd stopped answering: the remaining keys were not copied',
              { key, remaining_keys: rest.length, error: etcdError },
            );
            break;
          }
          try {
            if (value === null) {
              vanished.push(key);
              result.skippedKeys.push(key);
              this.logger.debug(`Skipped key (gone or leased): ${key}`);
              continue;
            }
            if (!(await markCopying())) return copiedByAnother();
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
        const lacked = new Set(missing);
        const settled = new Set([
          ...result.migratedKeys,
          ...result.skippedKeys,
          ...conflicts,
        ]);
        result.error = conflictMessage(
          conflicts,
          missing.filter((key) => !settled.has(key)).length,
          // one that failed in the second pass is in `missing`
          {
            etcd: result.failedKeys.filter(
              (key) => !lacked.has(key) && !unreadInRedis.has(key),
            ).length,
            redis: unreadInRedis.size,
          },
          names.prefix,
          [
            ...(unfinished(await redis.get(flagKey))
              ? markedDoneByHand(flagKey, this.config.redis.db)
              : STOP_ETCD),
            // `requires` is set where the install has no settings yet: keeping Redis as it is would not start it
            ...(requires !== undefined && missing.includes(requires)
              ? [
                  `Redis has no ${requires}: keeping Redis, the app then stops and prints the PIPESHUB_STORES_CHANGE code to set.`,
                ]
              : []),
          ],
        );
        return result;
      }
      if (result.failedKeys.length > 0) {
        if (await copied().catch(() => false)) return copiedByAnother();
        result.error =
          `${String(result.failedKeys.length)} key(s) could not be copied from etcd to Redis: ${named(result.failedKeys)}. ` +
          'etcd is unchanged. Start again to copy what is missing; the log above has the cause for each key.';
        return result;
      }

      // an etcd emptied under the copy, or restarted without its data, has not been copied
      if (missing.length > 0 && vanished.length === missing.length) {
        if (await copied()) return copiedByAnother();
        result.error = `etcd no longer holds the ${String(missing.length)} key(s) it listed, so they were not copied: ${named(missing)}. Start again.`;
        return result;
      }
      const nothingFound =
        missing.length === 0 && result.migratedKeys.length === 0;
      const marked = nothingFound && unfinished(await redis.get(flagKey));
      if (marked) {
        const start =
          'etcd holds no settings, and a copy from it was not finished. Start again with the etcd that holds them, or';
        // recorded on etcd, the flag set by hand does not leave it: only the move code does
        result.error = moveCode
          ? `${start}, to run on what Redis holds, set PIPESHUB_STORES_CHANGE=${moveCode} where the app runs (Helm: extraEnv).`
          : [
              `${start} set`,
              `the Redis key ${flagKey} to true to run on what Redis holds:`,
              ...setFlagCommands(flagKey, this.config.redis.db),
            ].join('\n');
        return result;
      }

      // Set the migration flag. `missing`: the mark written for them must not outlast a copy that ran to its end.
      const emptyCounts = markEmpty && nothingFound;
      if (emptyCounts || result.migratedKeys.length > 0 || missing.length > 0) {
        // whichever read or write lost it: a copy is done only where Redis itself holds it. The mark stays, and the
        // next start asks etcd again.
        if (
          requires !== undefined &&
          (await redis.get(names.key(requires))) === null
        ) {
          result.error = `etcd no longer holds ${requires}, so the copy is not finished. Start again.`;
          return result;
        }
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
      if (error instanceof EtcdLost) result.silent = error;
      result.error = error.message;
      this.logger.error('Migration failed', { error });
      return result;
    } finally {
      await this.disconnect();
    }
  }

  private async connect(): Promise<void> {
    // Connect to etcd
    this.etcdClient = new Etcd3(this.etcdOptions());

    // Connect to Redis
    this.redisClient = this.redisProvider().createClient();
  }

  private async disconnect(): Promise<void> {
    if (this.etcdClient) {
      await this.etcdClient.close();
      this.etcdClient = null;
    }
    if (this.redisClient) {
      // a client that cannot be closed must not replace the result, or the error, of what used it
      await this.redisClient.quit().catch(() => undefined);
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
 * 2. etcd is available and has data (EtcdLost where it cannot be asked and may be there)
 *
 * When KV_STORE_TYPE=redis, Redis is expected to already have configuration data
 * (either from admin panel setup or previous migration).
 */
export async function checkAndMigrateIfNeeded(
  config: MigrationConfig,
  options: MigrateOptions = {},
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
