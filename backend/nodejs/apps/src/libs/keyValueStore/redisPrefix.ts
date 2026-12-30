import { redisKvNames } from './providers/redisKvNames';

/** The prefix the Redis settings store keeps its keys under, going by the environment. */
export const redisPrefixOf = (env: NodeJS.ProcessEnv): string =>
  redisKvNames(env.REDIS_KEY_NAMESPACE ?? '', env.REDIS_KV_PREFIX).prefix;
