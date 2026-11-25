import type { EtcdAuthAdmin } from './etcd-auth';
/**
 * A write guard: the write lands only if `key` still holds exactly `value`, compared by the backend in the same
 * operation as the write (the key fence: a SECRET_KEY change can't slip in between a check and the write).
 */
export interface WriteGuard<T> {
  key: string;
  value: T;
}

export interface DistributedKeyValueStore<T> {
  createKey(key: string, value: T): Promise<void>;
  updateValue(key: string, value: T): Promise<void>;
  getKey(key: string): Promise<T | null>;
  deleteKey(key: string): Promise<void>;
  getAllKeys(): Promise<string[]>;
  watchKey(key: string, callback: (value: T | null) => void): Promise<void>;
  listKeysInDirectory(directory: string): Promise<string[]>;
  /** `false` when another writer changed the key, or (with `guard`) the guard key; a backend failure throws. */
  compareAndSet(
    key: string,
    expectedValue: T | null,
    newValue: T,
    guard?: WriteGuard<T>,
  ): Promise<boolean>;
  /** Deletes `key` only if it still holds `expectedValue` (and, with `guard`, the guard key its value), in one operation. */
  compareAndDelete(
    key: string,
    expectedValue: T,
    guard?: WriteGuard<T>,
  ): Promise<boolean>;
  /** Writes `value` (creating or replacing) so that it expires after `ttlSeconds`: leases, never stored secrets. */
  setWithExpiry(key: string, value: T, ttlSeconds: number): Promise<void>;
  healthCheck(): Promise<boolean>;
  publishCacheInvalidation(key: string): Promise<void>;
  /** etcd only (R38IDENT-FU-9): its role-based auth, as this process's certificate's user. */
  authAdmin?(): EtcdAuthAdmin | null;
}
