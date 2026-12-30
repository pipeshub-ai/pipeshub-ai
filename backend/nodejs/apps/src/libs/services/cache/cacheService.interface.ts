import { CacheOptions } from '../../types/redis.types';

/**
 * Storage-neutral cache contract (R16). Callers depend on this instead of
 * the concrete `RedisService` so a non-Redis cache backend can be swapped
 * in without touching session/health-check call sites.
 */
export interface ICacheService {
  get<T>(key: string, options?: CacheOptions): Promise<T | null>;
  set(key: string, value: unknown, options?: CacheOptions): Promise<void>;
  delete(key: string, options?: CacheOptions): Promise<void>;
  /** Removes `key` and returns its value, or null when absent, in one step: of two concurrent takes only one gets it. */
  take<T>(key: string, options?: CacheOptions): Promise<T | null>;
  /** Saves `value` only when `key` is absent (or expired), in one step; true when it saved. Expires after `ttl` seconds. */
  setIfAbsent(
    key: string,
    value: unknown,
    options?: CacheOptions,
  ): Promise<boolean>;
  /** Adds `by` (1 when left out) and returns the new count. */
  increment(
    key: string,
    options?: CacheOptions & { by?: number },
  ): Promise<number>;
  disconnect(): Promise<void>;
  isConnected(): boolean;
}
