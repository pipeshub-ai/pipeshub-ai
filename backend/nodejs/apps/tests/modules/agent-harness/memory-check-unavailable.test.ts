/**
 * One fail-closed rule for memory: when the org's memory policy or the person's memory switch cannot be read, memory
 * is unavailable for the run. Recall and search answer unavailable (the worker injects nothing and its tool says the
 * check could not run), a proposal is kept pending, and settlement moves nothing until the read works again, when it
 * settles by the real policy. Never "off" and never "always review".
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { InMemoryCodingEnginePreferences } from '../../../src/modules/agent-harness/adapters/in-memory-coding-engine-preferences';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import { MemoryService } from '../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import { MemoryCheckUnavailableError } from '../../../src/modules/agent-harness/domain/errors';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import {
  MemoryEntry,
  MemoryPin,
  MemoryPolicy,
  unavailableMemoryPins,
} from '../../../src/modules/agent-harness/domain/memory';
import { admissionRequirements, GUARDED_WORKER_FEATURES } from '../../../src/modules/agent-harness/domain/worker-compat';
import { resolveRunSpec } from '../../../src/modules/agent-harness/domain/run-spec';
import { capabilitySnapshot, LEAST_CAPABILITIES } from '../../../src/modules/agent-harness/domain/capabilities';

/** A queued run, as the claim pins its spec from it. */
const specRun = (features: string[]): HarnessRun =>
  ({
    runId: 'run-1', orgId: 'org-1', sessionId: 'ses-1', actorId: 'user-1', userMessageKey: 'm-1',
    idempotencyKey: 'k-1', payloadHash: 'h', harnessMajor: 2, profile: 'dispatched', status: 'queued',
    outcome: null, revision: 0, fence: 0, attemptId: null, workerId: null, leaseExpiresAt: null,
    absoluteDeadlineAt: Date.UTC(2026, 10, 11, 12), checkpoint: null,
    input: { query: 'q', recordIds: [], filters: {}, attachments: [], model: { chatMode: 'quick' } },
    createdAt: Date.UTC(2026, 10, 11, 11), updatedAt: Date.UTC(2026, 10, 11, 11),
    requires: { foldVersion: 1, features: features as never },
  }) as HarnessRun;
import { MemoryStep } from '../../../src/modules/agent-harness/application/admission/policy-steps';
import type { PolicyContext } from '../../../src/modules/agent-harness/application/admission/context';
import { ExecutionStore } from '../../../src/modules/agent-harness/ports/execution-store';
import { AgentHarnessMemoryController } from '../../../src/modules/agent-harness/transport/memory-controller';
import { BaseError } from '../../../src/libs/errors/base.error';
import { memoryFixture } from './support/memory-store-contract';

const ORG = 'org-fc';
const RUN = { orgId: ORG, runId: 'run-1', actorId: 'alice', sessionId: 'ses-1', agentKey: 'agent-1' } as HarnessRun;
const CLEAN = { complete: true, sources: [], integrity: 'first_party' as const };

type Logged = { level: string; event: string; meta: Record<string, unknown> };
type Broken = 'policy' | 'switch';

describe('memory fails closed: an unreadable policy or switch makes memory unavailable for the run', () => {
  let store: InMemoryMemoryStore;
  let choices: InMemoryCodingEnginePreferences;
  let broken: Broken | null;
  let logged: Logged[];
  let kept: MemoryEntry;
  let service: MemoryService;
  let now: number;
  let subjectPin: MemoryPin;
  const policy: MemoryPolicy = { mode: 'agent', review: 'auto' };

  const record =
    (level: string) =>
    (event: string, meta: Record<string, unknown> = {}): void =>
      void logged.push({ level, event, meta });
  const logger: HarnessLogger = { debug: record('debug'), info: record('info'), warn: record('warn'), error: record('error') };

  const failure = async (work: Promise<unknown>): Promise<unknown> => {
    try {
      await work;
    } catch (error) {
      return error;
    }
    return expect.fail('expected memory to be unavailable');
  };

  const pendingOf = async (runId: string) => ({
    user: await store.propose(memoryFixture({ orgId: ORG, ownerId: 'alice', runId, status: 'pending', label: null })),
    agent: await store.propose(
      memoryFixture({ orgId: ORG, ownerId: 'alice', runId, scope: 'agent', agentKey: 'agent-1', status: 'pending', label: null }),
    ),
  });
  const statusOf = async (entry: { memory: MemoryEntry }) => (await store.get(ORG, entry.memory.memoryId))?.status ?? 'gone';

  beforeEach(async () => {
    store = new InMemoryMemoryStore();
    choices = new InMemoryCodingEnginePreferences();
    broken = null;
    logged = [];
    now = 5_000;
    kept = memoryFixture({ orgId: ORG, ownerId: 'alice', status: 'accepted', label: CLEAN });
    await store.propose(kept);
    subjectPin = { recalled: [kept.memoryId], writeScopes: ['user', 'session', 'agent'] };
    const subject = () =>
      ({
        run: RUN,
        agentDefinition: null,
        via: 'session',
        pinned: { spec: { extensions: { 'x.pipeshub': { memory: subjectPin } } } },
      }) as unknown as Awaited<ReturnType<ExecutionStore['readClaimSubject']>>;
    const readOff = choices.memoryOff.bind(choices);
    service = new MemoryService({
      chats: { readByOthers: async () => false },
      store,
      settings: {
        read: async () => {
          if (broken === 'policy') throw new Error('kv down');
          return policy;
        },
      },
      access: new SharedCitationService(new InMemoryRecordReadAccess(), logger),
      runs: {
        readClaimSubject: async () => subject(),
        readEnding: async (_orgId: string, runId: string) => ({ run: { ...RUN, runId }, label: CLEAN }),
      },
      choices: Object.assign(Object.create(choices) as InMemoryCodingEnginePreferences, {
        memoryOff: async (orgId: string, userId: string) => {
          if (broken === 'switch') throw new Error('store down');
          return readOff(orgId, userId);
        },
      }),
      // Never reached here: forgetting reads the policy and the switch before its journal.
      journal: {} as never,
      logger,
      now: () => now,
    });
  });

  for (const what of ['policy', 'switch'] as const) {
    describe(`the ${what} cannot be read`, () => {
      beforeEach(() => {
        broken = what;
      });

      it('recall answers unavailable, not an empty pin: nothing is served', async () => {
        expect(await failure(service.recallForRun(ORG, RUN.runId))).to.be.instanceOf(MemoryCheckUnavailableError);
        broken = null;
        expect((await service.recallForRun(ORG, RUN.runId)).map((m) => m.memoryId)).to.deep.equal([kept.memoryId]);
      });

      it('search answers unavailable, not "nothing found"', async () => {
        expect(await failure(service.searchForRun(ORG, RUN.runId, kept.content))).to.be.instanceOf(
          MemoryCheckUnavailableError,
        );
      });

      it('settlement moves nothing: none accepted, none sent to review, none discarded; it settles by the real policy once readable', async () => {
        const run2 = await pendingOf('run-2');
        expect(await failure(service.settleRun({ ...RUN, runId: 'run-2' }, CLEAN))).to.be.instanceOf(
          MemoryCheckUnavailableError,
        );
        expect([await statusOf(run2.user), await statusOf(run2.agent)]).to.deep.equal(['pending', 'pending']);
        broken = null;
        await service.settleRun({ ...RUN, runId: 'run-2' }, CLEAN);
        // agent mode, review auto: a person's memory after a clean turn is kept; an agent's waits for review.
        expect([await statusOf(run2.user), await statusOf(run2.agent)]).to.deep.equal(['accepted', 'proposed']);
      });

      it("the sweep leaves them pending and says so; a later sweep settles them", async () => {
        const run3 = await pendingOf('run-3');
        now = 1_000_000;
        expect(await service.settleDue(10)).to.equal(0);
        expect(await statusOf(run3.user)).to.equal('pending');
        expect(logged.filter((l) => l.event === 'memory.settle_deferred').map((l) => [l.meta['runs'], l.meta['choice']])).to.deep.equal([
          [1, 'left_pending'],
        ]);
        broken = null;
        expect(await service.settleDue(10), 'still backing off').to.equal(0);
        now += 3 * 60_000;
        expect(await service.settleDue(10)).to.equal(1);
        expect(await statusOf(run3.user)).to.equal('accepted');
      });

      it('admission grants nothing: the policy step admits the run without memory', async () => {
        expect(await failure(service.admission({ orgId: ORG, actorId: 'alice' }))).to.be.instanceOf(MemoryCheckUnavailableError);
      });

      it('a forget asks for a check that cannot run: unavailable, not refused', async () => {
        expect(await failure(service.forgettableForRun(ORG, RUN.runId, kept.memoryId))).to.be.instanceOf(
          MemoryCheckUnavailableError,
        );
      });

      it('the service logs nothing itself: the error is logged once, where it is handled', async () => {
        await failure(service.recallForRun(ORG, RUN.runId));
        await failure(service.admission({ orgId: ORG, actorId: 'alice' }));
        expect(logged.filter((l) => l.level === 'warn' || l.level === 'error')).to.deep.equal([]);
      });

      it('a run admitted now is pinned "unavailable", told so, and logged once as unavailable, never as off', async () => {
        const step = new MemoryStep(service, logger);
        const context = { request: { orgId: ORG, actorId: 'alice', sessionId: 'ses-1', input: { query: 'q' } } } as unknown as PolicyContext;
        await step.run(context);
        expect(context.memory).to.deep.equal(unavailableMemoryPins());
        expect(context.notices).to.deep.equal(['memory_unavailable']);
        expect(logged.map((l) => [l.event, l.meta['choice'], l.meta['errorType']])).to.deep.equal([
          ['memory.recall_failed', 'memory_unavailable', 'Error'],
        ]);
      });
    });
  }

  describe('a run admitted while memory could not be checked (its pin says `unavailable`)', () => {
    beforeEach(() => {
      subjectPin = { recalled: [], writeScopes: [], unavailable: true };
    });

    it('recall and search stay unavailable for the whole run, even once the policy reads again', async () => {
      expect(await failure(service.recallForRun(ORG, RUN.runId))).to.be.instanceOf(MemoryCheckUnavailableError);
      expect(await failure(service.searchForRun(ORG, RUN.runId, kept.content))).to.be.instanceOf(MemoryCheckUnavailableError);
    });

    it('it may not write: nothing is kept that its admission could not check', async () => {
      const refused = await failure(service.propose(ORG, RUN.runId, { content: 'Prefers tea.', kind: 'preference', scope: 'user' }));
      expect(refused).to.have.property('code', 'MEMORY_WRITE_NOT_GRANTED');
    });

    it('a run no capable worker took in time is relaxed off memory_unavailable (guarded) and claimed with no pin: memory fully off', () => {
      expect(GUARDED_WORKER_FEATURES).to.include('memory_unavailable');
      const spec = (features: string[]) =>
        resolveRunSpec(
          { run: specRun(features), agentDefinition: null, via: 'session', memory: subjectPin },
          capabilitySnapshot({ ...LEAST_CAPABILITIES, 'journal.durable': true }, 1),
        ).extensions?.['x.pipeshub'] as { memory?: unknown } | undefined;
      expect(spec(['governed_memory', 'memory_unavailable'])?.memory).to.deep.equal(subjectPin);
      expect(spec(['governed_memory'])).to.not.have.property('memory');
    });

    it('the worker must say so: the run requires memory_unavailable besides governed_memory', () => {
      const requires = admissionRequirements({ input: undefined } as unknown as HarnessRun, [], 'loop', null, subjectPin);
      expect(requires.features).to.include.members(['governed_memory', 'memory_unavailable']);
    });
  });

  describe('the sweep shares its batch between orgs', () => {
    const MIN = 60_000;
    const silent: HarnessLogger = { debug: () => undefined, info: () => undefined, warn: () => undefined, error: () => undefined };
    const sweeper = (bad: { orgs?: Set<string>; people?: Set<string>; running?: Set<string> }, log: HarnessLogger = silent) =>
      new MemoryService({
        chats: { readByOthers: async () => false },
        store,
        settings: {
          read: async (orgId: string) => {
            if (bad.orgs?.has(orgId)) throw new Error('decrypt failed');
            return policy;
          },
        },
        access: new SharedCitationService(new InMemoryRecordReadAccess(), silent),
        runs: {
          readClaimSubject: async () => null,
          // The run's person is the part of its id before the colon.
          // A running person's run has not ended: it stays due, tick after tick.
          readEnding: async (orgId: string, runId: string) =>
            bad.running?.has(runId.split(':')[0] ?? '') === true
              ? null
              : { run: { ...RUN, orgId, runId, actorId: runId.split(':')[0] } as HarnessRun, label: CLEAN },
        },
        choices: Object.assign(Object.create(choices) as InMemoryCodingEnginePreferences, {
          memoryOff: async (orgId: string, userId: string) => {
            if (bad.people?.has(userId)) throw new Error('cast failed');
            return choices.memoryOff(orgId, userId);
          },
        }),
        logger: log,
        now: () => now,
        random: () => 0,
      });
    let seq = 0;
    const stuck = async (orgId: string, person: string, runs: number): Promise<MemoryEntry[]> => {
      const made: MemoryEntry[] = [];
      for (let i = 0; i < runs; i += 1) {
        seq += 1;
        made.push(
          (
            await store.propose(
              memoryFixture({ orgId, ownerId: person, runId: `${person}:r${String(seq)}`, status: 'pending', label: null, createdAt: seq }),
            )
          ).memory,
        );
      }
      return made;
    };
    const statusIn = async (entry: MemoryEntry) => (await store.get(entry.orgId, entry.memoryId))?.status ?? 'gone';
    beforeEach(() => {
      seq = 0;
      now = 10 * MIN;
    });

    it("one org's unreadable policy does not stop another org settling, however many runs it has stuck", async () => {
      await stuck('org-bad', 'bob', 120);
      const [good] = await stuck('org-good', 'alice', 1);
      expect(await sweeper({ orgs: new Set(['org-bad']) }).settleDue(100)).to.equal(1);
      expect(await statusIn(good!)).to.equal('accepted');
    });

    it('200 unreadable orgs with 20 stuck runs each: a healthy org newer than all of them settles within 2 ticks', async () => {
      for (let o = 0; o < 200; o += 1) await stuck(`bad${String(o)}`, 'bob', 20);
      const [good] = await stuck('good', 'alice', 1);
      const service = sweeper({ orgs: new Set(Array.from({ length: 200 }, (_, o) => `bad${String(o)}`)) });
      let ticks = 0;
      while ((await statusIn(good!)) === 'pending' && ticks < 10) {
        now += MIN;
        await service.settleDue(100);
        ticks += 1;
      }
      expect(ticks).to.be.at.most(2);
    });

    it('an unreadable org gets one warning per tick, is left alone through its back-off (doubling, capped), and settles once it reads', async () => {
      await stuck('org-bad', 'bob', 30);
      const warned: Logged[] = [];
      const log: HarnessLogger = { ...silent, warn: (event, meta = {}) => void warned.push({ level: 'warn', event, meta }) };
      const bad = new Set(['org-bad']);
      const service = sweeper({ orgs: bad }, log);
      await service.settleDue(100);
      expect(warned.map((w) => [w.event, w.meta['runs'], w.meta['backoffMs']])).to.deep.equal([['memory.settle_deferred', 1, 2 * MIN]]);
      expect(warned.filter((w) => w.event === 'memory.settle_failed')).to.deep.equal([]);
      now += MIN;
      await service.settleDue(100);
      expect(warned, 'still backing off: not even read').to.have.length(1);
      now += MIN;
      await service.settleDue(100);
      now += 4 * MIN;
      await service.settleDue(100);
      expect(warned.map((w) => w.meta['backoffMs'])).to.deep.equal([2 * MIN, 4 * MIN, 4 * MIN]);
      bad.clear();
      now += 4 * MIN;
      expect(await service.settleDue(100)).to.equal(30);
    });

    it('the back-off is jittered: orgs that failed together do not come back together', async () => {
      await stuck('org-bad', 'bob', 1);
      const warned: Logged[] = [];
      const service = new MemoryService({
        chats: { readByOthers: async () => false },
        store,
        settings: { read: async () => { throw new Error('kv down'); } },
        access: new SharedCitationService(new InMemoryRecordReadAccess(), silent),
        runs: { readClaimSubject: async () => null, readEnding: async (orgId: string, runId: string) => ({ run: { ...RUN, orgId, runId } as HarnessRun, label: CLEAN }) },
        logger: { ...silent, warn: (event, meta = {}) => void warned.push({ level: 'warn', event, meta }) },
        now: () => now,
        random: () => 0.5,
      });
      await service.settleDue(100);
      expect(warned[0]?.meta['backoffMs']).to.equal(2 * MIN * 1.1);
    });

    it('an org that recovers after a 60-minute outage settles its backlog within 5 minutes', async () => {
      const bad = new Set(['org']);
      const service = sweeper({ orgs: bad });
      const [first] = await stuck('org', 'bob', 5);
      const start = now;
      while (now - start < 60 * MIN) {
        now += MIN;
        await service.settleDue(100);
      }
      bad.clear();
      const recovered = now;
      while ((await statusIn(first!)) === 'pending' && now - recovered < 60 * MIN) {
        now += MIN;
        await service.settleDue(100);
      }
      expect((now - recovered) / MIN).to.be.at.most(5);
    });

    it("one person's unreadable switch backs off that person only: the rest of their org settles", async () => {
      const carols = await stuck('org', 'carol', 10);
      const [bobs] = await stuck('org', 'bob', 1);
      const warned: Logged[] = [];
      const log: HarnessLogger = { ...silent, warn: (event, meta = {}) => void warned.push({ level: 'warn', event, meta }) };
      now += MIN;
      expect(await sweeper({ people: new Set(['carol']) }, log).settleDue(100)).to.equal(1);
      expect(await statusIn(bobs!)).to.equal('accepted');
      expect(await statusIn(carols[0]!)).to.equal('pending');
      // Her switch is read once: her other runs are left out of the batch as soon as she is deferred.
      expect(warned.map((w) => [w.meta['orgId'], w.meta['actorId'], w.meta['runs']])).to.deep.equal([['org', 'carol', 1]]);
    });

    it("one person's unreadable switch does not hold their org's slots while many orgs stay due: the rest of that org settles within 2 ticks", async () => {
      // 60 other orgs each with a run still going (due every tick): each pass takes only a run or two of any one org.
      for (let o = 0; o < 60; o += 1) await stuck(`other${String(o)}`, 'runner', 1);
      await stuck('org', 'carol', 30);
      const [bobs] = await stuck('org', 'bob', 1);
      const service = sweeper({ people: new Set(['carol']), running: new Set(['runner']) });
      let ticks = 0;
      while ((await statusIn(bobs!)) === 'pending' && ticks < 20) {
        now += MIN;
        await service.settleDue(100);
        ticks += 1;
      }
      expect(ticks).to.be.at.most(2);
    });

    it('an org with many ended runs gets the rest of the batch once the other orgs have nothing more to give', async () => {
      // 60 orgs with one run still going each (they take an attempt and give nothing more), then one org with 100 ended.
      for (let o = 0; o < 60; o += 1) await stuck(`other${String(o)}`, 'runner', 1);
      await stuck('busy', 'ann', 100);
      now += MIN;
      expect(await sweeper({ running: new Set(['runner']) }).settleDue(100)).to.equal(40);
    });

    it('orgs are served in turn, and a batch fills with every org that fits', async () => {
      await stuck('org-a', 'ann', 50);
      await stuck('org-b', 'ben', 50);
      const settledOrgs: string[] = [];
      const { update, updateCorrection } = store;
      store.update = async (...args) => {
        settledOrgs.push(args[0]);
        return update.apply(store, args);
      };
      // A repeat retires the older one in the same write.
      store.updateCorrection = async (...args) => {
        settledOrgs.push(args[0]);
        return updateCorrection.apply(store, args);
      };
      expect(await sweeper({}).settleDue(10)).to.equal(10);
      expect(settledOrgs.slice(0, 4)).to.deep.equal(['org-a', 'org-b', 'org-a', 'org-b']);
      expect(settledOrgs.filter((org) => org === 'org-a')).to.have.length(5);
    });
  });

  it('a switch that cannot be read keeps a proposal pending, for settlement to decide once it can be read', async () => {
    broken = 'switch';
    const proposed = await service.propose(ORG, RUN.runId, { content: 'Prefers metric units.', kind: 'preference', scope: 'user' });
    expect(proposed).to.deep.include({ status: 'pending', created: true });
    await choices.writeMemoryOff(ORG, 'alice', true);
    broken = null;
    await service.settleRun(RUN, CLEAN);
    // The person had switched memory off: settled against the switch as it reads now, the proposal is discarded.
    expect(await store.get(ORG, proposed.memoryId)).to.equal(null);
  });

  it("the person's own switch on their Memories page: an outage is an error, not \"off\"", async () => {
    broken = 'switch';
    expect(await failure(service.ownChoice({ orgId: ORG, userId: 'alice', authorization: 'Bearer alice' }))).to.be.instanceOf(
      MemoryCheckUnavailableError,
    );
  });

  describe('the worker routes', () => {
    const claims = { orgId: ORG, runId: RUN.runId, attemptId: 'a-1', fence: 1 };
    const request = (query: Record<string, unknown>) =>
      ({ params: { runId: RUN.runId }, query, body: {}, method: 'GET', baseUrl: '/internal', path: '/memories', harnessAttempt: claims }) as never;

    for (const route of ['recall', 'search'] as const) {
      it(`${route}: an unreadable policy answers 503, which the worker reads as memory unavailable`, async () => {
        broken = 'policy';
        const controller = new AgentHarnessMemoryController(
          service,
          { authorizeAttempt: async () => undefined } as never,
          logger,
        );
        const next = sinon.spy();
        const res = { status: sinon.stub().returnsThis(), json: sinon.spy() };
        await controller[route](request({ attemptId: 'a-1', fence: '1', ...(route === 'search' ? { q: 'units' } : {}) }), res as never, next);
        expect(res.json.called).to.equal(false);
        const error = next.firstCall.args[0] as BaseError;
        expect(error.statusCode).to.equal(503);
        expect(error.code).to.equal('HTTP_SERVICE_UNAVAILABLE');
      });
    }
  });
});
