/**
 * The conversation module's container composes the agent harness (and session
 * erasure, which runs whether or not the harness is on: X-5), without touching
 * Redis while the deployment has not asked for the harness.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Container } from 'inversify';
import { EnterpriseSearchAgentContainer } from '../../../../src/modules/enterprise_search/container/es.container';
import { broughtWithQuestion } from '../../../../src/modules/enterprise_search/utils/stored-scope';
import { KeyValueStoreService } from '../../../../src/libs/services/keyValueStore.service';
import * as composition from '../../../../src/modules/agent-harness/composition';
import * as controlPlaneEvents from '../../../../src/modules/agent-harness/adapters/messaging/control-plane-event-broker';
import * as redisProviders from '../../../../src/libs/services/redis/connectionProviderFactory';
import * as messageBroker from '../../../../src/libs/services/message-broker.factory';
import * as citationTriggers from '../../../../src/modules/enterprise_search/services/citation-verification-triggers';
import { TokenScopes } from '../../../../src/libs/enums/token-scopes.enum';
import jwt from 'jsonwebtoken';
import { InMemoryLiveBus } from '../../../../src/modules/agent-harness/adapters/in-memory-live-bus';
import { RedisLiveBus } from '../../../../src/modules/agent-harness/adapters/redis/redis-live-bus';
import { AGENT_HARNESS_LIVE_FRAMES } from '../../../../src/modules/agent-harness/binders/tokens';
import { LIVE_FRAMES_FEATURE } from '../../../../src/modules/agent-harness/domain/node-capabilities';
import { ActivityFrame } from '../../../../src/modules/agent-harness/projection/activity';
import { LiveDelta } from '../../../../src/modules/agent-harness/projection/frames';
import { nodeCapabilitiesOf } from '../../../../src/modules/agent-harness/transport/internal-routes';
import { InMemoryErasureJobStore } from '../../../../src/modules/agent-harness/adapters/in-memory-session-erasure';
import { ImmediateOrgErasureSteps } from '../../../../src/modules/agent-harness/application/org-erasure-steps';
import {
  SessionErasureRunner,
  SessionErasureWorker,
} from '../../../../src/modules/agent-harness/application/session-erasure';
import { createErasureSteps } from '../../../../src/modules/agent-harness/application/session-erasure-steps';
import { PrincipalErasureRunner } from '../../../../src/modules/agent-harness/application/principal-erasure';
import {
  ORG_ERASURE_STEPS,
  type PrincipalErasureJob,
} from '../../../../src/modules/agent-harness/domain/principal-erasure';
import {
  ERASURE_BACKOFF_MAX_MS,
  ERASURE_STEPS,
  erasureBackoffMs,
} from '../../../../src/modules/agent-harness/domain/session-erasure';
import type { ConversationTurnDeps } from '../../../../src/modules/enterprise_search/services/conversation/turn/turn-deps';
import { CONVERSATION_TYPES } from '../../../../src/modules/enterprise_search/services/conversation/conversation.types';
import {
  admittedWithoutCheck,
  chatReadersAmong,
  useChatReaders,
} from '../../../../src/modules/enterprise_search/utils/chat-section-change';

const HARNESS_ENV = [
  'REPLICA_SET_AVAILABLE',
  'AGENT_HARNESS_RELAY_ENABLED',
  'AGENT_HARNESS_WORKER_ENABLED',
  'ENABLE_AGENT_HARNESS',
];

const appConfig = {
  jwtSecret: 'jwt',
  scopedJwtSecret: 'scoped',
  aiBackend: 'http://query:8000',
  storageBackend: 'http://storage:3000',
  storage: { storageType: 'local' },
} as never;

const cmConfig = {
  redisConfig: { host: 'redis', port: 6379 },
} as never;

const fakeKv = (overrides: Record<string, unknown> = {}) => ({
  connect: sinon.stub().resolves(),
  disconnect: sinon.stub().resolves(),
  isConnected: sinon.stub().returns(true),
  get: sinon.stub().resolves(null),
  usesEtcd: () => false,
  ...overrides,
});

const setInstance = (container: Container | undefined): void => {
  (EnterpriseSearchAgentContainer as unknown as { instance: Container | undefined }).instance =
    container;
};

describe('EnterpriseSearchAgentContainer with the agent harness', () => {
  beforeEach(() => {
    const env: NodeJS.ProcessEnv = { ...process.env, SECRET_KEY: '82caea2952e4c88729a5665d901f67aaab60ec12d7e52de6be6a11ec2f23a1c2' };
    for (const name of HARNESS_ENV) delete env[name];
    sinon.stub(process, 'env').value(env);
  });

  afterEach(async () => {
    // Without a container, quiesce stops only the recordIndexed subscriber initialize started: with no broker here it
    // retries until stopped, and its warnings would land in later files' log assertions.
    setInstance(undefined);
    await EnterpriseSearchAgentContainer.quiesce();
    sinon.restore();
  });

  it('composes the harness, starts session erasure, and opens no Redis while the harness is off', async () => {
    const kv = fakeKv();
    sinon.stub(KeyValueStoreService, 'getInstance').returns(kv as never);
    const redis = sinon.stub(redisProviders, 'getRedisProvider');
    const erasure = sinon.stub(composition, 'startSessionErasureServices').resolves();

    const container = await EnterpriseSearchAgentContainer.initialize(cmConfig, appConfig);

    expect(kv.connect.calledOnce).to.equal(true);
    expect(container.get('KeyValueStoreService')).to.equal(kv);
    expect(container.isBound('AuthMiddleware')).to.equal(true);
    for (const key of [
      composition.AGENT_HARNESS_EXECUTION_SERVICE,
      composition.AGENT_HARNESS_SCHEDULE_FIRER,
      composition.AGENT_HARNESS_PUBLICATIONS,
      composition.AGENT_HARNESS_SESSION_FORKS,
      composition.AGENT_HARNESS_ERASURE_WORKER,
      composition.AGENT_HARNESS_RETENTION_SWEEPER,
    ]) {
      expect(container.isBound(key), key).to.equal(true);
    }
    expect(redis.called).to.equal(false);
    expect(erasure.calledOnce).to.equal(true);
    expect(erasure.firstCall.args[0]).to.equal(container);
    expect(EnterpriseSearchAgentContainer.getInstance()).to.equal(container);
  });

  it("gives the turn handlers the journal of the runs that wrote a chat's answers, with the harness off too", async () => {
    sinon.stub(KeyValueStoreService, 'getInstance').returns(fakeKv() as never);
    sinon.stub(composition, 'startSessionErasureServices').resolves();
    const container = await EnterpriseSearchAgentContainer.initialize(cmConfig, appConfig);
    const deps = container.get<ConversationTurnDeps>(CONVERSATION_TYPES.ConversationTurnDeps);
    expect(deps.runJournal?.()?.readRun).to.be.a('function');
    expect(deps.runJournal?.()?.hasRun).to.be.a('function');
  });

  it("hands the harness adapters that read the app config when used, so a refreshed config reaches them", async () => {
    const config = {
      jwtSecret: 'jwt-1',
      scopedJwtSecret: 'scoped-1',
      aiBackend: 'http://query-1:8000',
      storageBackend: 'http://storage-1:3000',
      storage: { storageType: 'local' },
    };
    const kv = fakeKv({
      get: sinon
        .stub()
        .resolves(JSON.stringify({ sandboxBroker: { endpoint: 'http://broker:9000' } })),
    });
    sinon.stub(KeyValueStoreService, 'getInstance').returns(kv as never);
    sinon.stub(composition, 'startSessionErasureServices').resolves();
    const consumer = { consumer: true };
    const createConsumer = sinon
      .stub(messageBroker, 'createDedicatedMessageConsumer')
      .returns(consumer as never);
    const citationConsumer = sinon
      .stub(messageBroker, 'createCitationVerifyMessageConsumer')
      .returns({ connect: () => new Promise(() => undefined) } as never);
    const bind = sinon.spy(composition, 'bindAgentHarness');

    await EnterpriseSearchAgentContainer.initialize(cmConfig, config as never);
    Object.assign(config, {
      jwtSecret: 'jwt-2',
      scopedJwtSecret: 'scoped-2',
      aiBackend: 'http://query-2:8000',
      storageBackend: 'http://storage-2:3000',
    });

    const deps = bind.firstCall.args[1];
    // The adapters keep the config readers private; reading them is the point here.
    const reader = (adapter: unknown, field: string): (() => unknown) =>
      (adapter as Record<string, () => unknown>)[field]!;
    const fresh = { aiBackend: 'http://query-2:8000', jwtSecret: 'jwt-2', scopedJwtSecret: 'scoped-2' };

    expect(deps.inlineClaimer!()).to.equal('http://query-2:8000');
    // What an agent's asker brings with a question: a file the agent makes asks its reader for these too.
    expect(deps.questionSources).to.equal(broughtWithQuestion);
    for (const adapter of [deps.agentAccess, deps.recordAccess, deps.artifactAccess, deps.publications!.authority]) {
      expect(reader(adapter, 'aiBackend')()).to.equal('http://query-2:8000');
    }
    expect(reader(deps.schedules!.actors, 'jwtSecret')()).to.equal('jwt-2');
    for (const adapter of [deps.forks!.artifacts, deps.erasure!.artifacts, deps.erasure!.agentDeletions]) {
      expect(reader(adapter, 'config')()).to.deep.equal(fresh);
    }
    expect(await reader(deps.forks!.objects, 'endpoint')()).to.deep.equal({
      baseUrl: 'http://storage-2:3000',
      storageType: 'local',
    });
    const token = (deps.forks!.objects as unknown as { storageToken: (orgId: string) => string }).storageToken('org-9');
    const claims = jwt.verify(token, 'scoped-2') as jwt.JwtPayload;
    expect(claims).to.deep.include({ orgId: 'org-9', scopes: [TokenScopes.STORAGE_TOKEN] });
    expect((claims.exp ?? 0) - (claims.iat ?? 0)).to.equal(300);

    expect(await deps.sandboxBrokerEndpoint!()).to.equal('http://broker:9000');
    expect(deps.schedules!.connectorEvents!.consumer()).to.equal(consumer);
    expect(createConsumer.firstCall.args.slice(2)).to.deep.equal([
      'agent-harness-triggers',
      'agent-harness-triggers',
    ]);
    // the parts registry's consumers retry by default on every broker: Kafka commits an offset only after
    // the change was applied (manualCommit), and Redis keeps bringing a change back for about an hour.
    expect(deps.memoryParts!.consumer(3)).to.equal(consumer);
    const [, , clientId, groupId, tuning] = createConsumer.secondCall.args;
    expect([(clientId as string).startsWith('memory-part-registry-'), groupId]).to.deep.equal([true, 'memory-part-registry']);
    expect(tuning).to.deep.equal({
      kafka: { manualCommit: true },
      redis: { maxDeliveries: 120, readCount: 1 },
      postgresOwnGroup: true,
    });
    // MEM-V2-CIT-3b: the recordIndexed subscriber reads in a work-queue group of its own, started with the switch on.
    expect(citationConsumer.calledOnce).to.equal(true);
  });

  it('MEM-V2-CIT-3b: initializing again stops the recordIndexed subscriber the last start began, and quiesce stops the last', async () => {
    sinon.stub(KeyValueStoreService, 'getInstance').returns(fakeKv() as never);
    sinon.stub(composition, 'startSessionErasureServices').resolves();
    sinon.stub(messageBroker, 'createCitationVerifyMessageConsumer').throws(new Error('no broker here'));
    sinon.stub(citationTriggers.RecordIndexedSubscriber.prototype, 'startWithRetry').resolves();
    const stop = sinon.spy(citationTriggers.RecordIndexedSubscriber.prototype, 'stop');
    const started = citationTriggers.RecordIndexedSubscriber.prototype.startWithRetry as sinon.SinonStub;

    await EnterpriseSearchAgentContainer.initialize(cmConfig, appConfig);
    await EnterpriseSearchAgentContainer.initialize(cmConfig, appConfig);
    expect(started.callCount).to.equal(2);
    expect(stop.thisValues, 'the first subscriber is stopped').to.include(started.thisValues[0]);
    expect(stop.thisValues, 'the running one is kept').to.not.include(started.thisValues[1]);

    setInstance(undefined);
    await EnterpriseSearchAgentContainer.quiesce();
    expect(stop.thisValues).to.include(started.thisValues[1]);
  });

  it('MEM-V2-CIT-3b: switched off, no recordIndexed consumer starts and its group is dropped', async () => {
    (process.env as Record<string, string>)['AGENT_HARNESS_WORKER_ENABLED'] = 'false';
    sinon.stub(KeyValueStoreService, 'getInstance').returns(fakeKv() as never);
    sinon.stub(composition, 'startSessionErasureServices').resolves();
    const citationConsumer = sinon.stub(messageBroker, 'createCitationVerifyMessageConsumer');
    const drop = sinon.stub(citationTriggers, 'dropCitationVerifyGroup').resolves();

    await EnterpriseSearchAgentContainer.initialize(cmConfig, appConfig);

    expect(citationConsumer.called).to.equal(false);
    expect(drop.calledOnce).to.equal(true);
  });

  it('asks the guards bound when a change is sent who of the people it reached can read the chat', async () => {
    sinon.stub(KeyValueStoreService, 'getInstance').returns(fakeKv() as never);
    sinon.stub(composition, 'startSessionErasureServices').resolves();
    const container = await EnterpriseSearchAgentContainer.initialize(cmConfig, appConfig);
    try {
      const ann = '6b0e00000000000000000003';
      const bob = '6b0e00000000000000000004';
      const chat = { orgId: '6b0e00000000000000000001', conversationId: '6b0e00000000000000000005' };
      const readersAmong = sinon.stub().resolves([bob]);
      // A guard bound after start-up, as another policy rebinds it, is the one asked.
      container.rebind(CONVERSATION_TYPES.ConversationGuards).toConstantValue({ readersAmong } as never);
      expect(await chatReadersAmong(chat, [ann, bob])).to.deep.equal([bob]);
      expect(readersAmong.firstCall.args).to.deep.equal([chat, [ann, bob]]);
      // When that check fails after a share, the same guards say who the share alone admits.
      const admittedByShare = sinon.stub().returns([ann]);
      container.rebind(CONVERSATION_TYPES.ConversationGuards).toConstantValue({ readersAmong, admittedByShare } as never);
      const shared = { isArchived: false };
      expect(admittedWithoutCheck(shared, [ann, bob])).to.deep.equal([ann]);
      expect(admittedByShare.firstCall.args).to.deep.equal([shared, [ann, bob]]);
      // Guards that cannot say tell nobody.
      container.rebind(CONVERSATION_TYPES.ConversationGuards).toConstantValue({} as never);
      expect(admittedWithoutCheck(shared, [ann, bob])).to.deep.equal([]);
      expect(await chatReadersAmong(chat, [ann, bob])).to.deep.equal([]);
    } finally {
      useChatReaders(undefined);
    }
  });

  it('fails startup when the configuration store cannot be reached', async () => {
    const down = new Error('etcd down');
    sinon
      .stub(KeyValueStoreService, 'getInstance')
      .returns(fakeKv({ connect: sinon.stub().rejects(down) }) as never);
    let thrown: unknown;
    try {
      await EnterpriseSearchAgentContainer.initialize(cmConfig, appConfig);
    } catch (error) {
      thrown = error;
    }
    expect(thrown).to.equal(down);
    setInstance(undefined);
    expect(() => EnterpriseSearchAgentContainer.getInstance()).to.throw(
      'Service container not initialized',
    );
  });

  it('dispose stops the harness background services before disconnecting the store, and forgets the container', async () => {
    const order: string[] = [];
    const kv = fakeKv({
      disconnect: sinon.stub().callsFake(async () => {
        order.push('kv');
      }),
    });
    const container = new Container();
    container.bind('KeyValueStoreService').toConstantValue(kv);
    container.bind(composition.AGENT_HARNESS_ERASURE_WORKER).toConstantValue({
      stop: async () => {
        order.push('erasure');
      },
    });
    setInstance(container);

    await EnterpriseSearchAgentContainer.dispose();

    expect(order).to.deep.equal(['erasure', 'kv']);
    expect(() => EnterpriseSearchAgentContainer.getInstance()).to.throw(
      'Service container not initialized',
    );
  });

  it('dispose does not throw when stopping fails, and still forgets the container', async () => {
    const container = new Container();
    container.bind(composition.AGENT_HARNESS_ERASURE_WORKER).toConstantValue({
      stop: () => Promise.reject(new Error('lease store down')),
    });
    setInstance(container);
    await EnterpriseSearchAgentContainer.dispose();
    expect(() => EnterpriseSearchAgentContainer.getInstance()).to.throw();
  });
});

describe('EnterpriseSearchAgentContainer: live streams and erasure, with and without a Redis server', () => {
  const NOW = 1_900_000_000_000;
  const FAILURES = 6;
  const attempt = { orgId: 'org-1', runId: 'run-1' };
  const numbered = { runId: 'run-1', fence: 1, n: 1 };
  const chatFrame: LiveDelta = { ...numbered, modelAttempt: 1, kind: 'text_delta', data: { text: 'hello' } };
  const activityFrame: ActivityFrame = { ...numbered, modelAttempt: 0, kind: 'command_started', data: { commandId: 'c1' } };
  let env: NodeJS.ProcessEnv;

  beforeEach(() => {
    env = {
      ...process.env,
      SECRET_KEY: '82caea2952e4c88729a5665d901f67aaab60ec12d7e52de6be6a11ec2f23a1c2',
      REPLICA_SET_AVAILABLE: 'true',
      AGENT_HARNESS_RELAY_ENABLED: 'true',
      AGENT_HARNESS_WORKER_ENABLED: 'true',
    };
    delete env.REDIS_MODE;
    sinon.stub(process, 'env').value(env);
    redisProviders.resetRedisProviderRegistry();
  });

  afterEach(async () => {
    // As above: the recordIndexed subscriber initialize started would go on warning into later files' log assertions.
    setInstance(undefined);
    await EnterpriseSearchAgentContainer.quiesce();
    sinon.restore();
    redisProviders.resetRedisProviderRegistry();
  });

  /** What the container hands the harness, with the harness's infrastructure on and its services left stopped. */
  const wired = async () => {
    sinon.stub(KeyValueStoreService, 'getInstance').returns(fakeKv() as never);
    sinon.stub(composition, 'prepareAgentHarnessStore').resolves();
    sinon.stub(composition, 'prepareAgentHarnessAuthority').resolves();
    sinon.stub(composition, 'startAgentHarnessBackgroundServices');
    sinon.stub(composition, 'startSessionErasureServices').resolves();
    sinon.stub(composition, 'startScheduleServices').resolves();
    sinon.stub(controlPlaneEvents, 'controlPlaneEventBroker').returns(null as never);
    const bind = sinon.spy(composition, 'bindAgentHarness');
    await EnterpriseSearchAgentContainer.initialize(cmConfig, appConfig);
    return bind.firstCall.args[1];
  };

  const unreachableRedis = () => {
    const down = () => Promise.reject(new Error('connect ECONNREFUSED'));
    sinon.stub(redisProviders, 'getRedisProvider').returns({
      isCluster: false,
      keyNamespace: '',
      getClient: () => ({ del: down, scan: down }),
    } as never);
  };

  /** A job that failed at `live_bus` several times, and the worker over the wired live_bus step. */
  const stuckSessionJob = async (deps: Awaited<ReturnType<typeof wired>>) => {
    let now = NOW;
    const jobs = new InMemoryErasureJobStore(() => now);
    await jobs.enqueue({ orgId: 'org-1', sessionId: 'ses-1', reason: 'user_delete', by: 'p_owner' });
    let job = (await jobs.claimDue('before', 60_000))!;
    for (const next of ERASURE_STEPS.slice(1, ERASURE_STEPS.indexOf('live_bus') + 1)) {
      await jobs.advance(job, {}, next, 60_000);
      job = (await jobs.find('org-1', 'ses-1'))!;
    }
    for (let failure = 1; failure <= FAILURES; failure += 1) {
      await jobs.reschedule(job, now + erasureBackoffMs(failure), { errorType: 'Error' });
      now += erasureBackoffMs(failure);
      if (failure < FAILURES) job = (await jobs.claimDue('before', 60_000))!;
    }
    const ran: string[] = [];
    const liveBusStep = createErasureSteps({
      liveBus: deps.erasure!.liveBus,
      runs: { runsOf: () => Promise.resolve([{ runId: 'run-1', status: 'completed', revision: 1, harnessMajor: 2 }]) },
    } as never).find((eraser) => eraser.step === 'live_bus')!;
    const worker = new SessionErasureWorker({
      jobs,
      runner: new SessionErasureRunner({
        jobs,
        erasers: ERASURE_STEPS.map((step) => ({
          step,
          erase: (current, context) => {
            ran.push(step);
            return step === 'live_bus'
              ? liveBusStep.erase(current, context as never)
              : Promise.resolve({ kind: 'done' as const });
          },
        })),
        conversations: { state: () => Promise.resolve('deleted' as const) },
      }),
      lease: { tryAcquire: () => Promise.resolve(true), release: () => Promise.resolve() },
      holderId: 'after',
    });
    return { jobs, worker, ran, find: () => jobs.find('org-1', 'ses-1'), now: () => now };
  };

  /** An org's erasure job stopped at its Redis step, and the runner over the wired org Redis eraser. */
  const stuckOrgJob = (deps: Awaited<ReturnType<typeof wired>>) => {
    let stored: PrincipalErasureJob | null = {
      kind: 'org',
      orgId: 'org-1',
      userId: null,
      by: 'p_admin',
      step: 'redis',
      requestedAt: NOW,
      auditRetentionDays: 0,
      auditRemoveAfter: null,
      cursor: null,
      transfers: [],
      journaled: 0,
      counts: {},
      extension: null,
      failures: FAILURES,
      nextAttemptAt: NOW,
      lastErrorType: 'Error',
    };
    const org = { destroyDataKeys: sinon.stub().resolves(1), eraseAudit: sinon.stub().resolves(1) };
    const runner = new PrincipalErasureRunner({
      jobs: {
        due: () => Promise.resolve(stored === null ? [] : [stored]),
        writeProgress: (next: PrincipalErasureJob) => {
          stored = next;
          return Promise.resolve(true);
        },
        remove: () => {
          stored = null;
          return Promise.resolve();
        },
      } as never,
      orgSteps: new ImmediateOrgErasureSteps({ org, redis: deps.erasure!.orgRedis ?? null } as never),
      recorder: null,
      unsent: null,
      transaction: (work) => work(undefined),
    });
    return { runner, org, stored: () => stored };
  };

  for (const mode of ['postgres', 'inprocess']) {
    describe(`REDIS_MODE=${mode}`, () => {
      beforeEach(() => {
        env.REDIS_MODE = mode;
      });

      it('streams from memory what workers post, takes their posts and says so on a claim', async () => {
        const deps = await wired();
        expect(deps.liveBus).to.be.instanceOf(InMemoryLiveBus);
        expect(deps.activity!.bus).to.be.instanceOf(InMemoryLiveBus);
        expect(deps.wakeup).to.not.equal(null);
        const container = EnterpriseSearchAgentContainer.getInstance();
        expect(container.get(AGENT_HARNESS_LIVE_FRAMES)).to.equal(deps.liveFrames);
        expect(nodeCapabilitiesOf(container).features).to.include(LIVE_FRAMES_FEATURE);

        deps.liveFrames!.publish(attempt, { channel: 'live', frames: [chatFrame] });
        deps.liveFrames!.publish(attempt, { channel: 'activity', frames: [activityFrame] });
        expect((await deps.liveBus!.read('run-1')).deltas).to.deep.equal([chatFrame]);
        expect((await deps.activity!.bus!.read('run-1')).deltas).to.deep.equal([activityFrame]);
      });

      it('erasure clears the chat text and the command output held in memory, and asks no Redis', async () => {
        const deps = await wired();
        expect(deps.erasure!.orgRedis).to.equal(undefined);
        deps.liveFrames!.publish(attempt, { channel: 'live', frames: [chatFrame] });
        deps.liveFrames!.publish(attempt, { channel: 'activity', frames: [activityFrame] });
        const job = await stuckSessionJob(deps);
        expect(await job.worker.tick()).to.equal(1);
        expect(await job.find()).to.deep.include({ status: 'completed', counts: { liveStreams: 2 } });
        expect((await deps.liveBus!.read('run-1')).deltas).to.deep.equal([]);
        expect((await deps.activity!.bus!.read('run-1')).deltas).to.deep.equal([]);
      });

      it('a chat erasure that already failed several times at live_bus completes at its next attempt', async () => {
        const job = await stuckSessionJob(await wired());
        expect(await job.find()).to.include({ step: 'live_bus', status: 'pending', failures: FAILURES });
        expect(await job.worker.tick()).to.equal(1);
        expect(await job.find()).to.include({ step: null, status: 'completed', failures: 0 });
        expect(job.ran).to.deep.equal(ERASURE_STEPS.slice(ERASURE_STEPS.indexOf('live_bus')));
      });

      it('an organization erasure stopped at its Redis step runs to the end', async () => {
        const job = stuckOrgJob(await wired());
        expect(await job.runner.tick(NOW)).to.equal(
          ORG_ERASURE_STEPS.length - ORG_ERASURE_STEPS.indexOf('redis'),
        );
        expect(job.stored()).to.equal(null);
        expect(job.org.destroyDataKeys.calledOnceWith('org-1')).to.equal(true);
        expect(job.org.eraseAudit.calledOnceWith('org-1')).to.equal(true);
      });
    });
  }

  it('with a Redis configured, streams read Redis, and no worker posts its frames here', async () => {
    unreachableRedis();
    const deps = await wired();
    expect(deps.liveBus).to.be.instanceOf(RedisLiveBus);
    expect(deps.activity!.bus).to.be.instanceOf(RedisLiveBus);
    expect(deps.liveFrames).to.equal(null);
    const container = EnterpriseSearchAgentContainer.getInstance();
    expect(container.isBound(AGENT_HARNESS_LIVE_FRAMES)).to.equal(false);
    expect(nodeCapabilitiesOf(container).features).to.not.include(LIVE_FRAMES_FEATURE);
  });

  it('a configured Redis that cannot be reached keeps the chat erasure at live_bus, to be retried', async () => {
    unreachableRedis();
    const job = await stuckSessionJob(await wired());
    expect(await job.worker.tick()).to.equal(1);
    expect(await job.find()).to.include({
      step: 'live_bus',
      status: 'pending',
      failures: FAILURES + 1,
      nextAttemptAt: job.now() + ERASURE_BACKOFF_MAX_MS,
    });
    expect(job.ran).to.deep.equal(['live_bus']);
  });

  it('a configured Redis that cannot be reached keeps the organization erasure at its Redis step, to be retried', async () => {
    unreachableRedis();
    const job = stuckOrgJob(await wired());
    expect(await job.runner.tick(NOW)).to.equal(0);
    expect(job.stored()).to.include({ step: 'redis', failures: FAILURES + 1 });
    expect(job.org.destroyDataKeys.called).to.equal(false);
  });
});
