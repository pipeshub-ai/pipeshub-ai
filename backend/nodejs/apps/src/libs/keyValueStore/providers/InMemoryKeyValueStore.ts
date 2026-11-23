import { DistributedKeyValueStore, WriteGuard } from '../keyValueStore';
import { EtcdOperationNotSupportedError, KeyAlreadyExistsError, KeyNotFoundError } from '../../errors/etcd.errors';

export class InMemoryKeyValueStore<T> implements DistributedKeyValueStore<T> {
  private store: Map<string, T> = new Map();
  private expiresAt: Map<string, number> = new Map();

  setWithExpiry(key: string, value: T, ttlSeconds: number): Promise<void> {
    this.store.set(key, value);
    this.expiresAt.set(key, Date.now() + ttlSeconds * 1000);
    return Promise.resolve();
  }

  private dropIfExpired(key: string): void {
    const at = this.expiresAt.get(key);
    if (at !== undefined && at <= Date.now()) {
      this.store.delete(key);
      this.expiresAt.delete(key);
    }
  }

  async createKey(key: string, value: T): Promise<void> {
    if (this.store.has(key)) {
      throw new KeyAlreadyExistsError(`Key "${key}" already exists.`);
    }
    this.store.set(key, value);
  }

  async updateValue(key: string, value: T): Promise<void> {
    if (!this.store.has(key)) {
      throw new KeyNotFoundError(`Key "${key}" does not exist.`);
    }
    this.store.set(key, value);
  }

  async getKey(key: string): Promise<T | null> {
    this.dropIfExpired(key);
    return this.store.get(key) ?? null;
  }

  async deleteKey(key: string): Promise<void> {
    this.store.delete(key);
  }

  async getAllKeys(): Promise<string[]> {
    return Array.from(this.store.keys());
  }

  async watchKey(
    _key: string,
    _callback: (value: T | null) => void,
  ): Promise<void> {
    // In-memory implementation does not support watching keys.
    throw new EtcdOperationNotSupportedError('Watch operation is not supported in the in-memory store.');
  }

  async listKeysInDirectory(directory: string): Promise<string[]> {
    const keys = Array.from(this.store.keys());
    return keys.filter((key) => key.startsWith(directory));
  }

  /** Deep equality as the CAS compares values: strict for primitives, JSON for objects. */
  private static same(currentValue: unknown, expectedValue: unknown): boolean {
    if (currentValue === expectedValue) return true;
    if (
      typeof currentValue === 'object' &&
      typeof expectedValue === 'object' &&
      currentValue !== null &&
      expectedValue !== null
    ) {
      try {
        return JSON.stringify(currentValue) === JSON.stringify(expectedValue);
      } catch {
        return false;
      }
    }
    return false;
  }

  /** The guard holds when its key is present and equal; JS runs this and the write with no await between them. */
  private guardHolds(guard: WriteGuard<T> | undefined): boolean {
    if (guard === undefined) return true;
    this.dropIfExpired(guard.key);
    const current = this.store.get(guard.key);
    return (
      current !== undefined && InMemoryKeyValueStore.same(current, guard.value)
    );
  }

  async compareAndSet(
    key: string,
    expectedValue: T | null,
    newValue: T,
    guard?: WriteGuard<T>,
  ): Promise<boolean> {
    if (!this.guardHolds(guard)) return false;
    this.dropIfExpired(key);
    const currentValue = this.store.get(key) ?? null;
    const matches =
      expectedValue === null
        ? currentValue === null
        : currentValue !== null &&
          InMemoryKeyValueStore.same(currentValue, expectedValue);
    if (!matches) return false;
    this.store.set(key, newValue);
    return true;
  }

  compareAndDelete(
    key: string,
    expectedValue: T,
    guard?: WriteGuard<T>,
  ): Promise<boolean> {
    if (!this.guardHolds(guard)) return Promise.resolve(false);
    this.dropIfExpired(key);
    const currentValue = this.store.get(key);
    if (
      currentValue === undefined ||
      !InMemoryKeyValueStore.same(currentValue, expectedValue)
    ) {
      return Promise.resolve(false);
    }
    this.store.delete(key);
    this.expiresAt.delete(key);
    return Promise.resolve(true);
  }

  /**
   * Health check for in-memory store.
   * Always returns true since the store is in-memory and always available.
   */
  async healthCheck(): Promise<boolean> {
    return true;
  }

  /**
   * Cache invalidation is a no-op for in-memory store since there is no distributed cache.
   */
  async publishCacheInvalidation(_key: string): Promise<void> {
    // No-op: in-memory store has no distributed cache to invalidate
  }
}
