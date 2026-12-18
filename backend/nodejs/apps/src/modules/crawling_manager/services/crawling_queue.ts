import { RedisConfig } from '../../../libs/types/redis.types';
import { redisConnectionConfigFromHostPort } from '../../../libs/services/redis/connectionConfig';
import { getRedisProvider } from '../../../libs/services/redis/connectionProviderFactory';
import { IRedisConnectionProvider } from '../../../libs/services/redis/connectionProvider.interface';

/**
 * Shared BullMQ wiring for the crawling queue.
 *
 * The scheduler and the worker must agree on the prefix down to the character
 * — BullMQ addresses a queue by `<prefix>:<queue name>`, so a mismatch leaves
 * the worker listening on a queue nothing writes to, with no error anywhere.
 * Keeping the derivation in one place is the only way that stays true when
 * `REDIS_KEY_NAMESPACE` is set.
 */

/**
 * The hash tag is what makes BullMQ usable on Redis Cluster / MemoryDB at all:
 * its job-state transitions are Lua scripts touching several keys per queue,
 * so every key has to hash to one slot. A namespace goes *inside* the braces
 * so two deployments sharing one endpoint get different slots rather than
 * colliding on the same one.
 */
export function crawlingQueuePrefix(provider: IRedisConnectionProvider): string {
  const namespace = provider.keyNamespace;
  return namespace ? `{${namespace}-crawling}` : '{crawling}';
}

export function crawlingRedisProvider(
  redisConfig: RedisConfig,
): IRedisConnectionProvider {
  return getRedisProvider(
    redisConnectionConfigFromHostPort({
      host: redisConfig.host,
      port: redisConfig.port,
      username: redisConfig.username,
      password: redisConfig.password,
      db: redisConfig.db,
      tls: redisConfig.tls,
    }),
  );
}

/**
 * Idle tuning shared by every BullMQ worker on the crawling queues.
 *
 * An idle worker waits on `BZPOPMIN` and, each time it times out (`drainDelay`), runs a round of about eight commands to
 * look for work. At BullMQ's default of 5 s that is about 1.7 commands a second per worker with nothing to do. A new job
 * pushes a marker that ends the wait at once, and a delayed job sets the wait to its own due time, so a longer
 * `drainDelay` costs no latency; it only spaces the empty rounds. 30 s matches `stalledInterval`, so the stalled-job
 * check is the only other periodic call.
 */
export const CRAWLING_WORKER_DRAIN_DELAY_SECONDS = 30;
