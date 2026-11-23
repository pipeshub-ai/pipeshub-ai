import { ComparatorBuilder, Etcd3 } from 'etcd3';
import { DistributedKeyValueStore, WriteGuard } from '../keyValueStore';
import { ConfigurationManagerStoreConfig } from '../../../modules/configuration_manager/config/config';
import { KeyAlreadyExistsError, KeyNotFoundError } from '../../errors/etcd.errors';
import { Logger } from '../../services/logger.service';
export class Etcd3DistributedKeyValueStore<T> implements DistributedKeyValueStore<T>
{
  private client: Etcd3;
  private serializer;
  private deserializer;

  constructor(
    config: ConfigurationManagerStoreConfig,
    serializer: (value: T) => Buffer,
    deserializer: (buffer: Buffer) => T,
  ) {
    const hostWithPort = config.port ? `${config.host}:${config.port}` : config.host;

    this.client = new Etcd3({
      hosts: [hostWithPort],
      dialTimeout: config.dialTimeout,
    });
    this.serializer = serializer;
    this.deserializer = deserializer;
  }

  async createKey(key: string, value: T): Promise<void> {
    const existingValue = await this.client.get(key).buffer();
    if (existingValue !== null) {
      throw new KeyAlreadyExistsError(`Key "${key}" already exists.`);
    }
    await this.client.put(key).value(this.serializer(value));
  }

  async setWithExpiry(
    key: string,
    value: T,
    ttlSeconds: number,
  ): Promise<void> {
    // A fresh lease per write: it expires on its own, so a crashed writer leaves nothing behind.
    const lease = this.client.lease(ttlSeconds, { autoKeepAlive: false });
    await lease.put(key).value(this.serializer(value));
  }

  async updateValue(key: string, value: T): Promise<void> {
    const existingValue = await this.client.get(key).buffer();
    if (existingValue === null) {
      throw new KeyNotFoundError(`Key "${key}" does not exist.`);
    }
    await this.client.put(key).value(this.serializer(value));
  }

  async getKey(key: string): Promise<T | null> {
    const buffer = await this.client.get(key).buffer();
    return buffer ? this.deserializer(buffer) : null;
  }

  async deleteKey(key: string): Promise<void> {
    await this.client.delete().key(key);
  }

  async getAllKeys(): Promise<string[]> {
    return await this.client.getAll().keys();
  }

  async watchKey(
    key: string,
    callback: (value: T | null) => void,
  ): Promise<void> {
    const watcher = await this.client.watch().key(key).create();
    watcher.on('put', (res) =>
      callback(this.deserializer(Buffer.from(res.value))),
    );
    watcher.on('delete', () => callback(null));
  }

  async listKeysInDirectory(directory: string): Promise<string[]> {
    return await this.client.getAll().prefix(directory).keys();
  }

  async compareAndSet(
    key: string,
    expectedValue: T | null,
    newValue: T,
    guard?: WriteGuard<T>,
  ): Promise<boolean> {
    const newBuffer = this.serializer(newValue);
    const expectedBuffer = expectedValue !== null ? this.serializer(expectedValue) : null;

    // One transaction: compare and put are applied together or not at all. `succeeded` is false
    // only when the compare failed; a transport or auth failure rejects and is not a conflict.
    const compare =
      expectedBuffer === null
        ? this.client.if(key, 'Version', '==', 0)
        : this.client.if(key, 'Value', '==', expectedBuffer);
    const result = await this.withGuard(compare, guard)
      .then(this.client.put(key).value(newBuffer))
      .commit();
    return result.succeeded;
  }

  async compareAndDelete(
    key: string,
    expectedValue: T,
    guard?: WriteGuard<T>,
  ): Promise<boolean> {
    const compare = this.client.if(
      key,
      'Value',
      '==',
      this.serializer(expectedValue),
    );
    const result = await this.withGuard(compare, guard)
      .then(this.client.delete().key(key))
      .commit();
    return result.succeeded;
  }

  /** The guard as one more compare of the same transaction; etcd fails a value compare on a missing key. */
  private withGuard(
    builder: ComparatorBuilder,
    guard?: WriteGuard<T>,
  ): ComparatorBuilder {
    return guard === undefined
      ? builder
      : builder.and(guard.key, 'Value', '==', this.serializer(guard.value));
  }

  /**
   * Health check for etcd store.
   * TODO: Remove this method when all deployments migrate to Redis KV store.
   */
  async healthCheck(): Promise<boolean> {
    try {
      await this.client.maintenance.status();
      return true;
    } catch (error) {
      return false;
    }
  }

  async publishCacheInvalidation(key: string): Promise<void> {
    Logger.getInstance().warn(
      `Cache invalidation for key ${key} is not implemented for etcd`,
      { service: 'Etcd3DistributedKeyValueStore' },
    );
  }
}
