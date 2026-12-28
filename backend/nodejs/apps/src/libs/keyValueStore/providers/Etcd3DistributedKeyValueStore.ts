import { ComparatorBuilder, Etcd3 } from 'etcd3';
import { DistributedKeyValueStore, WriteGuard } from '../keyValueStore';
import { ConfigurationManagerStoreConfig } from '../../../modules/configuration_manager/config/config';
import { KeyAlreadyExistsError, KeyNotFoundError } from '../../errors/etcd.errors';
import { Logger } from '../../services/logger.service';
import { classifyError } from '../../utils/error-class';
import { etcdCredentials } from '../etcd-tls';
import { Etcd3AuthAdmin, EtcdAuthAdmin, etcdClientUser } from '../etcd-auth';

/** proto3 leaves a false `succeeded` out of the answer, whatever etcd3's types say. */
const isSucceeded = (answer: { succeeded?: boolean }): boolean =>
  answer.succeeded === true;

export class Etcd3DistributedKeyValueStore<T> implements DistributedKeyValueStore<T>
{
  private client: Etcd3;
  private serializer;
  private deserializer;
  private readonly clientUser: string | null;

  constructor(
    config: ConfigurationManagerStoreConfig,
    serializer: (value: T) => Buffer,
    deserializer: (buffer: Buffer) => T,
  ) {
    const hostWithPort = config.port ? `${config.host}:${config.port}` : config.host;

    const credentials = etcdCredentials(config.tls);
    this.client = new Etcd3({
      hosts: [hostWithPort],
      dialTimeout: config.dialTimeout,
      ...(credentials ? { credentials } : {}),
    });
    this.serializer = serializer;
    this.deserializer = deserializer;
    this.clientUser = etcdClientUser(config.tls);
  }

  /** Role-based auth administration, as the user this client's certificate names; null without a certificate. */
  authAdmin(): EtcdAuthAdmin | null {
    return this.clientUser === null
      ? null
      : new Etcd3AuthAdmin(this.client.auth, this.clientUser);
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
    watcher.on('error', (ended: unknown) => {
      void this.watchAgain(key, callback, ended);
    });
  }

  /**
   * etcd ends a watch for good when it comes back from a disconnect and the history it would go on from is compacted
   * by then. Watched again from now on, and the value is passed on as it stands: it may have changed in between.
   */
  private async watchAgain(
    key: string,
    callback: (value: T | null) => void,
    ended: unknown,
  ): Promise<void> {
    const logger = Logger.getInstance();
    logger.warn('kv.etcd.watch_ended', { error_class: classifyError(ended) });
    try {
      const meanwhile = { changed: false };
      await this.watchKey(key, (value) => {
        meanwhile.changed = true;
        callback(value);
      });
      const now = await this.getKey(key);
      // A change the new watch reported meanwhile is newer than what was read, or the same.
      if (!meanwhile.changed) callback(now);
    } catch (error) {
      logger.error('kv.etcd.watch_lost', { error_class: classifyError(error) });
    }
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
        ? this.client.if(key, 'Create', '==', 0)
        : this.client.if(key, 'Value', '==', expectedBuffer);
    // A replace keeps the key's lease (its expiry), as the other stores do (ADR-KEY-01).
    const put = this.client.put(key).value(newBuffer);
    const result = await this.withGuard(compare, guard)
      .then(expectedBuffer === null ? put : put.ignoreLease())
      .commit();
    return isSucceeded(result);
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
    return isSucceeded(result);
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
