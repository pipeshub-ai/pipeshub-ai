/**
 * What a configuration key is called in Redis, for everything that reads or writes one: the store the application uses
 * and the etcd copy alike. `namespace` is the provider's `keyNamespace` (REDIS_KEY_NAMESPACE); installs that share one
 * Redis are kept apart by it.
 */
export const DEFAULT_KV_PREFIX = 'pipeshub:kv:';
const CACHE_INVALIDATION_CHANNEL = 'pipeshub:cache:invalidate';

export interface RedisKvNames {
  /** In front of every configuration key. */
  prefix: string;
  key: (name: string) => string;
  /** SCAN MATCH for the keys whose name starts with `under`; a glob character in a name stands for itself. */
  pattern: (under?: string) => string;
  invalidationChannel: string;
}

export function redisKvNames(
  namespace: string,
  keyPrefix?: string,
): RedisKvNames {
  const inNamespace = (name: string): string =>
    namespace === '' ? name : `${namespace}:${name}`;
  const prefix = inNamespace(
    keyPrefix === undefined || keyPrefix === '' ? DEFAULT_KV_PREFIX : keyPrefix,
  );
  return {
    prefix,
    key: (name) => `${prefix}${name}`,
    pattern: (under = '') =>
      `${`${prefix}${under}`.replace(/[*?[\]\\]/g, '\\$&')}*`,
    invalidationChannel: inNamespace(CACHE_INVALIDATION_CHANNEL),
  };
}
