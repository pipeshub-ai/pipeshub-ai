import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import {
  OutageGuardedKeyValueStore,
  isStoreUnreachable,
} from '../../../src/libs/keyValueStore/outageGuard';
import { InMemoryKeyValueStore } from '../../../src/libs/keyValueStore/providers/InMemoryKeyValueStore';
import { KeyAlreadyExistsError } from '../../../src/libs/errors/etcd.errors';
import {
  CONFIG_STORE_UNAVAILABLE,
  ConfigConflict,
  ConfigStoreUnavailable,
} from '../../../src/libs/errors/encryption.errors';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import { KeyValueStoreFactory } from '../../../src/libs/keyValueStore/keyValueStoreFactory';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';

/**
 * A stopped store answered 500 and a paused one hung the request. Both are now ConfigStoreUnavailable
 * (503, CONFIG_STORE_UNAVAILABLE) within one bounded time. The same cases run against real Redis, etcd and
 * PostgreSQL in outage.itest.ts (npm run test:kv-cas).
 */
const refused = (): Error =>
  Object.assign(new Error('connect ECONNREFUSED 127.0.0.1:6379'), {
    code: 'ECONNREFUSED',
  });

describe('OutageGuardedKeyValueStore', () => {
  const guarded = (inner: object, timeoutMs = 50) =>
    new OutageGuardedKeyValueStore<string>(inner as any, () => timeoutMs);

  it("answers the wrapped store's authAdmin, and null for a store without one", () => {
    const admin = {};
    expect(guarded({ authAdmin: () => admin }).authAdmin()).to.equal(admin);
    expect(guarded({}).authAdmin()).to.equal(null);
  });

  const calls: Array<
    [string, (s: OutageGuardedKeyValueStore<string>) => Promise<unknown>]
  > = [
    ['getKey', (s) => s.getKey('k')],
    ['createKey', (s) => s.createKey('k', 'v')],
    ['updateValue', (s) => s.updateValue('k', 'v')],
    ['deleteKey', (s) => s.deleteKey('k')],
    ['getAllKeys', (s) => s.getAllKeys()],
    ['listKeysInDirectory', (s) => s.listKeysInDirectory('/d')],
    ['compareAndSet', (s) => s.compareAndSet('k', null, 'v')],
    ['compareAndDelete', (s) => s.compareAndDelete('k', 'v')],
    ['setWithExpiry', (s) => s.setWithExpiry('k', 'v', 5)],
    ['publishCacheInvalidation', (s) => s.publishCacheInvalidation('k')],
  ];

  for (const [name, run] of calls) {
    it(`${name}: a refused connection is ConfigStoreUnavailable, not the client's error`, async () => {
      const inner = Object.fromEntries(
        calls.map(([n]) => [n, () => Promise.reject(refused())]),
      );
      const error: any = await run(guarded(inner)).catch((e: unknown) => e);
      expect(error).to.be.instanceOf(ConfigStoreUnavailable);
      expect(error.statusCode).to.equal(503);
      expect(error.code).to.equal(CONFIG_STORE_UNAVAILABLE);
      expect(error.cause.code).to.equal('ECONNREFUSED');
      expect(error.message).to.not.match(/127\.0\.0\.1|ECONNREFUSED/);
    });

    it(`${name}: a store that never answers is ConfigStoreUnavailable within the timeout`, async () => {
      const inner = Object.fromEntries(
        calls.map(([n]) => [n, () => new Promise(() => undefined)]),
      );
      const started = Date.now();
      const error: any = await run(guarded(inner)).catch((e: unknown) => e);
      expect(error).to.be.instanceOf(ConfigStoreUnavailable);
      expect(
        error.metadata?.reason ?? error.toJSON?.().metadata?.reason,
      ).to.equal('timeout');
      // wall-clock-ok: the unguarded call never settles, the deadline is milliseconds
      expect(Date.now() - started).to.be.lessThan(1000);
    });
  }

  it('gives a listing of the store a longer deadline than one key', async () => {
    const late = <R>(value: R) =>
      new Promise<R>((resolve) => setTimeout(() => resolve(value), 120));
    const store = guarded({
      getKey: () => late('v'),
      getAllKeys: () => late(['a']),
      listKeysInDirectory: () => late(['/d/a']),
    });
    expect(await store.getKey('k').catch((e) => e)).to.be.instanceOf(
      ConfigStoreUnavailable,
    );
    expect(await store.getAllKeys()).to.deep.equal(['a']);
    expect(await store.listKeysInDirectory('/d')).to.deep.equal(['/d/a']);
  });

  it('passes on what is not an outage: a taken key, a conflict, a plain answer', async () => {
    const taken = new KeyAlreadyExistsError('Key already exists.');
    const store = guarded({
      createKey: () => Promise.reject(taken),
      compareAndSet: () => Promise.reject(new ConfigConflict('k')),
      getKey: () => Promise.resolve('v'),
    });
    expect(await store.createKey('k', 'v').catch((e) => e)).to.equal(taken);
    expect(
      await store.compareAndSet('k', null, 'v').catch((e) => e),
    ).to.be.instanceOf(ConfigConflict);
    expect(await store.getKey('k')).to.equal('v');
  });

  it('does not time out watchKey or healthCheck', async () => {
    const watch = sinon.stub().resolves();
    const store = guarded({
      watchKey: watch,
      healthCheck: () => Promise.resolve(false),
    });
    await store.watchKey('k', () => undefined);
    expect(watch.calledOnce).to.equal(true);
    expect(await store.healthCheck()).to.equal(false);
  });

  it('tells an outage from the wording of each client', () => {
    for (const e of [
      Object.assign(new Error('x'), { code: 14 }),
      Object.assign(new Error('x'), { code: '57P01' }),
      Object.assign(new Error('x'), { code: '08006' }),
      Object.assign(new Error('x'), { code: '57014' }),
      new Error('LOADING Redis is loading the dataset in memory'),
      new Error('CLUSTERDOWN The cluster is down'),
      Object.assign(new Error('x'), { name: 'MaxRetriesPerRequestError' }),
      Object.assign(
        new Error('Execution prevented because the circuit breaker is open'),
        { isBrokenCircuitError: true },
      ),
      new Error('Connection is closed.'),
      new Error('Connection terminated unexpectedly'),
      new Error('14 UNAVAILABLE: No connection established'),
      Object.assign(new Error('AggregateError'), { errors: [refused()] }),
    ]) {
      expect(isStoreUnreachable(e), String(e)).to.equal(true);
    }
    for (const e of [
      new Error('WRONGTYPE Operation against a key'),
      new Error('invalid input syntax'),
      'x',
      null,
    ]) {
      expect(isStoreUnreachable(e), String(e)).to.equal(false);
    }
  });

  it('the service wraps its store, so every caller gets the 503 (set, get, delete, list)', async () => {
    const inner: any = {
      healthCheck: sinon.stub().resolves(true),
      getKey: sinon.stub().rejects(refused()),
      createKey: sinon.stub().rejects(refused()),
      deleteKey: sinon.stub().rejects(refused()),
      listKeysInDirectory: sinon.stub().rejects(refused()),
    };
    const factory = sinon
      .stub(KeyValueStoreFactory, 'createStore')
      .returns(inner);
    try {
      (KeyValueStoreService as any).instance = undefined;
      const service = KeyValueStoreService.getInstance({
        storeType: 'etcd3',
        storeConfig: {
          host: 'http://localhost',
          port: 2379,
          dialTimeout: 2000,
        },
        redisConfig: { host: 'localhost', port: 6379, db: 0, keyPrefix: 'p:' },
        secretKey: 'k',
        algorithm: 'aes-256-gcm',
      } as any);
      for (const run of [
        () => service.get('/services/x'),
        () => service.set('/services/platform/flags', 'v'),
        () => service.delete('/services/x'),
        () => service.listKeysInDirectory('/services'),
      ]) {
        expect(await run().catch((e) => e)).to.be.instanceOf(
          ConfigStoreUnavailable,
        );
      }
    } finally {
      factory.restore();
      (KeyValueStoreService as any).instance = undefined;
    }
  });

  it('keeps the in-memory store working unchanged', async () => {
    const store = guarded(new InMemoryKeyValueStore<string>());
    await store.createKey('k', 'v');
    expect(await store.getKey('k')).to.equal('v');
    expect(await store.compareAndSet('k', 'v', 'w')).to.equal(true);
  });

  it('is answered as 503 CONFIG_STORE_UNAVAILABLE by the error middleware, never as a 500', () => {
    const res: any = {
      status: sinon.stub(),
      json: sinon.stub(),
      setHeader: sinon.stub(),
      headersSent: false,
    };
    res.status.returns(res);
    res.json.returns(res);
    const logger = {
      error: sinon.stub(),
      warn: sinon.stub(),
      info: sinon.stub(),
      debug: sinon.stub(),
    };
    const original = (ErrorMiddleware as any).logger;
    (ErrorMiddleware as any).logger = logger;
    try {
      const req: any = {
        headers: {},
        body: {},
        params: {},
        query: {},
        path: '/x',
        method: 'GET',
        ip: '::1',
        get: sinon.stub(),
      };
      ErrorMiddleware.handleError()(
        new ConfigStoreUnavailable('k', { cause: refused() }),
        req,
        res,
        sinon.stub() as never,
      );
    } finally {
      (ErrorMiddleware as any).logger = original;
    }
    expect(res.status.firstCall.args[0]).to.equal(503);
    const body = res.json.firstCall.args[0];
    expect(body.error.code).to.equal(CONFIG_STORE_UNAVAILABLE);
    expect(JSON.stringify(body)).to.not.match(/ECONNREFUSED|127\.0\.0\.1/);
  });
});
