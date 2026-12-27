/**
 * Memory v2 F (`HARNESS_MEMORY_STANDING`): nothing a run proposes is pushed into a later run before its person has
 * seen it. Settlement holds every run's proposal for review; a memory whose owner's correction waits is no longer
 * served; a held, unauthorised or erased memory is never given; an outage never reads as "nothing to hold".
 */
import { expect } from 'chai';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import {
  MemoryService,
  type MemoryServiceOptions,
} from '../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import type { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import {
  MAX_MEMORY_LIST,
  type MemoryEntry,
  type MemoryPolicy,
} from '../../../src/modules/agent-harness/domain/memory';
import type { ExecutionStore } from '../../../src/modules/agent-harness/ports/execution-store';
import type { TurnLabel } from '../../../src/modules/agent-harness/domain/turn-labels';
import { memoryFixture } from './support/memory-store-contract';

const ORG = 'org-standing';
const RUN = {
  orgId: ORG,
  runId: 'run-f',
  actorId: 'alice',
  sessionId: 'ses-f',
} as HarnessRun;
const CLEAN: TurnLabel = {
  complete: true,
  sources: [],
  integrity: 'first_party',
};

describe('memory v2 F: the standing layer is shown to its person first', () => {
  let store: InMemoryMemoryStore;
  let records: InMemoryRecordReadAccess;
  let policy: MemoryPolicy;

  const serviceWith = (
    holdForPerson: boolean,
    overrides: Partial<MemoryServiceOptions> = {},
  ): MemoryService =>
    new MemoryService({
      chats: { readByOthers: async () => false },
      store,
      settings: { read: async () => policy },
      access: new SharedCitationService(records),
      runs: {
        readClaimSubject: async () => null,
        readEnding: async () => null,
      },
      journal: { runEvents: async () => [], unnamedReads: async () => false },
      holdForPerson,
      now: () => 9_000,
      ...overrides,
    });

  const seed = async (
    overrides: Partial<MemoryEntry>,
  ): Promise<MemoryEntry> => {
    const entry = memoryFixture({
      orgId: ORG,
      ownerId: 'alice',
      sessionId: RUN.sessionId,
      ...overrides,
    });
    await store.propose(entry);
    return entry;
  };
  const pending = (overrides: Partial<MemoryEntry> = {}) =>
    seed({ runId: RUN.runId, status: 'pending', label: null, ...overrides });
  const given = async (service: MemoryService): Promise<string[]> =>
    (
      await service.admission({
        orgId: ORG,
        actorId: 'alice',
        authorization: 'Bearer alice',
        sessionId: RUN.sessionId,
      })
    )?.recalled.map((m) => m.memoryId) ?? [];
  const statusOf = async (memoryId: string) =>
    (await store.get(ORG, memoryId))?.status;

  beforeEach(() => {
    store = new InMemoryMemoryStore();
    records = new InMemoryRecordReadAccess();
    policy = { mode: 'user', review: 'auto' };
  });

  it('a directive and a fact a first-party turn proposed wait for the person; without the switch they are kept as before', async () => {
    const directive = await pending({ kind: 'preference' });
    const fact = await pending({ kind: 'fact', content: 'Works on billing.' });
    const held = serviceWith(true);
    await held.settleRun(RUN, CLEAN);
    expect(await statusOf(directive.memoryId)).to.equal('proposed');
    expect(await statusOf(fact.memoryId)).to.equal('proposed');
    // The answer's chip says "waiting for your review" for both.
    expect(await held.savedInTurn(RUN)).to.deep.equal({
      saved: 0,
      waiting: 2,
      settling: 0,
    });

    const before = await pending({
      runId: 'run-off',
      content: 'Prefers tables.',
    });
    await serviceWith(false).settleRun({ ...RUN, runId: 'run-off' }, CLEAN);
    expect(await statusOf(before.memoryId)).to.equal('accepted');
  });

  it('a held directive is never given to a run; once the person accepts it, it is', async () => {
    const service = serviceWith(true);
    const directive = await pending();
    await service.settleRun(RUN, CLEAN);
    expect(await given(service)).to.deep.equal([]);
    await service.reviewOwn(
      { orgId: ORG, userId: 'alice', authorization: 'Bearer alice' },
      directive.memoryId,
      'accepted',
    );
    expect(await given(service)).to.deep.equal([directive.memoryId]);
  });

  it("nothing unauthorised is served: another person's directive, one drawn from a record the person cannot read, a pending one", async () => {
    const service = serviceWith(true);
    const own = await seed({ content: 'Prefers short answers.' });
    await seed({ ownerId: 'bob', content: 'Prefers French.' });
    await seed({
      content: 'Prefers the format in the policy doc.',
      label: {
        complete: true,
        sources: [{ kind: 'indexed', recordId: 'r-secret' }],
      },
    });
    await seed({ status: 'pending', label: null, content: 'Prefers emoji.' });
    expect(await given(service)).to.deep.equal([own.memoryId]);
  });

  it('a directive whose correction from its owner waits is withdrawn until the person decides; rejecting it brings it back', async () => {
    const service = serviceWith(true);
    const old = await seed({ content: 'Always answer in French.' });
    const correction = await pending({
      content: 'Answer in English.',
      replaces: old.memoryId,
    });
    await service.settleRun(RUN, CLEAN);
    expect(await statusOf(correction.memoryId)).to.equal('proposed');
    expect(await given(service)).to.deep.equal([]);
    // Without the switch the old one is still served while a correction waits (it would be kept at once anyway).
    expect(await given(serviceWith(false))).to.deep.equal([old.memoryId]);
    await service.reviewOwn(
      { orgId: ORG, userId: 'alice', authorization: 'Bearer alice' },
      correction.memoryId,
      'rejected',
    );
    expect(await given(service)).to.deep.equal([old.memoryId]);
  });

  it('an agent memory is still served while an agent-scoped correction waits: no one is asked about it yet', async () => {
    // Withdrawal follows the reviewer. Nothing reviews an agent-scoped proposal, so a waiting one hiding shared memory
    // would let any run of the agent hide it from everyone, for good (PR #9153 review).
    policy = { mode: 'agent', review: 'auto' };
    const service = serviceWith(true);
    const shared = await seed({
      scope: 'agent',
      agentKey: 'helper',
      content: 'Answers go to the support queue.',
    });
    await seed({
      runId: 'run-other',
      scope: 'agent',
      agentKey: 'helper',
      status: 'proposed',
      content: 'Answers go to the billing queue.',
      replaces: shared.memoryId,
    });
    const admitted = await service.admission({
      orgId: ORG,
      actorId: 'alice',
      authorization: 'Bearer alice',
      sessionId: RUN.sessionId,
      agentKey: 'helper',
    });
    expect(admitted?.recalled.map((m) => m.memoryId)).to.deep.equal([
      shared.memoryId,
    ]);
  });

  it('a run that pinned a memory before its correction was proposed is no longer served it', async () => {
    const old = await seed({ content: 'Always answer in French.' });
    const subject = {
      run: RUN,
      agentDefinition: null,
      via: 'session',
      pinned: {
        spec: {
          extensions: {
            'x.pipeshub': {
              memory: { recalled: [old.memoryId], writeScopes: ['user'] },
            },
          },
        },
      },
    } as unknown as Awaited<ReturnType<ExecutionStore['readClaimSubject']>>;
    const runs = {
      readClaimSubject: async () => subject,
      readEnding: async () => null,
    };
    const service = serviceWith(true, { runs });
    const served = async (s: MemoryService) =>
      (await s.recallForRun(ORG, RUN.runId)).map((m) => m.memoryId);
    expect(await served(service)).to.deep.equal([old.memoryId]);
    await seed({
      runId: 'run-other',
      status: 'proposed',
      content: 'Answer in English.',
      replaces: old.memoryId,
    });
    expect(await served(service)).to.deep.equal([]);
    expect(await served(serviceWith(false, { runs }))).to.deep.equal([
      old.memoryId,
    ]);
  });

  it('a waiting correction withdraws the successor once another correction of the same version is accepted, its card refreshed or not', async () => {
    const service = serviceWith(true);
    const alice = {
      orgId: ORG,
      userId: 'alice',
      authorization: 'Bearer alice',
    };
    const old = await seed({ content: 'Always answer in French.' });
    const first = await pending({
      content: 'Answer in English.',
      replaces: old.memoryId,
    });
    const second = await pending({
      content: 'Answer in German.',
      replaces: old.memoryId,
    });
    await service.settleRun(RUN, CLEAN);
    await service.reviewOwn(alice, first.memoryId, 'accepted');
    expect(await statusOf(first.memoryId)).to.equal('accepted');
    // The second still waits and now corrects the first: that one is not pushed meanwhile.
    expect(await given(service)).to.deep.equal([]);
    let changed = false;
    try {
      await service.reviewOwn(alice, second.memoryId, 'accepted');
    } catch {
      changed = true;
    }
    expect(changed).to.equal(true);
    expect((await store.get(ORG, second.memoryId))?.currentHead).to.equal(
      first.memoryId,
    );
    expect(await given(service)).to.deep.equal([]);
    await service.reviewOwn(alice, second.memoryId, 'rejected');
    expect(await given(service)).to.deep.equal([first.memoryId]);
  });

  it('a waiting correction whose version walk runs out serves nothing on a guess', async () => {
    const chain = async (length: number): Promise<MemoryEntry[]> => {
      const ids = Array.from({ length }, (_, i) => `v${length}-${i}`);
      const versions: MemoryEntry[] = [];
      for (const [i, memoryId] of ids.entries()) {
        versions.push(
          await seed({
            memoryId,
            content: `Answer in language ${length}-${i}.`,
            supersededBy: ids[i + 1] ?? null,
          }),
        );
      }
      await seed({
        status: 'proposed',
        content: `Answer in Hindi ${length}.`,
        replaces: ids[0],
      });
      return versions;
    };
    const service = serviceWith(true);
    // Twenty versions: the walk reaches the current one and withdraws it.
    await chain(20);
    expect(await given(service)).to.deep.equal([]);
    store = new InMemoryMemoryStore();
    const longer = serviceWith(true);
    const versions = await chain(22);
    expect(versions.at(-1)?.supersededBy ?? null).to.equal(null);
    // Admission reads the failed check as nothing to recall; the current version is never served beside the correction.
    expect(await given(longer)).to.deep.equal([]);
  });

  it("the after-turn pass's read keeps a withdrawn memory and never needs the withdrawal scan; the serving read fails on it", async () => {
    const old = await seed({ content: 'Always answer in French.' });
    await seed({
      runId: 'run-other',
      status: 'proposed',
      content: 'Answer in English.',
      replaces: old.memoryId,
    });
    const subject = {
      run: RUN,
      agentDefinition: null,
      via: 'session',
      pinned: {
        spec: {
          extensions: {
            'x.pipeshub': {
              memory: { recalled: [old.memoryId], writeScopes: ['user'] },
            },
          },
        },
      },
    } as unknown as Awaited<ReturnType<ExecutionStore['readClaimSubject']>>;
    const scanDown = Object.assign(Object.create(store) as InMemoryMemoryStore, {
      list: async (
        orgId: string,
        filter: Parameters<InMemoryMemoryStore['list']>[1],
      ) => {
        if (filter.statuses?.includes('proposed') === true) {
          throw new Error('store down');
        }
        return store.list(orgId, filter);
      },
    });
    const service = serviceWith(true, {
      store: scanDown,
      runs: { readClaimSubject: async () => subject, readEnding: async () => null },
    });
    expect(
      (await service.recallForRun(ORG, RUN.runId, { known: true })).map(
        (m) => m.memoryId,
      ),
    ).to.deep.equal([old.memoryId]);
    let failed = false;
    try {
      await service.recallForRun(ORG, RUN.runId);
    } catch {
      failed = true;
    }
    expect(failed).to.equal(true);
  });

  it('the after-turn pass knows a memory its waiting correction withdrew at admission, so it is not proposed again', async () => {
    const old = await seed({ content: 'Always answer in French.' });
    await seed({
      runId: 'run-other',
      status: 'proposed',
      content: 'Answer in English.',
      replaces: old.memoryId,
    });
    // Admitted after the correction was proposed: the withdrawn memory was never pinned.
    const subject = {
      run: RUN,
      agentDefinition: null,
      via: 'session',
      pinned: {
        spec: {
          extensions: {
            'x.pipeshub': { memory: { recalled: [], writeScopes: ['user'] } },
          },
        },
      },
    } as unknown as Awaited<ReturnType<ExecutionStore['readClaimSubject']>>;
    const service = serviceWith(true, {
      runs: { readClaimSubject: async () => subject, readEnding: async () => null },
    });
    expect(
      (await service.recallForRun(ORG, RUN.runId, { known: true })).map((m) => m.memoryId),
    ).to.deep.equal([old.memoryId]);
    // Nothing is served: an empty pin serves nothing.
    expect(await service.recallForRun(ORG, RUN.runId)).to.deep.equal([]);
  });

  it('a waiting correction still withdraws its memory under more than a page of newer proposals', async () => {
    const service = serviceWith(true);
    const old = await seed({ content: 'Always answer in French.', createdAt: 1 });
    await seed({
      status: 'proposed',
      content: 'Answer in English.',
      replaces: old.memoryId,
      createdAt: 2,
    });
    for (let i = 0; i < MAX_MEMORY_LIST; i += 1) {
      await seed({
        status: 'proposed',
        content: `Unrelated ${i}.`,
        createdAt: 10 + i,
      });
    }
    expect(await given(service)).to.deep.equal([]);
  });

  it("another person's waiting correction withdraws nothing of alice's", async () => {
    const service = serviceWith(true);
    const mine = await seed({ content: 'Prefers short answers.' });
    await seed({
      ownerId: 'bob',
      status: 'proposed',
      replaces: mine.memoryId,
      content: 'x',
    });
    expect(await given(service)).to.deep.equal([mine.memoryId]);
  });

  it('a policy that cannot be read leaves the directive pending: an outage is never "nothing to hold" or "keep it"', async () => {
    const directive = await pending();
    const failing = serviceWith(true, {
      settings: {
        read: async () => {
          throw new Error('kv down');
        },
      },
    });
    let failed = false;
    try {
      await failing.settleRun(RUN, CLEAN);
    } catch {
      failed = true;
    }
    expect(failed).to.equal(true);
    expect(await statusOf(directive.memoryId)).to.equal('pending');
  });

  it('erasing the conversation a directive was learned in removes it, accepted after review or still waiting', async () => {
    const service = serviceWith(true);
    const accepted = await pending({ content: 'Prefers short answers.' });
    const waiting = await pending({ content: 'Prefers tables.' });
    await service.settleRun(RUN, CLEAN);
    await service.reviewOwn(
      { orgId: ORG, userId: 'alice', authorization: 'Bearer alice' },
      accepted.memoryId,
      'accepted',
    );
    expect(await given(service)).to.deep.equal([accepted.memoryId]);
    expect(await store.eraseSession(ORG, RUN.sessionId)).to.equal(2);
    expect(await store.get(ORG, accepted.memoryId)).to.equal(null);
    expect(await store.get(ORG, waiting.memoryId)).to.equal(null);
    expect(await given(service)).to.deep.equal([]);
  });
});
