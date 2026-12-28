/// <reference types="mocha" />
import 'reflect-metadata';
import { expect } from 'chai';
import net from 'node:net';
import { randomBytes } from 'node:crypto';
import { Etcd3 } from 'etcd3';
import { RedisDistributedKeyValueStore } from '../../../src/libs/keyValueStore/providers/RedisDistributedKeyValueStore';
import { Etcd3DistributedKeyValueStore } from '../../../src/libs/keyValueStore/providers/Etcd3DistributedKeyValueStore';
import { PostgresDistributedKeyValueStore } from '../../../src/libs/keyValueStore/providers/PostgresDistributedKeyValueStore';
import {
  KV_LIST_TIMEOUT_FACTOR,
  OutageGuardedKeyValueStore,
} from '../../../src/libs/keyValueStore/outageGuard';
import { DistributedKeyValueStore } from '../../../src/libs/keyValueStore/keyValueStore';
import { ConfigStoreUnavailable } from '../../../src/libs/errors/encryption.errors';
import { ensurePgRuntime } from '../../../src/libs/db/runtime-boot';
import { configurePg } from '../../../src/libs/db';

/**
 * With the store stopped, and with it paused (it accepts and never answers), a read and a
 * write answer ConfigStoreUnavailable (503) within the bounded time. They never hang and never come back as the
 * client's own error (a 500). Also: an etcd watch outlives a compaction. Each backend sits behind a small TCP proxy that
 * can stop and pause it without the test needing the container runtime. Run with `npm run test:kv-cas`; a missing backend fails, never skips.
 *
 *   KV_IT_REDIS_HOST/PORT (127.0.0.1:6389), KV_IT_ETCD_HOST/PORT (127.0.0.1:2389), PG_RUNTIME_TEST_URL (a migrated
 *   database, node login). KV_IT_PROXY_PORT_BASE pins the proxies' ports (base, base+1, base+2); default: any free port.
 */
const need = (name: string, value: string | undefined): string => {
  if (!value)
    throw new Error(
      `${name} is required: an outage test that skips proves nothing`,
    );
  return value;
};
const ser = (v: string) => Buffer.from(v);
const de = (b: Buffer) => b.toString();
const id = () => randomBytes(6).toString('hex');

const TIMEOUT_MS = 1500;
/** The answer must come within the bound plus this much slack for the event loop and the client's own cleanup. */
const SLACK_MS = 2500;

class FlakyProxy {
  private server: net.Server | undefined;
  private sockets = new Set<net.Socket>();
  private stalled = false;
  port = 0;

  constructor(
    private readonly targetHost: string,
    private readonly targetPort: number,
    private readonly wantedPort: number,
  ) {}

  async start(): Promise<void> {
    this.stalled = false;
    this.server = net.createServer((client) => {
      const upstream = net.connect(this.targetPort, this.targetHost);
      this.sockets.add(client);
      this.sockets.add(upstream);
      client.on('data', (d) => {
        if (!this.stalled) upstream.write(d);
      });
      upstream.on('data', (d) => {
        if (!this.stalled) client.write(d);
      });
      const end = () => {
        client.destroy();
        upstream.destroy();
        this.sockets.delete(client);
        this.sockets.delete(upstream);
      };
      client.on('error', end).on('close', end);
      upstream.on('error', end).on('close', end);
    });
    await new Promise<void>((resolve, reject) => {
      this.server!.once('error', reject);
      this.server!.listen(this.port || this.wantedPort, '127.0.0.1', () =>
        resolve(),
      );
    });
    this.port = (this.server.address() as net.AddressInfo).port;
  }

  /** Accepts connections and answers nothing (what a paused container does). */
  pause(): void {
    this.stalled = true;
  }

  /** Refuses new connections and drops the open ones (a stopped container). */
  async stop(): Promise<void> {
    const server = this.server;
    this.server = undefined;
    this.sockets.forEach((s) => s.destroy());
    this.sockets.clear();
    if (server)
      await new Promise<void>((resolve) => server.close(() => resolve()));
  }

  /** Back to normal; connections made while paused lost requests, so clients reconnect. */
  async resume(): Promise<void> {
    this.stalled = false;
    this.sockets.forEach((s) => s.destroy());
    this.sockets.clear();
    if (!this.server) await this.start();
  }
}

interface Backend {
  name: string;
  target: () => { host: string; port: number };
  /** The store, reaching the backend through `proxyPort`. */
  make: (proxyPort: number) => DistributedKeyValueStore<string>;
  before?: () => void;
  after?: () => void;
}

const redisTarget = () => ({
  host: process.env.KV_IT_REDIS_HOST ?? '127.0.0.1',
  port: Number(process.env.KV_IT_REDIS_PORT ?? 6389),
});
const etcdTarget = () => ({
  host: process.env.KV_IT_ETCD_HOST ?? '127.0.0.1',
  port: Number(process.env.KV_IT_ETCD_PORT ?? 2389),
});

const backends: Backend[] = [
  {
    name: 'redis',
    target: redisTarget,
    make: (port) =>
      new RedisDistributedKeyValueStore<string>(
        { host: '127.0.0.1', port, keyPrefix: `outage-it:${id()}:` } as any,
        ser,
        de,
      ),
  },
  {
    name: 'etcd',
    target: etcdTarget,
    make: (port) =>
      new Etcd3DistributedKeyValueStore<string>(
        { host: '127.0.0.1', port, dialTimeout: 1000 },
        ser,
        de,
      ),
  },
  {
    name: 'postgres',
    target: () => {
      const url = new URL(
        need('PG_RUNTIME_TEST_URL', process.env.PG_RUNTIME_TEST_URL),
      );
      return { host: url.hostname, port: Number(url.port || 5432) };
    },
    make: () => new PostgresDistributedKeyValueStore<string>(ser, de),
    before: () => {
      process.env.PG_POOLER = 'none';
    },
    after: () => configurePg(undefined),
  },
];

const outcome = async (
  run: () => Promise<unknown>,
): Promise<{ error: unknown; ms: number }> => {
  const started = Date.now();
  try {
    await run();
    return { error: undefined, ms: Date.now() - started };
  } catch (error) {
    return { error, ms: Date.now() - started };
  }
};

backends.forEach((backend, index) => {
  describe(`a stopped or paused store on real ${backend.name}`, function () {
    this.timeout(120_000);
    let proxy: FlakyProxy;
    let store: DistributedKeyValueStore<string>;
    const key = () => `/it/outage/${id()}`;

    before(async () => {
      const target = backend.target();
      const base = Number(process.env.KV_IT_PROXY_PORT_BASE ?? 0);
      proxy = new FlakyProxy(target.host, target.port, base ? base + index : 0);
      await proxy.start();
      if (backend.name === 'postgres') {
        const url = new URL(
          need('PG_RUNTIME_TEST_URL', process.env.PG_RUNTIME_TEST_URL),
        );
        url.hostname = '127.0.0.1';
        url.port = String(proxy.port);
        process.env.PG_NODE_URL = url.toString();
        backend.before?.();
        ensurePgRuntime();
      }
      store = new OutageGuardedKeyValueStore(
        backend.make(proxy.port),
        () => TIMEOUT_MS,
      );
      const k = key();
      await store.createKey(k, 'warm'); // the store works through the proxy before anything is broken
      expect(await store.getKey(k)).to.equal('warm');
    });

    after(async () => {
      await proxy.stop();
      backend.after?.();
    });

    const expectUnavailable = async (
      what: string,
      run: () => Promise<unknown>,
      deadlineFactor = 1,
    ) => {
      const { error, ms } = await outcome(run);
      expect(
        error,
        `${backend.name} ${what}: expected ConfigStoreUnavailable, got ${String(error)}`,
      ).to.be.instanceOf(ConfigStoreUnavailable);
      expect((error as ConfigStoreUnavailable).statusCode).to.equal(503);
      expect(ms, `${backend.name} ${what} took ${ms} ms`).to.be.lessThan(
        TIMEOUT_MS * deadlineFactor + SLACK_MS,
      );
    };

    const works = async () => {
      const k = key();
      for (let attempt = 0; attempt < 40; attempt++) {
        try {
          await store.createKey(k, 'back');
          expect(await store.getKey(k)).to.equal('back');
          return;
        } catch {
          await new Promise((r) => setTimeout(r, 500));
        }
      }
      throw new Error(`${backend.name} did not recover`);
    };

    it('answers 503 within the bound when the store is paused (accepts, never answers)', async () => {
      proxy.pause();
      try {
        await expectUnavailable('read', () => store.getKey(key()));
        await expectUnavailable('write', () => store.createKey(key(), 'x'));
        await expectUnavailable('compareAndSet', () =>
          store.compareAndSet(key(), null, 'x'),
        );
        // A listing walks a directory: it gets the longer listing deadline.
        await expectUnavailable(
          'list',
          () => store.listKeysInDirectory('/it/outage'),
          KV_LIST_TIMEOUT_FACTOR,
        );
      } finally {
        await proxy.resume();
      }
      await works();
    });

    it('answers 503 within the bound when the store is stopped (refuses connections)', async () => {
      await proxy.stop();
      try {
        await expectUnavailable('read', () => store.getKey(key()));
        await expectUnavailable('write', () => store.createKey(key(), 'x'));
        await expectUnavailable('compareAndSet', () =>
          store.compareAndSet(key(), null, 'x'),
        );
        await expectUnavailable('delete', () => store.deleteKey(key()));
      } finally {
        await proxy.resume();
      }
      await works();
    });
  });
});

describe('a watch on real etcd that comes back after its history was compacted', function () {
  this.timeout(60_000);

  it('goes on, and passes on what changed while it was away', async () => {
    const { host, port } = etcdTarget();
    const proxy = new FlakyProxy(host, port, 0);
    await proxy.start();
    const store = new Etcd3DistributedKeyValueStore<string>(
      { host: '127.0.0.1', port: proxy.port, dialTimeout: 1000 },
      ser,
      de,
    );
    const other = new Etcd3({ hosts: `${host}:${port}` });
    const key = `/it/watch/${id()}`;
    const seen: Array<string | null> = [];
    const sees = async (value: string) => {
      for (let i = 0; i < 100 && !seen.includes(value); i++)
        await new Promise((r) => setTimeout(r, 200));
      expect(seen).to.include(value);
    };
    try {
      await store.createKey(key, 'before');
      await store.watchKey(key, (value) => seen.push(value));
      await proxy.stop();
      // Several changes behind: the revision the watch would go on from must be older than the compaction.
      for (const value of ['1', '2', '3']) await other.put(key).value(value);
      const { header } = await other.put(key).value('meanwhile');
      await (other as any).kv.compact({ revision: header.revision });
      await proxy.resume();

      await sees('meanwhile');
      await other.put(key).value('after');
      await sees('after');
    } finally {
      other.close();
      await proxy.stop();
    }
  });
});
