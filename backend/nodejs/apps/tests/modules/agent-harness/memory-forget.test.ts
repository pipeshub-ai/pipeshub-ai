/**
 * ADR-MEM-04: a run forgets a memory only on its person's own approval of exactly that call, only one of theirs the
 * run could be given, and as the Memories page deletes (buried, so a later mention waits for review).
 */
import { expect } from 'chai';
import { canonicalDigest } from '../../../src/modules/agent-harness/contracts/canonical-json';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { HarnessLogger } from '../../../src/modules/agent-harness/application/harness-log';
import {
  FORGET_MEMORY_TOOL_ID,
  MemoryService,
} from '../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import {
  HarnessMemoryRefusedError,
  HarnessUnavailableError,
} from '../../../src/modules/agent-harness/domain/errors';
import { HarnessRun } from '../../../src/modules/agent-harness/domain/execution';
import { approvalBindingDigests } from '../../../src/modules/agent-harness/domain/interactions';
import { JournalEvent } from '../../../src/modules/agent-harness/domain/journal';
import { MemoryEntry, MemoryPolicy, MemoryScope } from '../../../src/modules/agent-harness/domain/memory';
import { tombstoneIdOf } from '../../../src/modules/agent-harness/domain/memory-tombstones';
import { ExecutionStore } from '../../../src/modules/agent-harness/ports/execution-store';
import { memoryFixture } from './support/memory-store-contract';

const ORG = 'org-forget';
const RUN = { orgId: ORG, runId: 'run-f', actorId: 'alice', sessionId: 'ses-1' } as HarnessRun;
const INTERACTION = 'ix-1';

type Logged = { event: string; meta: Record<string, unknown> };

/** The journal of a run whose person was asked about `forget_memory(memoryId)` and answered as `answer` says. */
function asked(
  memoryId: string,
  answer: { decision?: string; by?: string; channel?: string; toolId?: string; asked?: string } = {},
): JournalEvent[] {
  const digest = canonicalDigest({ memory_id: answer.asked ?? memoryId });
  const [binding] = approvalBindingDigests(INTERACTION, answer.toolId ?? FORGET_MEMORY_TOOL_ID, digest);
  return [
    { type: 'interaction.requested', runId: RUN.runId, data: { interactionId: INTERACTION, bindingDigest: binding } },
    {
      type: 'interaction.resolved',
      runId: RUN.runId,
      data: {
        interactionId: INTERACTION,
        decision: answer.decision ?? 'approved',
        by: answer.by ?? 'p_alice',
        channel: answer.channel ?? 'web',
      },
    },
  ] as unknown as JournalEvent[];
}

describe('ADR-MEM-04: a run forgets a memory its person approved forgetting', () => {
  let store: InMemoryMemoryStore;
  let policy: MemoryPolicy;
  let events: JournalEvent[];
  let logged: Logged[];
  let run: HarnessRun;
  let writes: MemoryScope[];
  let service: MemoryService;
  const logger: HarnessLogger = {
    debug: () => undefined,
    info: (event, meta = {}) => void logged.push({ event, meta }),
    warn: (event, meta = {}) => void logged.push({ event, meta }),
    error: () => undefined,
  };
  const make = (journal = true): MemoryService =>
    new MemoryService({
      chats: { readByOthers: async () => false },
      store,
      settings: { read: async () => policy },
      access: new SharedCitationService(new InMemoryRecordReadAccess(), logger),
      runs: {
        readClaimSubject: async () =>
          ({
            run,
            agentDefinition: null,
            via: 'session',
            pinned: { spec: { extensions: { 'x.pipeshub': { memory: { recalled: [], writeScopes: writes } } } } },
          }) as unknown as Awaited<ReturnType<ExecutionStore['readClaimSubject']>>,
        readEnding: async () => null,
      },
      ...(journal ? { journal: { runEvents: async () => events } } : {}),
      logger,
      now: () => 5_000,
    });
  const seed = async (overrides: Partial<MemoryEntry>): Promise<MemoryEntry> => {
    const entry = memoryFixture({ orgId: ORG, ownerId: 'alice', content: 'Works at Acme.', ...overrides });
    await store.propose(entry);
    return entry;
  };
  const refusal = async (work: Promise<unknown>): Promise<string> => {
    try {
      await work;
    } catch (error) {
      return error instanceof HarnessMemoryRefusedError ? error.code : String(error);
    }
    return expect.fail('expected a refusal');
  };
  const forget = (memoryId: string, digest = canonicalDigest({ memory_id: memoryId })) =>
    service.forgetForRun(ORG, RUN.runId, memoryId, { interactionId: INTERACTION, callArgsDigest: digest });
  const buried = (entry: MemoryEntry) => {
    const id = tombstoneIdOf(entry)!;
    return store.buried(ORG, [id]).then((found) => found.has(id));
  };

  beforeEach(() => {
    store = new InMemoryMemoryStore();
    policy = { mode: 'user', review: 'auto' };
    events = [];
    logged = [];
    run = { ...RUN };
    writes = ['user', 'session'];
    service = make();
  });

  it("forgets the person's own memory on their own approval: deleted, buried, logged without its words", async () => {
    const acme = await seed({ scope: 'user' });
    events = asked(acme.memoryId);
    expect(await forget(acme.memoryId)).to.deep.equal({ forgotten: true });
    expect(await store.get(ORG, acme.memoryId)).to.equal(null);
    expect(await buried(acme)).to.equal(true);
    const line = logged.find((l) => l.event === 'memory.forgotten');
    expect(line?.meta).to.deep.include({ scope: 'user', outcome: 'forgotten' });
    expect(JSON.stringify(logged)).to.not.include('Acme');
  });

  it('a retry, or a delete on the Memories page meanwhile, answers gone', async () => {
    const acme = await seed({ scope: 'user' });
    events = asked(acme.memoryId);
    await forget(acme.memoryId);
    expect(await forget(acme.memoryId)).to.deep.equal({ forgotten: false, reason: 'gone' });
  });

  for (const [why, answer] of [
    ['no decision', null],
    ['a denial', { decision: 'denied' }],
    ["an approver's approval for the person", { by: 'p_bob' }],
    ['a held grant Node applied', { channel: 'system' }],
    ['an approval of another tool', { toolId: 'pipeshub@schedules/delete' }],
    ['an approval of forgetting another memory', { asked: 'mem-other' }],
  ] as const) {
    it(`never forgets on ${why}`, async () => {
      const acme = await seed({ scope: 'user' });
      events = answer === null ? [] : asked(acme.memoryId, answer);
      expect(await refusal(forget(acme.memoryId))).to.equal('MEMORY_FORGET_NOT_APPROVED');
      expect(await store.get(ORG, acme.memoryId)).to.not.equal(null);
      expect(await buried(acme)).to.equal(false);
    });
  }

  it('the call digest must be the approved call: another digest is another call', async () => {
    const acme = await seed({ scope: 'user' });
    events = asked(acme.memoryId);
    expect(await refusal(forget(acme.memoryId, `sha256:${'f'.repeat(64)}`))).to.equal('MEMORY_FORGET_NOT_APPROVED');
  });

  it("only the person's own memory, of their scopes, that the run could be given", async () => {
    const bobs = await seed({ ownerId: 'bob', scope: 'user' });
    const agents = await seed({ scope: 'agent', agentKey: 'helper', memoryId: 'mem-agent' });
    const elsewhere = await seed({ scope: 'session', sessionId: 'ses-other', memoryId: 'mem-elsewhere' });
    for (const entry of [bobs, agents, elsewhere]) {
      events = asked(entry.memoryId);
      expect(await refusal(forget(entry.memoryId)), entry.memoryId).to.equal('MEMORY_NOT_FOUND');
      expect(await refusal(service.forgettableForRun(ORG, RUN.runId, entry.memoryId))).to.equal('MEMORY_NOT_FOUND');
      expect(await store.get(ORG, entry.memoryId)).to.not.equal(null);
    }
    expect(await refusal(service.forgettableForRun(ORG, RUN.runId, 'mem-unknown'))).to.equal('MEMORY_NOT_FOUND');
  });

  it("in a shared conversation only this conversation's memories: never the person's own", async () => {
    run = { ...RUN, sessionRole: 'editor' } as unknown as HarnessRun;
    const personal = await seed({ scope: 'user', memoryId: 'mem-personal' });
    const here = await seed({ scope: 'session', sessionId: 'ses-1', memoryId: 'mem-here' });
    expect(await refusal(service.forgettableForRun(ORG, RUN.runId, personal.memoryId))).to.equal('MEMORY_NOT_FOUND');
    expect(await service.forgettableForRun(ORG, RUN.runId, here.memoryId)).to.deep.equal({
      memoryId: here.memoryId,
      scope: 'session',
    });
    events = asked(here.memoryId);
    expect(await forget(here.memoryId)).to.deep.equal({ forgotten: true });
  });

  it('nothing where the run may not keep memories: no own write scope, memory off, the person off', async () => {
    const acme = await seed({ scope: 'user' });
    events = asked(acme.memoryId);
    writes = ['agent'];
    expect(await refusal(service.forgettableForRun(ORG, RUN.runId, acme.memoryId))).to.equal('MEMORY_WRITE_NOT_GRANTED');
    writes = ['user'];
    policy = { mode: 'off', review: 'auto' };
    expect(await refusal(forget(acme.memoryId))).to.equal('MEMORY_WRITE_NOT_GRANTED');
    expect(await store.get(ORG, acme.memoryId)).to.not.equal(null);
  });

  it('a deployment that cannot read the run journal cannot forget', async () => {
    service = make(false);
    const acme = await seed({ scope: 'user' });
    try {
      await service.forgettableForRun(ORG, RUN.runId, acme.memoryId);
      expect.fail('expected unavailable');
    } catch (error) {
      expect(error).to.be.instanceOf(HarnessUnavailableError);
    }
  });

  it('an acceptance racing it still leaves the fact buried', async () => {
    const acme = await seed({ scope: 'user' });
    events = asked(acme.memoryId);
    const real = store.delete.bind(store);
    store.delete = async (orgId, memoryId) => {
      store.delete = real;
      const gone = await real(orgId, memoryId);
      await store.unbury(orgId, tombstoneIdOf(acme)!);
      return gone;
    };
    await forget(acme.memoryId);
    expect(await buried(acme)).to.equal(true);
  });

  it('an edit landing before the delete is what gets buried: the words deleted are the words buried', async () => {
    const acme = await seed({ scope: 'user' });
    events = asked(acme.memoryId);
    const real = store.delete.bind(store);
    store.delete = async (orgId, memoryId, expected) => {
      store.delete = real;
      // The person edits it on the Memories page between the forget's read and its delete.
      await store.update(orgId, memoryId, { content: 'Works at Beta.', updatedAt: 6_000 });
      return real(orgId, memoryId, expected);
    };
    expect(await forget(acme.memoryId)).to.deep.equal({ forgotten: true });
    expect(await store.get(ORG, acme.memoryId)).to.equal(null);
    expect(await buried({ ...acme, content: 'Works at Beta.' })).to.equal(true);
  });

  it('an acceptance racing it, its re-check done before the delete, never takes the forget\'s tombstone', async () => {
    // CodeRabbit on #6933: accept's update, lift and re-check all land between the forget's first bury and its
    // delete (the memory is still there, so it does not bury again), then the forget's final bury fails.
    const acme = await seed({ scope: 'user', status: 'proposed', label: null });
    events = asked(acme.memoryId);
    const realDelete = store.delete.bind(store);
    const realBury = store.bury.bind(store);
    store.delete = async (orgId, memoryId, expected) => {
      store.delete = realDelete;
      await service.reviewOwn({ orgId: ORG, userId: 'alice', authorization: 'Bearer alice' }, acme.memoryId, 'accepted');
      const gone = await realDelete(orgId, memoryId, expected);
      store.bury = async () => {
        store.bury = realBury;
        throw new Error('bury down');
      };
      return gone;
    };
    expect(await refusal(forget(acme.memoryId))).to.equal('Error: bury down');
    expect(await store.get(ORG, acme.memoryId)).to.equal(null);
    expect(await buried(acme)).to.equal(true);
  });

  it('two memories of one fact deleted at once: accepting one never takes the tombstone its forget is writing', async () => {
    // CodeRabbit on #6933: the forget of M1 buries the fact, a delete of M2 (the same fact) buries it again, then an
    // acceptance of M1 lifts and re-checks before M1's delete, and M1's final bury fails.
    const m1 = await seed({ memoryId: 'mem-m1', scope: 'user', status: 'proposed', label: null });
    const m2 = await seed({ memoryId: 'mem-m2', scope: 'user', status: 'accepted' });
    events = asked(m1.memoryId);
    const alice = { orgId: ORG, userId: 'alice', authorization: 'Bearer alice' };
    const realDelete = store.delete.bind(store);
    const realBury = store.bury.bind(store);
    store.delete = async (orgId, memoryId, expected) => {
      store.delete = realDelete;
      await service.deleteOwn(alice, m2.memoryId);
      await service.reviewOwn(alice, m1.memoryId, 'accepted');
      const gone = await realDelete(orgId, memoryId, expected);
      store.bury = async () => {
        store.bury = realBury;
        throw new Error('bury down');
      };
      return gone;
    };
    expect(await refusal(forget(m1.memoryId))).to.equal('Error: bury down');
    expect(await store.get(ORG, m1.memoryId)).to.equal(null);
    expect(await store.get(ORG, m2.memoryId)).to.equal(null);
    expect(await buried(m1)).to.equal(true);
  });

  it("getOwn reads one of the caller's own memories for a card; anyone else's is not found", async () => {
    const acme = await seed({ scope: 'user', status: 'pending', label: null });
    expect((await service.getOwn({ orgId: ORG, userId: 'alice', authorization: 'Bearer alice' }, acme.memoryId)).content)
      .to.equal('Works at Acme.');
    expect(await refusal(service.getOwn({ orgId: ORG, userId: 'bob', authorization: 'Bearer bob' }, acme.memoryId)))
      .to.equal('MEMORY_NOT_FOUND');
  });
});
