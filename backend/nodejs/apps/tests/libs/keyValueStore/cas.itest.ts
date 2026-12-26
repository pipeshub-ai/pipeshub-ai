/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import { randomBytes } from 'node:crypto';
import { RedisDistributedKeyValueStore } from '../../../src/libs/keyValueStore/providers/RedisDistributedKeyValueStore';
import { Etcd3DistributedKeyValueStore } from '../../../src/libs/keyValueStore/providers/Etcd3DistributedKeyValueStore';
import { PostgresDistributedKeyValueStore } from '../../../src/libs/keyValueStore/providers/PostgresDistributedKeyValueStore';
import { DistributedKeyValueStore } from '../../../src/libs/keyValueStore/keyValueStore';
import { ensurePgRuntime } from '../../../src/libs/db/runtime-boot';
import { configurePg } from '../../../src/libs/db';
import { checkAGuardedWriteNeedsTheGuardInTheSameOperation } from './casCases';

/**
 * compareAndSet on each real backend. `false` only for a real conflict; a backend error
 * throws. Run with `npm run test:kv-cas` against real services; it fails, not skips, when one is missing.
 *
 *   KV_IT_REDIS_HOST/PORT (127.0.0.1:6389), KV_IT_ETCD_HOST/PORT (127.0.0.1:2389),
 *   PG_RUNTIME_TEST_URL = node login of a migrated database, reached directly.
 */
const need = (name: string, value: string | undefined): string => {
  if (!value) throw new Error(`${name} is required: a CAS test that skips proves nothing`);
  return value;
};
const ser = (v: string) => Buffer.from(v);
const de = (b: Buffer) => b.toString();
const id = () => randomBytes(6).toString('hex');

interface Backend {
  name: string;
  make: () => DistributedKeyValueStore<string>;
  key: () => string;
  /** A call that makes the real backend itself fail, not a stub. */
  failingKey: () => Promise<{ store: DistributedKeyValueStore<string>; key: string }>;
}

const redisHost = process.env.KV_IT_REDIS_HOST ?? '127.0.0.1';
const redisPort = Number(process.env.KV_IT_REDIS_PORT ?? 6389);
const etcdHost = process.env.KV_IT_ETCD_HOST ?? '127.0.0.1';
const etcdPort = Number(process.env.KV_IT_ETCD_PORT ?? 2389);

const redisStore = (prefix: string) =>
  new RedisDistributedKeyValueStore<string>(
    { host: redisHost, port: redisPort, keyPrefix: prefix } as any,
    ser,
    de,
  );

const backends: Backend[] = [
  {
    name: 'redis',
    make: () => redisStore(`cas-it:${id()}:`),
    key: () => `/it/cas/${id()}`,
    // The key holds a hash: the Lua GET answers WRONGTYPE, an error from the server.
    failingKey: async () => {
      const prefix = `cas-it:${id()}:`;
      const store = redisStore(prefix);
      const key = `/it/cas/${id()}`;
      await (store as any).client.hset(`${prefix}${key}`, 'f', 'v');
      return { store, key };
    },
  },
  {
    name: 'etcd',
    make: () =>
      new Etcd3DistributedKeyValueStore<string>(
        { host: etcdHost, port: etcdPort, dialTimeout: 2000 },
        ser,
        de,
      ),
    key: () => `/it/cas/${id()}`,
    // Nothing listens there: the transaction cannot be sent.
    failingKey: async () => ({
      store: new Etcd3DistributedKeyValueStore<string>(
        { host: '127.0.0.1', port: 1, dialTimeout: 500 },
        ser,
        de,
      ),
      key: `/it/cas/${id()}`,
    }),
  },
  {
    name: 'postgres',
    make: () => new PostgresDistributedKeyValueStore<string>(ser, de),
    key: () => `/it/cas/${id()}`,
    // A NUL in a text key is rejected by the server (22021).
    failingKey: async () => ({
      store: new PostgresDistributedKeyValueStore<string>(ser, de),
      key: `/it/cas/\u0000${id()}`,
    }),
  },
];

for (const backend of backends) {
  describe(`compareAndSet on real ${backend.name}`, function () {
    this.timeout(60_000);

    before(() => {
      if (backend.name === 'postgres') {
        process.env.PG_NODE_URL = need('PG_RUNTIME_TEST_URL', process.env.PG_RUNTIME_TEST_URL);
        process.env.PG_POOLER = 'none';
        ensurePgRuntime();
      }
    });
    after(() => {
      if (backend.name === 'postgres') configurePg(undefined);
    });

    it('returns false for a conflict, true for a win, and never writes on a conflict', async () => {
      const store = backend.make();
      const key = backend.key();
      expect(await store.compareAndSet(key, null, 'v1')).to.equal(true);
      expect(await store.compareAndSet(key, null, 'v2')).to.equal(false);
      expect(await store.compareAndSet(key, 'stale', 'v3')).to.equal(false);
      expect(await store.getKey(key)).to.equal('v1');
      expect(await store.compareAndSet(key, 'v1', 'v4')).to.equal(true);
      expect(await store.getKey(key)).to.equal('v4');
      expect(await store.compareAndSet(key, 'v1', 'v5')).to.equal(false);
    });

    it('lets exactly one of many concurrent writers win', async () => {
      const store = backend.make();
      const key = backend.key();
      await store.compareAndSet(key, null, 'v0');
      const results = await Promise.all(
        Array.from({ length: 20 }, (_, i) => store.compareAndSet(key, 'v0', `w${i}`)),
      );
      expect(results.filter(Boolean)).to.have.length(1);
    });

    it('lands a guarded write or delete only while the guard key holds the guard value (the key fence)', async () => {
      const key = backend.key();
      await checkAGuardedWriteNeedsTheGuardInTheSameOperation(backend.make(), key, `${key}-fence`);
    });

    it('throws when the backend fails, instead of reporting a conflict', async () => {
      const { store, key } = await backend.failingKey();
      let outcome: unknown;
      try {
        outcome = await store.compareAndSet(key, 'x', 'y');
      } catch (error) {
        outcome = error;
      }
      expect(outcome, `expected a throw, got ${String(outcome)}`).to.be.instanceOf(Error);
    });
  });
}
