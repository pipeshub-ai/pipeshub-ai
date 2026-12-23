import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { createMockLogger } from '../../helpers/mock-logger';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import { KeyValueStoreFactory } from '../../../src/libs/keyValueStore/keyValueStoreFactory';
import { InMemoryKeyValueStore } from '../../../src/libs/keyValueStore/providers/InMemoryKeyValueStore';
import {
  FENCE_KEY,
  KeyFenced,
  fingerprintOfSecret,
  resetKeyFenceMemory,
} from '../../../src/libs/secrets/keyFence';
import { InvalidConfigKey, isSecretBearing } from '../../../src/libs/secrets/secretKeys';
import { updateConfig, type Cipher } from '../../../src/libs/secrets/updateConfig';
import { SecretUnavailable } from '../../../src/libs/errors/encryption.errors';
import { ConfigurationManagerConfig } from '../../../src/modules/configuration_manager/config/config';

/**
 * The key fence is compared in the same store operation as the write it guards (Python:
 * tests/unit/config/test_key_fence_atomic.py). The race: a process holding key A reads the fence (it names A), then
 * `recover adopt-key` moves the fence to key B, then the process writes a secret encrypted with A. A fence read before
 * the write cannot stop that; a write that compares the fence itself can. Here the fence moves at the last moment,
 * inside the backend call that does the write, and every secret write and delete must be refused with nothing changed.
 */
const A = 'key-A-random-enough';
const B = 'key-B-random-enough';
const KEY = 'org1/services/smtp';
const NEW_KEY = 'org1/services/webSearch';
const SMTP = JSON.stringify({ host: 'smtp.example', fromEmail: 'a@example.com', password: 'pw' });
const fence = (secret: string) => JSON.stringify({ v: 1, fp: fingerprintOfSecret(secret), since: '2026-11-17T00:00:00Z' });

const cipher: Cipher = {
  encrypt: (t) => `aa:bb:${Buffer.from(t).toString('hex')}`,
  decrypt: (t) => {
    const m = /^aa:bb:([0-9a-f]+)$/.exec(t);
    if (!m) throw new SecretUnavailable('tag_failure');
    return Buffer.from(m[1]!, 'hex').toString();
  },
};

const config = {
  storeType: 'etcd3',
  storeConfig: { host: 'http://localhost', port: 2379, dialTimeout: 2000 },
  redisConfig: { host: 'localhost', port: 6379, db: 0, keyPrefix: 'pipeshub:kv:' },
  secretKey: A,
  algorithm: 'aes-256-gcm',
} as ConfigurationManagerConfig;

/** Every backend write and delete of another key first moves the fence to key B: adopt-key between check and write. */
const adoptBInsideTheWrite = (inner: InMemoryKeyValueStore<string>): void => {
  const target = inner as unknown as Record<string, (...args: unknown[]) => Promise<unknown>>;
  for (const name of ['compareAndSet', 'compareAndDelete', 'createKey', 'updateValue', 'deleteKey']) {
    if (typeof target[name] !== 'function') continue;
    const original = target[name]!.bind(inner);
    target[name] = async (key: unknown, ...rest: unknown[]) => {
      if (key !== FENCE_KEY) (inner as unknown as { store: Map<string, string> }).store.set(FENCE_KEY, fence(B));
      return original(key, ...rest);
    };
  }
};

describe('key fence inside the write (Node)', () => {
  let inner: InMemoryKeyValueStore<string>;
  let kv: KeyValueStoreService;
  let savedSecret: string | undefined;
  let savedStrict: string | undefined;

  beforeEach(async () => {
    savedSecret = process.env.SECRET_KEY;
    savedStrict = process.env.CONFIG_STRICT_SECRET_WRITES;
    process.env.SECRET_KEY = A;
    resetKeyFenceMemory();
    (KeyValueStoreService as unknown as { instance: unknown }).instance = undefined;
    inner = new InMemoryKeyValueStore<string>();
    await inner.createKey(FENCE_KEY, fence(A));
    await inner.createKey(KEY, cipher.encrypt(SMTP));
    sinon.stub(KeyValueStoreFactory, 'createStore').returns(inner as never);
    sinon
      .stub(require('../../../src/libs/services/logger.service').Logger, 'getInstance')
      .returns(createMockLogger());
    kv = KeyValueStoreService.getInstance(config);
    await kv.connect();
  });

  afterEach(() => {
    sinon.restore();
    resetKeyFenceMemory();
    if (savedSecret === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = savedSecret;
    if (savedStrict === undefined) delete process.env.CONFIG_STRICT_SECRET_WRITES;
    else process.env.CONFIG_STRICT_SECRET_WRITES = savedStrict;
    (KeyValueStoreService as unknown as { instance: unknown }).instance = undefined;
  });

  it('uses secret-bearing keys', () => {
    expect(isSecretBearing(KEY)).to.equal(true);
    expect(isSecretBearing(NEW_KEY)).to.equal(true);
  });

  const operations: Record<string, (kv: KeyValueStoreService, before: string) => Promise<unknown>> = {
    updateConfig: (kv) =>
      updateConfig<Record<string, string>>(kv, cipher, KEY, (current) => ({ ...current, host: 'other' })),
    'set (create)': (kv) => kv.set(NEW_KEY, cipher.encrypt('{"providers":[]}')),
    'set (overwrite, roll-back switch)': (kv) => {
      process.env.CONFIG_STRICT_SECRET_WRITES = 'false';
      return kv.set(KEY, cipher.encrypt('{"host":"other"}'));
    },
    compareAndSet: (kv, before) => kv.compareAndSet(KEY, before, cipher.encrypt('{"host":"other"}')),
    'compareAndSet (create)': (kv) => kv.compareAndSet(NEW_KEY, null, cipher.encrypt('{}')),
    delete: (kv) => kv.delete(KEY),
  };

  for (const [name, run] of Object.entries(operations)) {
    it(`a fence moved between the check and the write stops ${name}`, async () => {
      const before = (await inner.getKey(KEY))!;
      adoptBInsideTheWrite(inner);
      const outcome = await run(kv, before).then(
        () => 'wrote',
        (error) => error,
      );
      expect(outcome).to.be.instanceOf(KeyFenced);
      expect(await inner.getKey(KEY)).to.equal(before);
      expect(await inner.getKey(NEW_KEY)).to.equal(null);
    });
  }

  it('lands every guarded write while the fence is unchanged', async () => {
    await updateConfig<Record<string, string>>(kv, cipher, KEY, (current) => ({ ...current, host: 'other' }));
    expect(JSON.parse(cipher.decrypt((await inner.getKey(KEY))!)).host).to.equal('other');
    await kv.set(NEW_KEY, cipher.encrypt('{}'));
    expect(await inner.getKey(NEW_KEY)).to.equal(cipher.encrypt('{}'));
    const now = (await inner.getKey(KEY))!;
    expect(await kv.compareAndSet(KEY, 'stale', 'x')).to.equal(false); // a plain conflict stays a conflict
    expect(await kv.compareAndSet(KEY, now, cipher.encrypt(SMTP))).to.equal(true);
    await kv.delete(NEW_KEY);
    expect(await inner.getKey(NEW_KEY)).to.equal(null);
    await kv.delete(NEW_KEY); // nothing stored: nothing to do
  });

  it('refuses a key name with a control character in every write and delete, before the store is touched', async () => {
    // Python's primitive refuses the same names (test_key_fence_and_recover / check_key_name): a name that differs from
    // the stored key only by an invisible character would read, fence and audit as one key and act on another.
    for (const key of ['/services/endpoints\n', 'org1/services/smtp\u2028', '/migrations/kb_apps_v1\u0000']) {
      await inner.createKey(key, 'kept');
      const attempts: Record<string, () => Promise<unknown>> = {
        set: () => kv.set(key, '{}'),
        compareAndSet: () => kv.compareAndSet(key, 'kept', '{}'),
        setWithExpiry: () => kv.setWithExpiry(key, '{}', 60),
        delete: () => kv.delete(key),
      };
      for (const [name, run] of Object.entries(attempts)) {
        const outcome = await run().then(() => 'accepted', (error) => error);
        expect(outcome, `${name} ${JSON.stringify(key)}`).to.be.instanceOf(InvalidConfigKey);
      }
      expect(await inner.getKey(key)).to.equal('kept');
    }
  });

  it('writes a plain key without the fence', async () => {
    adoptBInsideTheWrite(inner);
    await kv.set('/services/endpoints', '{"x":1}');
    expect(await inner.getKey('/services/endpoints')).to.equal('{"x":1}');
  });
});
