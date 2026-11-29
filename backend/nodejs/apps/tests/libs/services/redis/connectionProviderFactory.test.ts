import { expect } from 'chai';
import type { Redis } from 'ioredis';
import sinon from 'sinon';

import { createIoredisCapture } from '../../../helpers/mock-ioredis-capture';
import {
  RedisConnectionConfig,
  redisConnectionConfigFromEnv,
} from '../../../../src/libs/services/redis/connectionConfig';
import {
  IRedisConnectionProvider,
  RedisClient,
} from '../../../../src/libs/services/redis/connectionProvider.interface';
import {
  RedisConnectionProviderFactory,
  checkRedisEvictionPolicy,
  getRedisProvider,
  resetRedisProviderRegistry,
} from '../../../../src/libs/services/redis/connectionProviderFactory';
import { NoRedisProvider } from '../../../../src/libs/services/redis/noRedisProvider';
import { Logger } from '../../../../src/libs/services/logger.service';

// Intentionally not a static `import` of `fakeRedisProviderModule` -- this
// suite tests that `ensureProviderModuleLoaded()` itself is what triggers
// the module's registration side effect; statically importing it here would
// run that side effect at file-load time and make the test pass even if
// `ensureProviderModuleLoaded()` were a no-op. Must match `FIXTURE_MODE` in
// `tests/fixtures/fakeRedisProviderModule.ts`.
const FIXTURE_MODE = 'fake-fixture';

function config(
  overrides: Partial<RedisConnectionConfig> = {},
): RedisConnectionConfig {
  return { ...redisConnectionConfigFromEnv(), host: 'h', db: 0, ...overrides };
}

// This test only exercises factory registration/caching/dispatch, never a
// real client, so the stub client is an empty object cast to the interface's
// declared return types (not `any`) -- that keeps a future incompatible
// change to `IRedisConnectionProvider`'s signatures caught here too.
class FakeProvider implements IRedisConnectionProvider {
  readonly isCluster = false;
  readonly mode = 'fake';
  get keyNamespace(): string {
    return this.config.keyNamespace;
  }
  constructor(public readonly config: RedisConnectionConfig) {}
  getClient(): RedisClient {
    return {} as RedisClient;
  }
  createClient(): RedisClient {
    return {} as RedisClient;
  }
  createPubSubClient(): Redis {
    return {} as Redis;
  }
  async prepare(): Promise<void> {}
  release(): void {
    /* no-op */
  }
  async *scanKeys(): AsyncIterable<string> {
    /* empty */
  }
  async loadScript(): Promise<string> {
    return 'sha';
  }
  keySlot(): number {
    return 0;
  }
  connectionUrl(): string {
    return 'redis://fake';
  }
  async ping(): Promise<boolean> {
    return true;
  }
  async close(): Promise<void> {}
}

describe('RedisConnectionProviderFactory', () => {
  const capture = createIoredisCapture();
  let savedRedisMode: string | undefined;

  beforeEach(() => {
    capture.install();
    resetRedisProviderRegistry();
    // These assert the factory's own defaults, so they must not read the
    // ambient REDIS_MODE -- the cluster integration job runs the whole suite
    // with REDIS_MODE=cluster set.
    savedRedisMode = process.env.REDIS_MODE;
    delete process.env.REDIS_MODE;
  });

  afterEach(() => {
    capture.restore();
    resetRedisProviderRegistry();
    RedisConnectionProviderFactory.resetForTests(['fake']);
    if (savedRedisMode === undefined) {
      delete process.env.REDIS_MODE;
    } else {
      process.env.REDIS_MODE = savedRedisMode;
    }
  });

  describe('create', () => {
    it('defaults to standalone mode', () => {
      const provider = RedisConnectionProviderFactory.create(config());
      expect(provider.mode).to.equal('standalone');
    });

    it('throws for an unknown mode', () => {
      expect(() =>
        RedisConnectionProviderFactory.create(config(), 'no-such-mode'),
      ).to.throw(/Unknown REDIS_MODE/);
    });

    it('uses a registered mode', () => {
      RedisConnectionProviderFactory.register(
        'fake',
        (c) => new FakeProvider(c),
      );
      const provider = RedisConnectionProviderFactory.create(config(), 'fake');
      expect(provider).to.be.instanceOf(FakeProvider);
    });

    it('rejects a non-zero db outside standalone mode', () => {
      RedisConnectionProviderFactory.register(
        'fake',
        (c) => new FakeProvider(c),
      );
      expect(() =>
        RedisConnectionProviderFactory.create(config({ db: 1 }), 'fake'),
      ).to.throw(/REDIS_DB is not supported/);
    });

    it('allows a non-zero db in standalone mode', () => {
      const provider = RedisConnectionProviderFactory.create(
        config({ db: 1 }),
        'standalone',
      );
      expect(provider.mode).to.equal('standalone');
    });

    it('registers both OSS defaults', () => {
      const modes = RedisConnectionProviderFactory.registeredModes();
      expect(modes).to.include('standalone');
      expect(modes).to.include('cluster');
    });
  });

  describe('getRedisProvider singleton', () => {
    it('returns the same instance for the same config and mode', () => {
      const cfg = config({ host: 'h', port: 1 });
      const p1 = getRedisProvider(cfg, 'standalone');
      const p2 = getRedisProvider(cfg, 'standalone');
      expect(p1).to.equal(p2);
    });

    it('returns a different instance for a different host', () => {
      const p1 = getRedisProvider(config({ host: 'h1' }), 'standalone');
      const p2 = getRedisProvider(config({ host: 'h2' }), 'standalone');
      expect(p1).to.not.equal(p2);
    });

    it('returns a different instance for a different mode', () => {
      RedisConnectionProviderFactory.register(
        'fake',
        (c) => new FakeProvider(c),
      );
      const cfg = config({ host: 'h' });
      const p1 = getRedisProvider(cfg, 'standalone');
      const p2 = getRedisProvider(cfg, 'fake');
      expect(p1).to.not.equal(p2);
    });

    it('forces a new instance after resetRedisProviderRegistry', () => {
      const cfg = config({ host: 'h' });
      const p1 = getRedisProvider(cfg, 'standalone');
      resetRedisProviderRegistry();
      const p2 = getRedisProvider(cfg, 'standalone');
      expect(p1).to.not.equal(p2);
    });
  });

  describe('ensureProviderModuleLoaded (R10)', () => {
    const originalEnv = process.env.REDIS_PROVIDER_MODULE;

    afterEach(() => {
      if (originalEnv === undefined) {
        delete process.env.REDIS_PROVIDER_MODULE;
      } else {
        process.env.REDIS_PROVIDER_MODULE = originalEnv;
      }
      RedisConnectionProviderFactory.resetForTests(['fake', FIXTURE_MODE]);
    });

    it('is a no-op when REDIS_PROVIDER_MODULE is unset', async () => {
      delete process.env.REDIS_PROVIDER_MODULE;
      await RedisConnectionProviderFactory.ensureProviderModuleLoaded();
      // No throw is the assertion; nothing to import, nothing to register.
    });

    it('does not throw when the configured module cannot be imported', async () => {
      process.env.REDIS_PROVIDER_MODULE = '@pipeshub-ee/does-not-exist';
      await RedisConnectionProviderFactory.ensureProviderModuleLoaded();
      // Logged, not thrown -- a missing/misconfigured extension module must not
      // crash OSS startup.
    });

    it('only attempts to import a given module once per process', async () => {
      process.env.REDIS_PROVIDER_MODULE = '@pipeshub-ee/does-not-exist-2';
      await RedisConnectionProviderFactory.ensureProviderModuleLoaded();
      await RedisConnectionProviderFactory.ensureProviderModuleLoaded();
      // Second call returns immediately via the discovered-modules guard;
      // no separate assertion point since both calls resolve without throwing.
    });

    it('makes a mode registered by the imported module resolvable via REDIS_MODE (T1)', async () => {
      // Node's counterpart to Python's
      // `test_module_registering_a_mode_makes_it_available`: importing a
      // real module (not a mock) must be enough for its `register()` side
      // effect to land in the shared registry, exactly as an extension
      // `REDIS_PROVIDER_MODULE=@pipeshub-ee/redis-memorydb-provider` would.
      process.env.REDIS_MODE = FIXTURE_MODE;
      process.env.REDIS_PROVIDER_MODULE =
        require.resolve('../../../fixtures/fakeRedisProviderModule');

      await RedisConnectionProviderFactory.ensureProviderModuleLoaded();

      const provider = RedisConnectionProviderFactory.create(
        config(),
        FIXTURE_MODE,
      );
      expect(provider.mode).to.equal(FIXTURE_MODE);
    });

    it('skips the import when REDIS_MODE is already registered', async () => {
      // The Docker image runs Node and Python from one .env, so this is
      // routinely a Python dotted path Node cannot resolve. An extension edition
      // switch has already registered the mode by the time preInit runs.
      RedisConnectionProviderFactory.register(
        'fake',
        (c) => new FakeProvider(c),
      );
      process.env.REDIS_MODE = 'fake';
      process.env.REDIS_PROVIDER_MODULE =
        require.resolve('../../../fixtures/fakeRedisProviderModule');

      await RedisConnectionProviderFactory.ensureProviderModuleLoaded();

      expect(RedisConnectionProviderFactory.registeredModes()).to.not.include(
        FIXTURE_MODE,
      );
    });
  });
});

describe('credentials over unverified TLS', () => {
  // TLS with verification off is encrypted but *unauthenticated*: a MITM can
  // present any cert, terminate the session, and harvest the password. The
  // guard lives in the factory so an extension-registered provider is covered too.
  const withTls = (
    over: Partial<RedisConnectionConfig>,
  ): RedisConnectionConfig => ({
    host: 'localhost',
    port: 6379,
    tls: true,
    tlsRejectUnauthorized: true,
    db: 0,
    keyNamespace: '',
    connectTimeoutMs: 10000,
    clusterEndpoints: [],
    scaleReads: 'master',
    ...over,
  });

  it('refuses a password when verification is disabled', () => {
    expect(() =>
      RedisConnectionProviderFactory.create(
        withTls({ tlsRejectUnauthorized: false, password: 'secret' }),
        'standalone',
      ),
    ).to.throw(/REDIS_TLS_REJECT_UNAUTHORIZED=false with Redis credentials/);
  });

  it('refuses a username when verification is disabled', () => {
    expect(() =>
      RedisConnectionProviderFactory.create(
        withTls({ tlsRejectUnauthorized: false, username: 'acl-user' }),
        'standalone',
      ),
    ).to.throw(/REDIS_TLS_REJECT_UNAUTHORIZED=false with Redis credentials/);
  });

  it('allows credentials when verification is on', () => {
    expect(() =>
      RedisConnectionProviderFactory.create(
        withTls({ password: 'secret' }),
        'standalone',
      ),
    ).to.not.throw();
  });

  it('allows unverified TLS when there are no credentials to leak', () => {
    expect(() =>
      RedisConnectionProviderFactory.create(
        withTls({ tlsRejectUnauthorized: false }),
        'standalone',
      ),
    ).to.not.throw();
  });

  // Deliberate, and repeatedly re-raised in review -- so the reasoning lives
  // here rather than in a PR thread.
  //
  // Requiring TLS whenever a password is set would break every default
  // install: Compose and Helm both ship `REDIS_PASSWORD` with TLS off. That
  // posture is not Redis-specific -- in the same compose file MongoDB
  // (`mongodb://user:pass@mongodb:27017`), Neo4j (`bolt://`, not `bolt+s://`)
  // and Qdrant (plain gRPC + API key) all send credentials the same way, and
  // none of the four publishes a port to the host: they are reachable only on
  // the Docker bridge / cluster network. Singling Redis out would be
  // inconsistent without improving anything (an attacker who can read that
  // network reads the Mongo and Neo4j passwords too), and applying it to all
  // four would require every user to provision a PKI before `docker compose
  // up`. That is a product decision, not a review fix.
  //
  // What IS enforced, because it has no legitimate reading:
  // TLS on + verification off + credentials -> rejected (see above).
  it('leaves the default install (no TLS, password set) alone', () => {
    expect(() =>
      RedisConnectionProviderFactory.create(
        withTls({ tls: false, password: 'secret' }),
        'standalone',
      ),
    ).to.not.throw();
  });
});

describe('checkRedisEvictionPolicy', () => {
  function providerWithInfo(
    info: () => Promise<string>,
  ): IRedisConnectionProvider {
    const provider = new FakeProvider(config());
    provider.getClient = () => ({ info }) as unknown as RedisClient;
    return provider;
  }
  const memory = (policy: string) => async () =>
    `# Memory\r\nused_memory:1\r\nmaxmemory_policy:${policy}\r\n`;

  for (const policy of [
    'allkeys-lru',
    'allkeys-lfu',
    'allkeys-random',
    'ALLKEYS-LRU',
  ]) {
    it(`refuses ${policy}: the key-value store and streams have no TTL`, async () => {
      let thrown: Error | undefined;
      try {
        await checkRedisEvictionPolicy(providerWithInfo(memory(policy)));
      } catch (error) {
        thrown = error as Error;
      }
      expect(thrown?.message).to.match(/REDIS_CACHE_URL/);
    });
  }

  for (const policy of ['noeviction', 'volatile-lru', 'volatile-ttl']) {
    it(`starts with ${policy}`, async () => {
      await checkRedisEvictionPolicy(providerWithInfo(memory(policy)));
    });
  }

  it('starts when INFO cannot be read (managed Redis, Redis down)', async () => {
    await checkRedisEvictionPolicy(
      providerWithInfo(async () => {
        throw new Error('NOPERM');
      }),
    );
  });

  for (const [policies, refused] of [
    [['noeviction', 'allkeys-lru'], true],
    [['allkeys-lru', 'noeviction'], true],
    [['noeviction', 'volatile-lru'], false],
  ] as const) {
    it(`checks every cluster primary: ${policies.join(' + ')}`, async () => {
      // An untargeted INFO on a cluster client reads one node; a primary with allkeys-* elsewhere would pass.
      const asked: string[] = [];
      const provider = new FakeProvider(config());
      (provider as { isCluster: boolean }).isCluster = true;
      // Like ioredis' Cluster: `nodes()` is the cached topology, empty until the cluster has connected.
      const cluster = {
        status: 'wait',
        ping: async () => {
          cluster.status = 'ready';
          return 'PONG';
        },
        info: async () => {
          throw new Error('untargeted INFO');
        },
        nodes: () =>
          cluster.status !== 'ready'
            ? []
            : policies.map((policy) => ({
                info: async () => {
                  asked.push(policy);
                  return `maxmemory_policy:${policy}\r\n`;
                },
              })),
      };
      provider.getClient = () => cluster as unknown as RedisClient;
      let thrown: Error | undefined;
      try {
        await checkRedisEvictionPolicy(provider);
      } catch (error) {
        thrown = error as Error;
      }
      expect(Boolean(thrown)).to.equal(refused);
      expect(asked).to.have.length(policies.length);
    });
  }

  for (const [answers, refused] of [
    [['allkeys-lru', null], true],
    [[null, 'allkeys-lru'], true],
    [['noeviction', null], false],
  ] as const) {
    it(`one unreadable primary does not hide another: ${answers.map((a) => a ?? 'error').join(' + ')}`, async () => {
      // null: this primary fails INFO.
      const provider = new FakeProvider(config());
      (provider as { isCluster: boolean }).isCluster = true;
      provider.getClient = () =>
        ({
          status: 'ready',
          ping: async () => 'PONG',
          nodes: () =>
            answers.map((answer) => ({
              info: async () => {
                if (answer === null) throw new Error('primary down');
                return `maxmemory_policy:${answer}\r\n`;
              },
            })),
        }) as unknown as RedisClient;
      const warn = sinon.spy(Logger.prototype, 'warn');
      let thrown: Error | undefined;
      try {
        await checkRedisEvictionPolicy(provider);
      } catch (error) {
        thrown = error as Error;
      } finally {
        warn.restore();
      }
      expect(Boolean(thrown)).to.equal(refused);
      expect(warn.calledWith('Redis eviction policy not read')).to.equal(true);
    });
  }

  it('a primary that never answers does not discard an allkeys answer', async () => {
    const provider = new FakeProvider(config());
    (provider as { isCluster: boolean }).isCluster = true;
    provider.getClient = () =>
      ({
        status: 'ready',
        ping: async () => 'PONG',
        nodes: () => [
          { info: async () => 'maxmemory_policy:allkeys-lru\r\n' },
          { info: () => new Promise(() => {}) }, // never answers
        ],
      }) as unknown as RedisClient;
    let thrown: Error | undefined;
    try {
      await checkRedisEvictionPolicy(provider, 20);
    } catch (error) {
      thrown = error as Error;
    }
    expect(thrown?.message).to.match(/allkeys-lru/);
  });

  it('does not wait out a cluster that never becomes ready', async () => {
    const provider = new FakeProvider(config());
    (provider as { isCluster: boolean }).isCluster = true;
    provider.getClient = () =>
      ({
        status: 'connecting',
        ping: () => new Promise(() => {}), // every endpoint down
        nodes: () => [],
      }) as unknown as RedisClient;
    const warn = sinon.spy(Logger.prototype, 'warn');
    try {
      await checkRedisEvictionPolicy(provider, 20);
      expect(warn.calledWith('Redis eviction policy not read')).to.equal(true);
    } finally {
      warn.restore();
    }
  });

  it('treats a cluster that reports no primaries as unreadable, not safe', async () => {
    const provider = new FakeProvider(config());
    (provider as { isCluster: boolean }).isCluster = true;
    provider.getClient = () =>
      ({
        status: 'ready',
        ping: async () => 'PONG',
        nodes: () => [],
      }) as unknown as RedisClient;
    const warn = sinon.spy(Logger.prototype, 'warn');
    try {
      await checkRedisEvictionPolicy(provider);
      expect(warn.calledWith('Redis eviction policy not read')).to.equal(true);
    } finally {
      warn.restore();
    }
  });

  it('skips a deployment with no Redis server', async () => {
    await checkRedisEvictionPolicy(new NoRedisProvider(config(), 'postgres'));
  });
});
