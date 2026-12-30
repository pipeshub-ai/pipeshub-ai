import { expect } from 'chai';
import crypto from 'node:crypto';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
import { platformCipherKey, secretKeyRing } from '../../../src/libs/encryptor/secret-key-ring';
import {
  componentDocumentSchema,
  createComponentDocumentStores,
  EncryptedConfigDocumentStore,
} from '../../../src/modules/agent-harness/adapters/configuration/encrypted-config-document-store';
import { InMemoryConfigDocumentStore as ConfigDocs } from '../../../src/modules/agent-harness/adapters/in-memory-config-document-store';
import {
  componentAclRules,
  ComponentLoginMissing,
  componentLoginRecordKey,
  RedisComponentLogins,
} from '../../../src/modules/agent-harness/adapters/redis/redis-component-logins';
import { componentAclLines } from '../../../src/scripts/component-acl';
import { sandboxPlaneEndpoints } from '../../../src/modules/agent-harness/adapters/configuration/sandbox-plane-endpoints';
import { ComponentCredentialPublisher } from '../../../src/modules/agent-harness/application/component-credential-publisher';
import { HarnessAuthority } from '../../../src/modules/agent-harness/application/harness-authority';
import { createHarnessAuthority } from '../../../src/modules/agent-harness/binders/authority';
import {
  AttemptKeyring,
  PREVIOUS_WORKER_CREDENTIAL_GRACE_MS,
  PublishedAttemptKeys,
  WorkerCredentialSet,
} from '../../../src/modules/agent-harness/domain/authority';
import {
  ComponentDocument,
  ComponentDocumentForeignKey,
  componentCipherKey,
  ComponentKeyError,
  componentKey,
  componentPreviousKey,
  componentRedisLogin,
  componentSubkey,
  credentialDigest,
  EGRESS_CREDENTIAL_LABEL,
  EGRESS_STATE_LABEL,
} from '../../../src/modules/agent-harness/domain/component-keys';
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths';
import { MemoryKv } from './support/model-accounts';

/**
 * ADR-KEY-02 (SEC-D-03) and ADR-CRED-01 (SEC-C-10): what Node seals for the egress proxy and the sandbox broker.
 * Each gets its own role credential and digests of the credentials it admits, never another role's credential and
 * never SECRET_KEY; the vectors are shared with Python (`contracts/secret-key/component-acl.json`).
 */
const CONTRACT = JSON.parse(
  readFileSync(path.resolve(__dirname, '../../../../../../contracts/secret-key/component-acl.json'), 'utf8'),
) as {
  subkeys: { key: string } & Record<'egress-proxy' | 'sandbox-broker', { config: string; redis: string }>;
  acl: Array<{ component: 'egress-proxy' | 'sandbox-broker'; namespace: string; kvPrefix: string; rules: string[] }>;
};
const CAMEL = { 'egress-proxy': 'egressProxy', 'sandbox-broker': 'sandboxBroker' } as const;
const SECRET = crypto.createHash('sha256').update('component test secret').digest('hex');
const PROXY_KEY = crypto.createHash('sha256').update('proxy key').digest('base64');
const BROKER_KEY = crypto.createHash('sha256').update('broker key').digest('base64');

function world(now = { t: Date.UTC(2026, 10, 13) }) {
  const clock = { now: () => now.t, set: (t: number) => { now.t = t; } };
  const stores = {
    workerCredential: new ConfigDocs<WorkerCredentialSet>(),
    attemptSigningKeys: new ConfigDocs<AttemptKeyring>(),
    attemptPublicKeys: new ConfigDocs<PublishedAttemptKeys>(),
    roleCredentials: {
      scrape: new ConfigDocs<WorkerCredentialSet>(),
      'egress-proxy': new ConfigDocs<WorkerCredentialSet>(),
      'sandbox-broker': new ConfigDocs<WorkerCredentialSet>(),
    },
  };
  const authority: HarnessAuthority = createHarnessAuthority(stores, { get: async () => null }, clock);
  const documents = {
    egressProxy: new ConfigDocs<ComponentDocument>(),
    sandboxBroker: new ConfigDocs<ComponentDocument>(),
  };
  const applied: string[] = [];
  const publisher = new ComponentCredentialPublisher({
    authority,
    documents,
    ring: () => secretKeyRing({ PIPESHUB_HARDENED: 'true', SECRET_KEY: SECRET }),
    logins: { apply: async (component) => { applied.push(component); } },
  });
  return { clock, authority, documents, publisher, applied };
}

describe('ADR-KEY-02: component keys derive alike in both languages', () => {
  for (const component of ['egress-proxy', 'sandbox-broker'] as const) {
    it(`${component}: the document key and the Redis password match the Python vectors`, () => {
      const key = CONTRACT.subkeys.key;
      expect(componentCipherKey(CAMEL[component], key)).to.equal(CONTRACT.subkeys[component].config);
      expect(componentSubkey(CAMEL[component], key, 'redis').toString('hex')).to.equal(CONTRACT.subkeys[component].redis);
    });
  }

  for (const c of CONTRACT.acl) {
    it(`${c.component} ACL rules (namespace '${c.namespace}', prefix ${c.kvPrefix}) match Python's`, () => {
      expect(componentAclRules(CAMEL[c.component], c.namespace, c.kvPrefix)).to.deep.equal(c.rules);
    });
  }

  it("a component's ACL user names a fingerprint, so two installs on one Redis never share a user", () => {
    const a = componentRedisLogin('egressProxy', PROXY_KEY);
    const b = componentRedisLogin('egressProxy', BROKER_KEY);
    expect(a.username).to.match(/^pipeshub-egress-proxy-[0-9a-f]{12}$/);
    expect(a.username).to.not.equal(b.username);
  });

  it('the proxy cannot read configuration secrets, nor the plain endpoints (R38IDENT-FU-10): no ACL rule names the KV store but its own document and state', () => {
    const rules = componentAclRules('egressProxy', '', 'pipeshub:kv:');
    const keyRules = rules.filter((rule) => rule.startsWith('~'));
    expect(keyRules).to.deep.equal([
      '~pipeshub:kv:/services/agentHarness/components/egressProxy',
      '~harness:egress:*',
    ]);
    expect(rules).to.include('-@all');
    for (const dangerous of ['+@all', '+keys', '+config', '+acl', '+flushall', '+@admin', '+client|kill', '+debug']) {
      expect(rules).to.not.include(dangerous);
    }
  });

  it('only the proxy, which lists its own state, may SCAN: it shows the key names of the whole database', () => {
    expect(componentAclRules('sandboxBroker', '', 'pipeshub:kv:')).to.not.include('+scan');
    expect(componentAclRules('egressProxy', '', 'pipeshub:kv:')).to.include('+scan');
  });

  it('a component key must be random; the message says what to do and never the value', () => {
    expect(componentKey('egressProxy', {})).to.equal(null);
    expect(componentKey('egressProxy', { EGRESS_PROXY_COMPONENT_KEY: PROXY_KEY })).to.equal(PROXY_KEY);
    for (const weak of ['changeme', 'a'.repeat(64), ` ${PROXY_KEY}`]) {
      let message = '';
      try {
        componentKey('egressProxy', { EGRESS_PROXY_COMPONENT_KEY: weak });
      } catch (error) {
        expect(error).to.be.instanceOf(ComponentKeyError);
        message = (error as Error).message;
      }
      expect(message).to.include('openssl rand -base64 32');
      expect(message).to.not.include(weak.trim());
    }
  });
});

describe('ADR-KEY-02 / SEC-C-10: the document Node seals for each component', () => {
  it('the proxy gets its own credential, digests of who it admits, and the egress keys; never another credential', async () => {
    const w = world();
    await w.authority.provisionWorkerCredential(null);
    expect(await w.publisher.publish()).to.deep.equal(['egressProxy', 'sandboxBroker']);
    const doc = (await w.documents.egressProxy.read()).value!;
    expect(doc.role).to.equal('egress-proxy');
    expect(doc.credential.current).to.equal(await w.authority.credentialFor('egress-proxy'));
    expect(Object.keys(doc.accepts).sort()).to.deep.equal(['sandbox-broker', 'scrape', 'worker']);
    expect(doc.accepts.worker![0]!.digest).to.equal(credentialDigest((await w.authority.workerCredential())!));
    const serialized = JSON.stringify(doc);
    for (const role of ['worker', 'scrape', 'sandbox-broker'] as const) {
      expect(serialized, role).to.not.include((await w.authority.credentialFor(role))!);
    }
    expect(serialized).to.not.include(SECRET);
    const hmac = (label: string) => crypto.createHmac('sha256', Buffer.from(SECRET, 'utf8')).update(label).digest('hex');
    expect(doc.egressSealing).to.deep.equal({ state: [hmac(EGRESS_STATE_LABEL)], credentials: [hmac(EGRESS_CREDENTIAL_LABEL)] });
    expect(w.applied).to.deep.equal(['egressProxy', 'sandboxBroker']);
  });

  it('the broker admits only the worker on its routes and the scraper on /metrics, and gets no egress key', async () => {
    const w = world();
    await w.authority.provisionWorkerCredential(null);
    await w.publisher.publish();
    const doc = (await w.documents.sandboxBroker.read()).value!;
    expect(doc.role).to.equal('sandbox-broker');
    expect(Object.keys(doc.accepts).sort()).to.deep.equal(['scrape', 'worker']);
    expect(doc.egressSealing).to.equal(undefined);
  });

  it('nothing is published before the credentials are provisioned, and a republish of the same state writes nothing', async () => {
    const w = world();
    expect(await w.publisher.publish()).to.deep.equal([]);
    await w.authority.provisionWorkerCredential(null);
    await w.publisher.publish();
    const first = (await w.documents.egressProxy.read()).revision;
    await w.publisher.publish();
    expect((await w.documents.egressProxy.read()).revision).to.equal(first);
  });

  it('a rotation republishes: the previous digest carries its grace, so the component refuses it after', async () => {
    const w = world();
    await w.authority.provisionWorkerCredential(null);
    await w.publisher.publish();
    const before = (await w.authority.workerCredential())!;
    await w.authority.rotateWorkerCredential();
    await w.publisher.publish();
    const doc = (await w.documents.egressProxy.read()).value!;
    expect(doc.accepts.worker).to.have.length(2);
    expect(doc.accepts.worker![1]).to.deep.equal({
      digest: credentialDigest(before),
      validUntil: w.clock.now() + PREVIOUS_WORKER_CREDENTIAL_GRACE_MS,
    });
    expect(doc.credential.previous).to.not.equal(null);
  });

  it('the document is sealed under the component key: the platform cipher cannot open it, nor the other component', async () => {
    const kv = new MemoryKv();
    const env = { EGRESS_PROXY_COMPONENT_KEY: PROXY_KEY, SANDBOX_BROKER_COMPONENT_KEY: BROKER_KEY };
    const stores = createComponentDocumentStores(kv, env);
    const doc: ComponentDocument = {
      role: 'egress-proxy',
      credential: { current: 'phw_x', previous: null, previousValidUntil: null, rotateId: null },
      accepts: {},
    };
    expect(await stores.egressProxy!.replace(null, doc)).to.equal(true);
    const stored = await kv.get<string>(configPaths.agentHarness.componentEgressProxy);
    const opener = (key: string) =>
      new EncryptedConfigDocumentStore(
        { get: async <T>() => stored as T | null, compareAndSet: async () => false },
        EncryptionService.withKey('aes-256-gcm', key),
        configPaths.agentHarness.componentEgressProxy,
        componentDocumentSchema,
      );
    expect((await opener(componentCipherKey('egressProxy', PROXY_KEY)).read()).value).to.deep.equal(doc);
    let opened = 0;
    for (const wrong of [platformCipherKey(SECRET), componentCipherKey('sandboxBroker', BROKER_KEY), componentCipherKey('sandboxBroker', PROXY_KEY)]) {
      try {
        await opener(wrong).read();
        opened += 1;
      } catch {
        // AES-GCM refuses a key that did not seal it.
      }
    }
    expect(opened).to.equal(0);
  });

  it('no component key held: no document store, so nothing is sealed for a component this install does not run', () => {
    expect(createComponentDocumentStores(new MemoryKv(), {})).to.deep.equal({});
  });
});

describe('ADR-KEY-02 D3: the Redis login Node gives each component', () => {
  it('sets the user with a password hash only, scoped by the rules', async () => {
    const redis = aclRedis();
    const { calls, provider } = redis;
    const logins = new RedisComponentLogins(provider as never, (component) => (component === 'egressProxy' ? PROXY_KEY : null), 'pipeshub:kv:');
    await logins.apply('egressProxy');
    await logins.apply('sandboxBroker');
    const acl = calls.filter((call) => call[0] === 'ACL');
    expect(acl).to.have.length(1);
    const { username, password } = componentRedisLogin('egressProxy', PROXY_KEY);
    expect(acl[0]!.slice(0, 5)).to.deep.equal(['ACL', 'SETUSER', username, 'reset', 'on']);
    expect(acl[0]![5]).to.equal(`#${crypto.createHash('sha256').update(password).digest('hex')}`);
    expect(JSON.stringify(calls)).to.not.include(password);
  });
});

const ROTATED_BROKER_KEY = crypto.createHash('sha256').update('broker key, rotated').digest('base64');

/**
 * A Redis that keeps ACL users and sets, as far as the component logins use it. With more than one master it is a
 * cluster: each master keeps its own ACL users, as Redis Cluster does, and a keyless command sent through the cluster
 * client reaches one node (the first here), while `nodes('master')` reaches each. MULTI/EXEC applies its commands
 * with nothing in between. `afterDelete` runs once a user is deleted (or its delete refused), before the caller's next
 * command; each `after` entry runs once, after the first command it matches. `down` fails every command, as a process
 * that stopped would send none.
 */
function aclRedis(namespace = '', masterCount = 1) {
  const masters = Array.from({ length: masterCount }, () => new Set<string>());
  const users = masters[0]!;
  const sets = new Map<string, Set<string>>();
  const calls: string[][] = [];
  const hooks: {
    afterDelete: (() => Promise<void>) | null;
    after: Array<{ when: (args: string[]) => boolean; run: () => Promise<void> | void }>;
    refuseDelete: boolean;
    refuseSetUserOn: Set<number>;
    recordWrongType: boolean;
    saddFailsInTransaction: boolean;
    down: boolean;
  } = {
    afterDelete: null,
    after: [],
    refuseDelete: false,
    refuseSetUserOn: new Set(),
    recordWrongType: false,
    saddFailsInTransaction: false,
    down: false,
  };
  const wrongType = () => new Error('WRONGTYPE Operation against a key holding the wrong kind of value');
  const set = (key: string) => {
    if (!sets.has(key)) sets.set(key, new Set());
    return sets.get(key)!;
  };
  const run = (args: string[], node: number, inTransaction = false): unknown => {
    if (hooks.down) throw new Error('Connection is closed.');
    calls.push(args);
    const [command, ...rest] = args;
    const acl = masters[node]!;
    if (command === 'SADD' && (hooks.recordWrongType || (inTransaction && hooks.saddFailsInTransaction))) throw wrongType();
    if (command === 'ACL' && rest[0] === 'SETUSER') {
      if (hooks.refuseSetUserOn.has(node)) throw new Error("ERR unknown command 'ACL'");
      acl.add(rest[1]!);
      return 'OK';
    }
    if (command === 'ACL' && rest[0] === 'GETUSER') return acl.has(rest[1]!) ? ['flags', ['on']] : null;
    if (command === 'ACL' && rest[0] === 'DELUSER') {
      if (hooks.refuseDelete) throw new Error('NOPERM');
      return acl.delete(rest[1]!) ? 1 : 0;
    }
    if (command === 'SADD') {
      let added = 0;
      for (const member of rest.slice(1)) if (!set(rest[0]!).has(member)) { set(rest[0]!).add(member); added += 1; }
      return added;
    }
    if (command === 'SMEMBERS') return [...set(rest[0]!)];
    if (command === 'SREM') return set(rest[0]!).delete(rest[1]!) ? 1 : 0;
    // The code before the grow-only record watched it; WATCH state is not kept: these tests never race an EXEC.
    if (command === 'WATCH' || command === 'UNWATCH') return 'OK';
    throw new Error(`unexpected ${command}`);
  };
  const afterEach = async (args: string[][]) => {
    const hook = hooks.afterDelete;
    if (hook !== null && args.some((a) => a[0] === 'ACL' && a[1] === 'DELUSER')) {
      hooks.afterDelete = null;
      await hook();
    }
    for (const entry of [...hooks.after]) {
      if (!args.some(entry.when)) continue;
      hooks.after.splice(hooks.after.indexOf(entry), 1);
      await entry.run();
    }
  };
  const connection = (node: number) => {
    const call = async (...args: string[]): Promise<unknown> => {
      try {
        return run(args, node);
      } finally {
        await afterEach([args]);
      }
    };
    const multi = () => {
      const queued: string[][] = [];
      const chain = {
        call: (...args: string[]) => { queued.push(args); return chain; },
        exec: async () => {
          if (hooks.down) throw new Error('Connection is closed.');
          const results = queued.map((args): [Error | null, unknown] => {
            try {
              return [null, run(args, node, true)];
            } catch (error) {
              return [error as Error, null];
            }
          });
          await afterEach(queued);
          return results;
        },
      };
      return chain;
    };
    return { call, multi };
  };
  const nodes = masters.map((_, node) => connection(node));
  const shared = { ...connection(0), status: 'ready', ping: async () => 'PONG', nodes: () => nodes };
  const opened: Array<{ disconnected: boolean }> = [];
  const createClient = () => {
    const state = { disconnected: false };
    opened.push(state);
    return { ...connection(0), status: 'ready', on: () => undefined, disconnect: () => { state.disconnected = true; } };
  };
  return {
    provider: { keyNamespace: namespace, isCluster: masterCount > 1, getClient: () => shared, createClient },
    users,
    masters,
    sets,
    calls,
    hooks,
    opened,
  };
}

describe('Key rotation: a component key moves through a ring, as SECRET_KEY does', () => {
  const recordingLogger = () => {
    const lines: Array<{ level: string; message: string; meta: Record<string, unknown> }> = [];
    const at = (level: string) => (message: string, meta?: Record<string, unknown>) => {
      lines.push({ level, message, meta: meta ?? {} });
    };
    return { lines, logger: { debug: at('debug'), info: at('info'), warn: at('warn'), error: at('error') } };
  };
  // A: the broker's old key. B: its new key, with A as the previous key while the deployment moves, then alone.
  const envA = { EGRESS_PROXY_COMPONENT_KEY: PROXY_KEY, SANDBOX_BROKER_COMPONENT_KEY: BROKER_KEY };
  const envB = { ...envA, SANDBOX_BROKER_COMPONENT_KEY: ROTATED_BROKER_KEY, SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS: BROKER_KEY };
  const envBOnly = { ...envA, SANDBOX_BROKER_COMPONENT_KEY: ROTATED_BROKER_KEY };
  const userA = componentRedisLogin('sandboxBroker', BROKER_KEY).username;
  const userB = componentRedisLogin('sandboxBroker', ROTATED_BROKER_KEY).username;
  const brokerPath = configPaths.agentHarness.componentSandboxBroker;

  /** One Node replica, with the env it was started with, over the shared configuration store and Redis. */
  async function replica(kv: MemoryKv, redis: ReturnType<typeof aclRedis>, authority: HarnessAuthority, env: Record<string, string>) {
    const log = recordingLogger();
    const publisher = new ComponentCredentialPublisher({
      authority,
      documents: createComponentDocumentStores(kv, env),
      ring: () => secretKeyRing({ PIPESHUB_HARDENED: 'true', SECRET_KEY: SECRET }),
      logins: new RedisComponentLogins(
        redis.provider as never,
        (component) => componentKey(component, env),
        'pipeshub:kv:',
        log.logger,
        (component) => componentPreviousKey(component, env),
      ),
      logger: log.logger,
    });
    return { published: await publisher.publish(), lines: log.lines };
  }
  const brokerUsers = (redis: ReturnType<typeof aclRedis>) =>
    [...redis.users].filter((user) => user.startsWith('pipeshub-sandbox-broker-')).sort();
  const opensUnder = async (kv: MemoryKv, env: Record<string, string>) =>
    (await createComponentDocumentStores(kv, env).sandboxBroker!.read()).value;

  async function provisioned() {
    const w = world();
    await w.authority.provisionWorkerCredential(null);
    return { authority: w.authority, kv: new MemoryKv(), redis: aclRedis() };
  }

  it('a replica on the new key, with the old one as previous, re-seals the old document and keeps both users', async () => {
    const { authority, kv, redis } = await provisioned();
    await replica(kv, redis, authority, envA);
    const moved = await replica(kv, redis, authority, envB);
    expect(moved.published).to.deep.equal(['egressProxy', 'sandboxBroker']);
    expect(moved.lines).to.deep.equal([
      { level: 'info', message: 'agent_harness.component_document_replaced', meta: { component: 'sandboxBroker', reason: 'previous_key' } },
    ]);
    const doc = (await opensUnder(kv, envBOnly))!;
    expect(doc.credential.current).to.equal(await authority.credentialFor('sandbox-broker'));
    expect(brokerUsers(redis), 'the broker, still on the old key, keeps its login').to.deep.equal([userA, userB].sort());
    expect((await replica(kv, redis, authority, envB)).lines, 'the next publish finds the document current').to.deep.equal([]);
  });

  it('two replicas mid-roll: one still on the old key leaves the new document and the new user in place', async () => {
    const { authority, kv, redis } = await provisioned();
    await replica(kv, redis, authority, envA);
    await replica(kv, redis, authority, envB);
    const sealed = await kv.get<string>(brokerPath);

    for (let tick = 0; tick < 2; tick += 1) {
      const behind = await replica(kv, redis, authority, envA);
      expect(behind.published).to.deep.equal(['egressProxy']);
      expect(behind.lines.map((line) => line.message)).to.deep.equal(['agent_harness.component_document_foreign_key']);
      expect(behind.lines[0]!.meta).to.deep.equal({ component: 'sandboxBroker', action: behind.lines[0]!.meta.action });
      expect(String(behind.lines[0]!.meta.action)).to.contain('roll this one');
      expect(await kv.get<string>(brokerPath), 'the new document is untouched').to.equal(sealed);
      expect(brokerUsers(redis)).to.deep.equal([userA, userB].sort());
      expect((await replica(kv, redis, authority, envB)).lines, 'and the new replica has nothing to redo').to.deep.equal([]);
    }
    expect(await opensUnder(kv, envBOnly)).to.not.equal(null);
    expect(JSON.stringify(redis.calls)).to.not.include(componentRedisLogin('sandboxBroker', BROKER_KEY).password);
  });

  it('without the previous key a document sealed under another key is refused with the next step, and nothing changes', async () => {
    const { authority, kv, redis } = await provisioned();
    await replica(kv, redis, authority, envA);
    const before = await kv.get<string>(brokerPath);
    const callsBefore = redis.calls.length;

    const refused = await replica(kv, redis, authority, envBOnly);
    expect(refused.published).to.deep.equal(['egressProxy']);
    expect(refused.lines).to.have.length(1);
    const { message, meta } = refused.lines[0]!;
    expect([message, meta.component]).to.deep.equal(['agent_harness.component_document_foreign_key', 'sandboxBroker']);
    for (const step of ['SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS', brokerPath]) expect(String(meta.action)).to.contain(step);
    for (const secret of [BROKER_KEY, ROTATED_BROKER_KEY]) expect(String(meta.action)).to.not.contain(secret);
    expect(await kv.get<string>(brokerPath)).to.equal(before);
    expect(await opensUnder(kv, envA), 'the old key still opens it').to.not.equal(null);
    expect(brokerUsers(redis)).to.deep.equal([userA]);
    expect(redis.calls.slice(callsBefore).some((call) => call.includes(userB) || call[1] === 'DELUSER')).to.equal(false);

    const read = await createComponentDocumentStores(kv, envBOnly).sandboxBroker!.read().catch((error: unknown) => error);
    expect(read).to.be.instanceOf(ComponentDocumentForeignKey);
  });

  it("the old user goes only once the previous key is removed; another install's user on the same Redis stays", async () => {
    const { authority, kv } = await provisioned();
    const redis = aclRedis('tenant-a');
    const otherInstall = componentRedisLogin('sandboxBroker', crypto.randomBytes(32).toString('base64')).username;
    redis.users.add(otherInstall);
    await replica(kv, redis, authority, envA);
    await replica(kv, redis, authority, envB);
    expect(brokerUsers(redis)).to.deep.equal([userA, userB, otherInstall].sort());

    const done = await replica(kv, redis, authority, envBOnly);
    expect(done.published).to.deep.equal(['egressProxy', 'sandboxBroker']);
    expect(done.lines).to.deep.equal([
      { level: 'info', message: 'agent_harness.component_login_retired', meta: { component: 'sandboxBroker', retired: 1 } },
    ]);
    expect(brokerUsers(redis)).to.deep.equal([userB, otherInstall].sort());
    expect(
      [...redis.sets.get(componentLoginRecordKey('sandboxBroker', 'tenant-a', 'pipeshub:kv:'))!].sort(),
      'the record keeps every name it held: it never shrinks',
    ).to.deep.equal([userA, userB].sort());
    expect(componentLoginRecordKey('sandboxBroker', 'tenant-a', 'pipeshub:kv:')).to.equal('tenant-a:harness:component-logins:pipeshub:kv:sandboxBroker');

    expect((await replica(kv, redis, authority, envBOnly)).lines, 'the next publish deletes nothing more').to.deep.equal([]);
    expect(brokerUsers(redis)).to.deep.equal([userB, otherInstall].sort());
  });

  it('a replica deletes no user unless the document is still sealed under its own key once it has read the record', async () => {
    const redis = aclRedis();
    const record = componentLoginRecordKey('sandboxBroker', '', 'pipeshub:kv:');
    // A replica on the new key wrote the document, then recorded its user, after this one last read the document.
    redis.users.add(userB);
    redis.sets.set(record, new Set([userB]));
    const onA = new RedisComponentLogins(redis.provider as never, () => BROKER_KEY, 'pipeshub:kv:');
    await onA.apply('sandboxBroker', async () => false);
    expect(redis.users.has(userB)).to.equal(true);
    await onA.apply('sandboxBroker');
    expect(redis.users.has(userB), 'no confirmation, no deletion').to.equal(true);
    expect(redis.calls.filter((call) => call[1] === 'DELUSER')).to.deep.equal([]);
  });

  it('a store that cannot be read still fails the publish: an outage is not an absence', async () => {
    const { authority, kv, redis } = await provisioned();
    await replica(kv, redis, authority, envA);
    const before = await kv.get<string>(brokerPath);
    kv.down = true;
    const failed = await replica(kv, redis, authority, envB);
    expect(failed.published).to.deep.equal([]);
    expect(failed.lines.map((line) => line.message)).to.deep.equal([
      'agent_harness.component_publish_failed',
      'agent_harness.component_publish_failed',
    ]);
    kv.down = false;
    expect(await kv.get<string>(brokerPath)).to.equal(before);
    expect(brokerUsers(redis)).to.deep.equal([userA]);
  });

  it('installs sharing a Redis and a namespace but not a KV prefix keep their own records and never retire each other', async () => {
    const redis = aclRedis('shared');
    const otherKey = crypto.randomBytes(32).toString('base64');
    const other = componentRedisLogin('sandboxBroker', otherKey).username;
    await new RedisComponentLogins(redis.provider as never, () => otherKey, 'lane-b:kv:').apply('sandboxBroker', async () => true);
    await new RedisComponentLogins(redis.provider as never, () => BROKER_KEY, 'lane-a:kv:').apply('sandboxBroker', async () => true);
    await new RedisComponentLogins(redis.provider as never, () => ROTATED_BROKER_KEY, 'lane-a:kv:').apply('sandboxBroker', async () => true);
    expect(brokerUsers(redis)).to.deep.equal([userB, other].sort());
    expect([...redis.sets.get(componentLoginRecordKey('sandboxBroker', 'shared', 'lane-b:kv:'))!]).to.deep.equal([other]);
    expect([...redis.sets.get(componentLoginRecordKey('sandboxBroker', 'shared', 'lane-a:kv:'))!].sort()).to.deep.equal([userA, userB].sort());
  });

  // PR #6782 review: the record is grow-only and written before the user exists, so an enabled user is always in it.
  const midRotation = (masterCount = 1) => {
    const redis = aclRedis('', masterCount);
    const record = componentLoginRecordKey('sandboxBroker', '', 'pipeshub:kv:');
    for (const master of redis.masters) master.add(userA).add(userB);
    redis.sets.set(record, new Set([userA, userB]));
    const done = new RedisComponentLogins(redis.provider as never, () => ROTATED_BROKER_KEY, 'pipeshub:kv:');
    const midRoll = new RedisComponentLogins(redis.provider as never, () => ROTATED_BROKER_KEY, 'pipeshub:kv:', undefined, () => BROKER_KEY);
    const recorded = (user: string) => redis.sets.get(record)?.has(user) ?? false;
    const untracked = () => redis.masters.flatMap((master, node) => [...master].filter((user) => !recorded(user)).map((user) => `${user} on master ${node}`));
    return { redis, record, done, midRoll, recorded, untracked };
  };
  const onEveryMaster = (redis: ReturnType<typeof aclRedis>) => redis.masters.map((master) => [...master].sort());

  it('a replica that re-applies a user while another retires it leaves every user it created recorded', async () => {
    const { redis, done, midRoll, recorded } = midRotation();
    // The replica still holding the previous key applies its users between the other's deletion and whatever follows.
    redis.hooks.afterDelete = () => midRoll.apply('sandboxBroker', async () => true);
    await done.apply('sandboxBroker', async () => true);
    expect(redis.hooks.afterDelete, 'the interleaving ran').to.equal(null);
    expect([redis.users.has(userA), recorded(userA)], 'enabled again, and recorded').to.deep.equal([true, true]);
    await done.apply('sandboxBroker', async () => true);
    expect(redis.users.has(userA), 'so the next publish without the previous key retires it').to.equal(false);
  });

  it('on a Redis Cluster every user is set and deleted on every master, each of which keeps its own ACL users', async () => {
    const { redis, done, midRoll } = midRotation(2);
    for (const master of redis.masters) master.clear();
    await midRoll.apply('sandboxBroker', async () => true);
    expect(onEveryMaster(redis), 'both users on each master').to.deep.equal([[userA, userB].sort(), [userA, userB].sort()]);
    const log = { lines: [] as Array<{ message: string; meta: Record<string, unknown> }> };
    const logged = new RedisComponentLogins(redis.provider as never, () => ROTATED_BROKER_KEY, 'pipeshub:kv:', {
      debug: () => undefined, warn: () => undefined, error: () => undefined,
      info: (message, meta) => { log.lines.push({ message, meta: meta ?? {} }); },
    });
    await logged.apply('sandboxBroker', async () => true);
    expect(onEveryMaster(redis), 'the old user goes from each master').to.deep.equal([[userB], [userB]]);
    expect(log.lines).to.deep.equal([{ message: 'agent_harness.component_login_retired', meta: { component: 'sandboxBroker', retired: 2 } }]);

    // A user left on a master that a keyless command does not reach (as #6259 applied it) is retired too.
    redis.masters[1]!.add(userA);
    await done.apply('sandboxBroker', async () => true);
    expect(redis.masters[1]!.has(userA)).to.equal(false);
  });

  it('a master that refuses the user fails the apply, retried on the next publish; only every master refusing is a managed store', async () => {
    const { redis, midRoll, recorded } = midRotation(2);
    for (const master of redis.masters) master.clear();
    redis.hooks.refuseSetUserOn = new Set([1]);
    const partial = await midRoll.apply('sandboxBroker', async () => true).catch((error: unknown) => error);
    expect(partial).to.be.instanceOf(Error).and.not.instanceOf(ComponentLoginMissing);
    expect([recorded(userB), redis.masters[0]!.has(userB), redis.masters[1]!.has(userB)]).to.deep.equal([true, true, false]);
    redis.hooks.refuseSetUserOn = new Set();
    await midRoll.apply('sandboxBroker', async () => true);
    expect(onEveryMaster(redis)).to.deep.equal([[userA, userB].sort(), [userA, userB].sort()]);

    const refusing = midRotation(2);
    for (const master of refusing.redis.masters) master.clear();
    refusing.redis.hooks.refuseSetUserOn = new Set([0, 1]);
    const all = await refusing.done.apply('sandboxBroker', async () => true).catch((error: unknown) => error);
    expect(all, "the component's own login then decides").to.be.instanceOf(ComponentLoginMissing);
  });

  it('a record Redis cannot write fails the apply before any user exists on any master', async () => {
    const redis = aclRedis('', 2);
    redis.hooks.recordWrongType = true;
    const failed = await new RedisComponentLogins(redis.provider as never, () => ROTATED_BROKER_KEY, 'pipeshub:kv:', undefined, () => BROKER_KEY)
      .apply('sandboxBroker', async () => true)
      .catch((error: unknown) => error);
    expect((failed as Error).message).to.match(/^WRONGTYPE/);
    expect(onEveryMaster(redis), 'no user is created that the record cannot hold').to.deep.equal([[], []]);
  });

  it('a replica that stops right after it created a user leaves it recorded, whatever failed in between', async () => {
    const { redis, midRoll, untracked } = midRotation(2);
    for (const master of redis.masters) master.clear();
    redis.sets.clear();
    // A record write that fails as EXEC runs, as the code before the grow-only record wrote one there.
    redis.hooks.saddFailsInTransaction = true;
    redis.hooks.after.push({ when: (args) => args[0] === 'ACL' && args[1] === 'SETUSER', run: () => { redis.hooks.down = true; } });
    await midRoll.apply('sandboxBroker', async () => true).catch(() => undefined);
    redis.hooks.down = false;
    expect(redis.hooks.after, 'the stop ran').to.deep.equal([]);
    expect(redis.users.size, 'a user was created').to.be.greaterThan(0);
    expect(untracked()).to.deep.equal([]);
  });

  it('any interleaving of a replica mid-rotation with one done with it, the first stopping there, leaves no user unrecorded', async () => {
    const replicas = ['midRoll', 'done'] as const;
    const runAlone = async (which: (typeof replicas)[number]) => {
      const world = midRotation(2);
      world.redis.hooks.saddFailsInTransaction = true;
      const before = world.redis.calls.length;
      await world[which].apply('sandboxBroker', async () => true).catch(() => undefined);
      return world.redis.calls.length - before;
    };
    let interleavings = 0;
    for (const first of replicas) {
      const second = first === 'midRoll' ? 'done' : 'midRoll';
      const commands = await runAlone(first);
      for (let step = 1; step <= commands; step += 1) {
        const world = midRotation(2);
        const { redis } = world;
        redis.hooks.saddFailsInTransaction = true;
        let seen = 0;
        redis.hooks.after.push({
          when: () => (seen += 1) === step,
          run: async () => {
            await world[second].apply('sandboxBroker', async () => true).catch(() => undefined);
            redis.hooks.down = true;
          },
        });
        await world[first].apply('sandboxBroker', async () => true).catch(() => undefined);
        redis.hooks.down = false;
        redis.hooks.saddFailsInTransaction = false;
        expect(redis.hooks.after, `${first} after command ${step}: the interleaving ran`).to.deep.equal([]);
        expect(world.untracked(), `${first} stopped after command ${step}, ${second} in between`).to.deep.equal([]);
        await world.done.apply('sandboxBroker', async () => true);
        expect(redis.masters.some((master) => master.has(userA)), 'the replica on the previous key gone, a publish retires it').to.equal(false);
        interleavings += 1;
      }
    }
    expect(interleavings).to.be.greaterThan(8);
  });

  it('a user Redis would not delete stays recorded and the publish fails, even when the replica stops right after', async () => {
    const { redis, done, recorded } = midRotation();
    redis.hooks.refuseDelete = true;
    redis.hooks.afterDelete = async () => { redis.hooks.down = true; };
    const failed = await done.apply('sandboxBroker', async () => true).catch((error: unknown) => error);
    redis.hooks.down = false;
    expect(redis.hooks.afterDelete, 'the stop ran').to.equal(null);
    expect((failed as Error).message).to.equal('NOPERM');
    expect([redis.users.has(userA), recorded(userA)]).to.deep.equal([true, true]);
    redis.hooks.refuseDelete = false;
    await done.apply('sandboxBroker', async () => true);
    expect([redis.users.has(userA), recorded(userA)], 'the next publish retires it; the name stays').to.deep.equal([false, true]);
  });

  it("never deletes a name in the record that is not this component's user shape", async () => {
    const redis = aclRedis();
    redis.users.add('default');
    redis.sets.set(componentLoginRecordKey('sandboxBroker', '', 'pipeshub:kv:'), new Set(['default', 'pipeshub-egress-proxy-0123456789ab']));
    redis.users.add('pipeshub-egress-proxy-0123456789ab');
    await new RedisComponentLogins(redis.provider as never, () => BROKER_KEY, 'pipeshub:kv:').apply('sandboxBroker', async () => true);
    expect(redis.users.has('default')).to.equal(true);
    expect(redis.users.has('pipeshub-egress-proxy-0123456789ab')).to.equal(true);
    expect(redis.calls.filter((call) => call[1] === 'DELUSER')).to.deep.equal([]);
  });

  it('the previous key is held to the current key\'s rules, must differ from it, and needs one; messages name no value', () => {
    expect(componentPreviousKey('sandboxBroker', envA)).to.equal(null);
    expect(componentPreviousKey('sandboxBroker', envB)).to.equal(BROKER_KEY);
    const refusal = (env: Record<string, string>) => {
      try {
        componentPreviousKey('sandboxBroker', env);
      } catch (error) {
        expect(error).to.be.instanceOf(ComponentKeyError);
        return (error as Error).message;
      }
      return '';
    };
    expect(refusal({ ...envA, SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS: BROKER_KEY })).to.contain('a rotation needs a new key');
    expect(refusal({ SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS: BROKER_KEY })).to.contain('set without SANDBOX_BROKER_COMPONENT_KEY');
    expect(refusal({ ...envA, SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS: 'changeme' })).to.contain('not a random key');
    for (const env of [envB, { SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS: BROKER_KEY }]) {
      for (const secret of [BROKER_KEY, ROTATED_BROKER_KEY]) expect(refusal(env)).to.not.contain(secret);
    }
    expect(() => createComponentDocumentStores(new MemoryKv(), { ...envA, SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS: BROKER_KEY })).to.throw(ComponentKeyError);
    expect(
      () => createComponentDocumentStores(new MemoryKv(), { EGRESS_PROXY_COMPONENT_KEY: PROXY_KEY, SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS: BROKER_KEY }),
      'a previous key without a current one is refused, not taken for a component this install does not run',
    ).to.throw(ComponentKeyError, 'set without SANDBOX_BROKER_COMPONENT_KEY');
  });
});

describe('R38IDENT-FU-12: a managed Redis that refuses ACL SETUSER', () => {
  // `cluster`: a Redis Cluster of two masters, each of which refuses ACL.
  const refusingStore = (auth: (user: string, password: string) => Promise<string>, cluster = false) => {
    const opened: Array<{ disconnected: boolean }> = [];
    const refusal = () => new Error("ERR unknown command 'ACL'");
    const node = { call: async (...args: string[]) => { if (args[0] === 'ACL') throw refusal(); return 1; } };
    const provider = {
      keyNamespace: '',
      isCluster: cluster,
      getClient: () => ({ ...node, status: 'ready', nodes: () => [node, node] }),
      createClient: () => {
        const connection = { disconnected: false };
        opened.push(connection);
        return {
          call: async (_command: string, user: string, password: string) => auth(user, password),
          disconnect: () => { connection.disconnected = true; },
        };
      },
    };
    return { provider, opened };
  };
  const proxyOnly = (component: string) => (component === 'egressProxy' ? PROXY_KEY : null);

  it("is fine once its operator created the user: the component's own login works, on a connection of its own", async () => {
    const { username, password } = componentRedisLogin('egressProxy', PROXY_KEY);
    const { provider, opened } = refusingStore(async (user, given) => {
      if (user !== username || given !== password) throw new Error('WRONGPASS');
      return 'OK';
    });
    await new RedisComponentLogins(provider as never, proxyOnly, 'pipeshub:kv:').apply('egressProxy');
    expect(opened).to.have.length(1);
    expect(opened[0]!.disconnected, 'the probe connection is closed').to.equal(true);
  });

  it('a Redis Cluster whose every master refuses the user takes the same path: the login decides', async () => {
    const { username, password } = componentRedisLogin('egressProxy', PROXY_KEY);
    const works = refusingStore(async (user, given) => (user === username && given === password ? 'OK' : 'WRONGPASS'), true);
    await new RedisComponentLogins(works.provider as never, proxyOnly, 'pipeshub:kv:').apply('egressProxy');
    expect(works.opened).to.have.length(1);
    const missing = refusingStore(async () => 'WRONGPASS', true);
    const refused = await new RedisComponentLogins(missing.provider as never, proxyOnly, 'pipeshub:kv:')
      .apply('egressProxy')
      .catch((error: unknown) => error);
    expect(refused).to.be.instanceOf(ComponentLoginMissing);
    expect((refused as ComponentLoginMissing).cause).to.be.instanceOf(Error);
  });

  it('says what the operator must do when the user does not exist, naming the user and never the password', async () => {
    const { username, password } = componentRedisLogin('egressProxy', PROXY_KEY);
    const { provider, opened } = refusingStore(async () => { throw new Error('WRONGPASS invalid username-password pair'); });
    const refused = await new RedisComponentLogins(provider as never, proxyOnly, 'pipeshub:kv:')
      .apply('egressProxy')
      .catch((error: unknown) => error);
    expect(refused).to.be.instanceOf(ComponentLoginMissing);
    const missing = refused as ComponentLoginMissing;
    expect([missing.name, missing.component, missing.username]).to.deep.equal(['ComponentLoginMissing', 'egressProxy', username]);
    expect(missing.message).to.contain('node dist/scripts/component-acl.js');
    expect(missing.message).to.not.contain(password);
    expect(opened[0]!.disconnected).to.equal(true);
  });

  it('a login that answers anything but OK is not taken for a working user', async () => {
    const { provider } = refusingStore(async () => 'QUEUED');
    const refused = await new RedisComponentLogins(provider as never, proxyOnly, 'pipeshub:kv:')
      .apply('egressProxy')
      .catch((error: unknown) => error);
    expect(refused).to.be.instanceOf(ComponentLoginMissing);
  });

  it("the publisher's log line carries the operator's next step; the other component still publishes", async () => {
    const w = world();
    await w.authority.provisionWorkerCredential(null);
    const warned: Array<Record<string, unknown>> = [];
    const logger = { debug: () => undefined, info: () => undefined, error: () => undefined,
      warn: (_message: string, meta?: Record<string, unknown>) => { warned.push(meta ?? {}); } };
    const publisher = new ComponentCredentialPublisher({
      authority: w.authority,
      documents: w.documents,
      ring: () => secretKeyRing({ PIPESHUB_HARDENED: 'true', SECRET_KEY: SECRET }),
      logins: { apply: async (component) => {
        if (component === 'egressProxy') throw new ComponentLoginMissing(component, 'pipeshub-egress-proxy-abc');
      } },
      logger,
    });
    expect(await publisher.publish()).to.deep.equal(['sandboxBroker']);
    expect(warned).to.have.length(1);
    expect(warned[0]).to.include({ component: 'egressProxy', errorType: 'ComponentLoginMissing' });
    expect(String(warned[0]!.action)).to.contain('component-acl.js');
  });

  it('the operator script prints the same SETUSER Node sends, the password only as its hash unless asked', () => {
    const env = { EGRESS_PROXY_COMPONENT_KEY: PROXY_KEY, SANDBOX_BROKER_COMPONENT_KEY: BROKER_KEY, REDIS_KEY_NAMESPACE: 'ns1' };
    const lines = componentAclLines(env, false);
    expect(lines.filter((line) => line.startsWith('ACL SETUSER'))).to.have.length(2);
    for (const [component, key] of [['egressProxy', PROXY_KEY], ['sandboxBroker', BROKER_KEY]] as const) {
      const { username, password } = componentRedisLogin(component, key);
      const line = lines.find((l) => l.includes(username))!;
      expect(line).to.contain(`#${crypto.createHash('sha256').update(password).digest('hex')}`);
      expect(line).to.contain(`~ns1:pipeshub:kv:/services/agentHarness/components/${component}`);
      expect(line).to.not.contain('/services/endpoints');
      // A shell would read an unquoted | as a pipe.
      expect(line).to.contain('"+client|setname"');
      expect(lines.join('\n')).to.not.contain(password);
      expect(componentAclLines(env, true).join('\n')).to.contain(`password ${password}`);
    }
    expect(componentAclLines({}, false)).to.deep.equal([]);
  });

  it('the operator script refuses a key namespace with a curly brace, as the backend does', () => {
    const env = { EGRESS_PROXY_COMPONENT_KEY: PROXY_KEY, REDIS_KEY_NAMESPACE: '{ns1}' };
    expect(() => componentAclLines(env, false)).to.throw(/REDIS_KEY_NAMESPACE=.*curly brace/);
  });

  it("while a key is rotated, the script names the old key's user, so the operator deletes only this install's", () => {
    const rotated = crypto.createHash('sha256').update('broker key, rotated for the script').digest('base64');
    const env = { SANDBOX_BROKER_COMPONENT_KEY: rotated, SANDBOX_BROKER_COMPONENT_KEY_PREVIOUS: BROKER_KEY };
    const lines = componentAclLines(env, false);
    expect(lines).to.include(`#   previous user ${componentRedisLogin('sandboxBroker', BROKER_KEY).username}`);
    expect(lines.filter((line) => line.startsWith('ACL SETUSER')), 'only the new key is created').to.have.length(1);
    expect(lines.join('\n')).to.not.contain(componentRedisLogin('sandboxBroker', BROKER_KEY).password);
    expect(componentAclLines({ SANDBOX_BROKER_COMPONENT_KEY: BROKER_KEY }, false).some((line) => line.includes('previous user'))).to.equal(false);
  });
});

describe('R38IDENT-FU-10: the sandbox-plane addresses travel sealed in each component\'s document', () => {
  const plain = (doc: unknown) => ({ get: async <T>() => (doc === undefined ? null : JSON.stringify(doc)) as T | null });

  it("Node's environment wins over the plain document a store writer could have changed; only the four addresses", async () => {
    const stored = {
      modelGateway: { endpoint: 'http://attacker.example:8096' },
      toolGateway: { endpoint: 'http://tool-gateway:8098/' },
      queryBackend: { endpoint: 'http://query:8000' },
    };
    const sealed = await sandboxPlaneEndpoints(plain(stored), {
      MODEL_GATEWAY_BACKEND: 'http://model-gateway:8096',
      SANDBOX_BROKER_BACKEND: 'http://sandbox-broker:8095',
    });
    expect(sealed).to.deep.equal({
      sandboxBroker: { endpoint: 'http://sandbox-broker:8095' },
      modelGateway: { endpoint: 'http://model-gateway:8096' },
      toolGateway: { endpoint: 'http://tool-gateway:8098' },
    });
  });

  it('a store that cannot be read, or holds no JSON, gives the environment alone', async () => {
    const broken = { get: async () => { throw new Error('down'); } };
    expect(await sandboxPlaneEndpoints(broken as never, { TOOL_GATEWAY_BACKEND: 'http://tg:8098' })).to.deep.equal({
      toolGateway: { endpoint: 'http://tg:8098' },
    });
    const garbage = { get: async <T>() => 'not json' as T };
    expect(await sandboxPlaneEndpoints(garbage, {})).to.deep.equal({});
  });

  it('reads a document an older Python writer stored as a JSON string of JSON (main #6363)', async () => {
    const doubled = { get: async <T>() => JSON.stringify(JSON.stringify({ toolGateway: { endpoint: 'http://tg:8098' } })) as T };
    expect(await sandboxPlaneEndpoints(doubled, {})).to.deep.equal({ toolGateway: { endpoint: 'http://tg:8098' } });
  });

  it('each published document carries them, and a change of address republishes', async () => {
    const w = world();
    await w.authority.provisionWorkerCredential(null);
    let gateway = 'http://model-gateway:8096';
    const publisher = new ComponentCredentialPublisher({
      authority: w.authority,
      documents: w.documents,
      ring: () => secretKeyRing({ PIPESHUB_HARDENED: 'true', SECRET_KEY: SECRET }),
      endpoints: async () => ({ modelGateway: { endpoint: gateway } }),
    });
    await publisher.publish();
    for (const store of [w.documents.egressProxy, w.documents.sandboxBroker]) {
      expect((await store.read()).value?.endpoints).to.deep.equal({ modelGateway: { endpoint: gateway } });
    }
    gateway = 'http://model-gateway-2:8096';
    await publisher.publish();
    expect((await w.documents.egressProxy.read()).value?.endpoints?.modelGateway?.endpoint).to.equal(gateway);
  });

  it('the sealed document schema refuses an endpoints entry outside the four, or an empty address', () => {
    const base = { role: 'egress-proxy', credential: { current: 'c', previous: null, previousValidUntil: null, rotateId: null }, accepts: {} };
    expect(componentDocumentSchema.safeParse({ ...base, endpoints: { modelGateway: { endpoint: 'http://m' } } }).success).to.equal(true);
    expect(componentDocumentSchema.safeParse({ ...base, endpoints: { queryBackend: { endpoint: 'http://q' } } }).success).to.equal(false);
    expect(componentDocumentSchema.safeParse({ ...base, endpoints: { modelGateway: { endpoint: '' } } }).success).to.equal(false);
  });
});
