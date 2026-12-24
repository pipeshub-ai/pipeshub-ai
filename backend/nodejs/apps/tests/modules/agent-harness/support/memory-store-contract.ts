/**
 * What every `MemoryStore` must do (P7.3 MS-1..MS-6): the in-memory store
 * (`memory-store.test.ts`) and MongoDB (`memory-store.mongo.itest.ts`).
 */
import { expect } from 'chai';
import { MemoryEntry } from '../../../../src/modules/agent-harness/domain/memory';
import { tombstoneFor } from '../../../../src/modules/agent-harness/domain/memory-tombstones';
import {
  MemoryEraser,
  MemoryFilter,
  MemoryStore,
} from '../../../../src/modules/agent-harness/ports/memory-store';

/** Two organisations, in the shape every store takes. */
export const MEMORY_ORG = '0000000000000000000000d1';
export const MEMORY_OTHER_ORG = '0000000000000000000000d2';

let counter = 0;

/** A memory with every field set; `overrides` win. */
export const memoryFixture = (
  overrides: Partial<MemoryEntry> = {},
): MemoryEntry => {
  counter += 1;
  return {
    memoryId: `mem_${String(counter).padStart(6, '0')}`,
    orgId: MEMORY_ORG,
    scope: 'user',
    ownerId: 'alice',
    agentKey: null,
    sessionId: 'ses-1',
    runId: 'run-1',
    origin: 'model',
    kind: 'preference',
    content: 'Prefers answers as short bullet lists.',
    status: 'accepted',
    label: { complete: true, sources: [] },
    // A settled memory says it beside its label; one still pending says nothing.
    ...(overrides.label === null ? {} : { unnamedReads: false }),
    createdAt: 1_000 + counter,
    updatedAt: 1_000 + counter,
    reviewedBy: null,
    reviewedAt: null,
    replaces: null,
    supersededBy: null,
    ...overrides,
  };
};

export function describeMemoryStoreContract(
  name: string,
  create: () => Promise<MemoryStore & MemoryEraser>,
): void {
  describe(`MemoryStore contract: ${name}`, () => {
    let store: MemoryStore & MemoryEraser;

    beforeEach(async () => {
      store = await create();
    });

    it('MS-1: proposing the same id twice keeps one document', async () => {
      const entry = memoryFixture({ status: 'pending', label: null });
      const first = await store.propose(entry);
      const second = await store.propose({ ...entry, content: 'other text' });
      expect(first.created).to.equal(true);
      expect(second.created).to.equal(false);
      expect(second.memory).to.deep.equal(entry);
      expect(await store.get(entry.orgId, entry.memoryId)).to.deep.equal(entry);
    });

    it('keeps whether its label may leave reads out, once settled; before that it says nothing', async () => {
      const entry = memoryFixture({ status: 'pending', label: null });
      await store.propose(entry);
      expect(await store.get(entry.orgId, entry.memoryId)).to.not.have.property('unnamedReads');
      for (const unnamedReads of [true, false]) {
        await store.update(entry.orgId, entry.memoryId, { unnamedReads, updatedAt: 9 });
        expect((await store.get(entry.orgId, entry.memoryId))?.unnamedReads).to.equal(unnamedReads);
      }
    });

    it('MEM-PAGE-1: a list pages on from the last memory it answered, ties by id, never skipping or repeating one', async () => {
      const tied = [memoryFixture({ createdAt: 70 }), memoryFixture({ createdAt: 70 }), memoryFixture({ createdAt: 70 })];
      const older = memoryFixture({ createdAt: 60 });
      const newest = memoryFixture({ createdAt: 80 });
      for (const entry of [...tied, older, newest]) await store.propose(entry);
      const seen: string[] = [];
      let after: { createdAt: number; memoryId: string } | undefined;
      // Bounded: a store that ignored `after` would answer the first page for ever.
      for (let pages = 0; pages < 10; pages += 1) {
        const page = await store.list(MEMORY_ORG, { ownerId: 'alice', limit: 2, ...(after !== undefined ? { after } : {}) });
        if (page.length === 0) break;
        seen.push(...page.map((entry) => entry.memoryId));
        const last = page[page.length - 1]!;
        after = { createdAt: last.createdAt, memoryId: last.memoryId };
      }
      expect(seen).to.deep.equal([newest, ...tied, older].map((entry) => entry.memoryId));
    });

    it('MS-2: lists by owner, agent, status and run, newest first, limited, never another org', async () => {
      const a = memoryFixture({ createdAt: 10 });
      const b = memoryFixture({ createdAt: 30, status: 'proposed' });
      const c = memoryFixture({ createdAt: 20, ownerId: 'bob' });
      const d = memoryFixture({ createdAt: 40, scope: 'agent', agentKey: 'agent-1', runId: 'run-2' });
      const other = memoryFixture({ createdAt: 50, orgId: MEMORY_OTHER_ORG });
      for (const entry of [a, b, c, d, other]) await store.propose(entry);
      const ids = (entries: MemoryEntry[]) => entries.map((entry) => entry.memoryId);
      expect(ids(await store.list(MEMORY_ORG, { ownerId: 'alice', limit: 10 }))).to.deep.equal([
        d.memoryId,
        b.memoryId,
        a.memoryId,
      ]);
      expect(ids(await store.list(MEMORY_ORG, { agentKey: 'agent-1', limit: 10 }))).to.deep.equal([d.memoryId]);
      expect(
        ids(await store.list(MEMORY_ORG, { ownerId: 'alice', statuses: ['accepted'], scopes: ['user'], limit: 10 })),
      ).to.deep.equal([a.memoryId]);
      expect(ids(await store.list(MEMORY_ORG, { runId: 'run-2', limit: 10 }))).to.deep.equal([d.memoryId]);
      expect(await store.list(MEMORY_ORG, { limit: 2 })).to.have.length(2);
      expect(ids(await store.list(MEMORY_OTHER_ORG, { limit: 10 }))).to.deep.equal([other.memoryId]);
    });

    it('MS-2b: equal creation times come back in id order', async () => {
      const second = memoryFixture({ createdAt: 5, memoryId: 'mem_b' });
      const first = memoryFixture({ createdAt: 5, memoryId: 'mem_a' });
      await store.propose(second);
      await store.propose(first);
      expect((await store.list(MEMORY_ORG, { limit: 10 })).map((entry) => entry.memoryId)).to.deep.equal([
        'mem_a',
        'mem_b',
      ]);
    });

    it('MS-3: an update applies once; a stale expected status writes nothing', async () => {
      const entry = memoryFixture({ status: 'pending', label: null });
      await store.propose(entry);
      const label = { complete: true, sources: [{ kind: 'indexed' as const, recordId: 'r1' }] };
      const updated = await store.update(
        entry.orgId,
        entry.memoryId,
        { status: 'accepted', label, updatedAt: 99 },
        'pending',
      );
      expect(updated).to.deep.include({ status: 'accepted', updatedAt: 99 });
      expect(updated?.label).to.deep.equal(label);
      expect(
        await store.update(entry.orgId, entry.memoryId, { status: 'proposed', updatedAt: 100 }, 'pending'),
      ).to.equal(null);
      expect((await store.get(entry.orgId, entry.memoryId))?.status).to.equal('accepted');
      expect(await store.update(entry.orgId, 'mem_missing', { updatedAt: 1 })).to.equal(null);
    });

    it('a list can leave out replaced memories and other conversations\' own ones', async () => {
      const user = memoryFixture({ ownerId: 'erin', scope: 'user', createdAt: 10 });
      const here = memoryFixture({ ownerId: 'erin', scope: 'session', sessionId: 'ses-here', createdAt: 9 });
      const there = memoryFixture({ ownerId: 'erin', scope: 'session', sessionId: 'ses-there', createdAt: 8 });
      const replaced = memoryFixture({ ownerId: 'erin', scope: 'user', supersededBy: 'mem_x', createdAt: 7 });
      for (const entry of [user, here, there, replaced]) await store.propose(entry);
      const ids = async (extra: Partial<MemoryFilter>) =>
        (await store.list(MEMORY_ORG, { ownerId: 'erin', limit: 10, ...extra })).map((m) => m.memoryId);
      expect(await ids({})).to.deep.equal([user, here, there, replaced].map((m) => m.memoryId));
      expect(await ids({ current: true })).to.deep.equal([user, here, there].map((m) => m.memoryId));
      expect(await ids({ sessionOf: 'ses-here' })).to.deep.equal([user, here, replaced].map((m) => m.memoryId));
      expect(await ids({ sessionOf: null })).to.deep.equal([user, replaced].map((m) => m.memoryId));
      expect(await ids({ current: true, sessionOf: 'ses-here', limit: 2 })).to.deep.equal([user, here].map((m) => m.memoryId));
      expect(
        await ids({ current: true, sessionOf: 'ses-here', after: { createdAt: user.createdAt, memoryId: user.memoryId } }),
      ).to.deep.equal([here.memoryId]);
    });

    it('MS-4: byIds answers the org\'s named memories only', async () => {
      const a = memoryFixture();
      const b = memoryFixture({ orgId: MEMORY_OTHER_ORG });
      await store.propose(a);
      await store.propose(b);
      const found = await store.byIds(MEMORY_ORG, [a.memoryId, b.memoryId, 'mem_missing', a.memoryId]);
      expect(found.map((entry) => entry.memoryId)).to.deep.equal([a.memoryId]);
      expect(await store.byIds(MEMORY_ORG, [])).to.deep.equal([]);
    });

    it('MS-5: delete removes it once', async () => {
      const entry = memoryFixture();
      await store.propose(entry);
      expect(await store.delete(entry.orgId, entry.memoryId)).to.equal(true);
      expect(await store.get(entry.orgId, entry.memoryId)).to.equal(null);
      expect(await store.delete(entry.orgId, entry.memoryId)).to.equal(false);
    });

    it('ADR-MEM-03 D4: a tombstone is kept once, read by id within its org, lifted, and never listed', async () => {
      const deleted = memoryFixture({ scope: 'user', content: 'Is the CTO of PipesHub.' });
      const tombstone = tombstoneFor(deleted, 5_000)!;
      await store.bury(tombstone);
      await store.bury({ ...tombstone, buriedAt: 9_000 });
      expect(await store.buried(MEMORY_ORG, [tombstone.tombstoneId, 'not-buried'])).to.deep.equal(
        new Set([tombstone.tombstoneId]),
      );
      expect(await store.buried(MEMORY_OTHER_ORG, [tombstone.tombstoneId])).to.deep.equal(new Set());
      expect(await store.buried(MEMORY_ORG, [])).to.deep.equal(new Set());
      expect(await store.list(MEMORY_ORG, { limit: 10 })).to.deep.equal([]);
      await store.unbury(MEMORY_ORG, tombstone.tombstoneId);
      expect(await store.buried(MEMORY_ORG, [tombstone.tombstoneId])).to.deep.equal(new Set());
    });

    it('ADR-MEM-04: a tombstone names every memory whose delete buried it; a lift that keeps one of them leaves it', async () => {
      const first = memoryFixture({ memoryId: 'mem-first', scope: 'user', content: 'Works at Acme.' });
      const tombstone = tombstoneFor(first, 5_000)!;
      expect(tombstone.memoryIds).to.deep.equal(['mem-first']);
      await store.bury(tombstone);
      // The same fact deleted from another memory too: one tombstone, naming both.
      await store.bury({ ...tombstone, memoryIds: ['mem-later'], buriedAt: 9_000 });
      await store.bury({ ...tombstone, memoryIds: ['mem-later'], buriedAt: 9_500 });
      for (const kept of ['mem-first', 'mem-later']) {
        await store.unbury(MEMORY_ORG, tombstone.tombstoneId, { buriedBy: kept });
        expect(await store.buried(MEMORY_ORG, [tombstone.tombstoneId]), kept).to.deep.equal(new Set([tombstone.tombstoneId]));
      }
      // Accepting a memory none of those deletes was about lifts it, as a lift with no keep does.
      await store.unbury(MEMORY_ORG, tombstone.tombstoneId, { buriedBy: 'mem-restated' });
      expect(await store.buried(MEMORY_ORG, [tombstone.tombstoneId])).to.deep.equal(new Set());
      // One from before the memories were recorded (none) is lifted by any acceptance.
      await store.bury({ ...tombstone, memoryIds: [] });
      await store.unbury(MEMORY_ORG, tombstone.tombstoneId, { buriedBy: 'mem-first' });
      expect(await store.buried(MEMORY_ORG, [tombstone.tombstoneId])).to.deep.equal(new Set());
    });

    it('ADR-MEM-03 D4: a tombstone goes with its person, its conversation and its org', async () => {
      const bury = async (overrides: Partial<MemoryEntry>, orgId = MEMORY_ORG): Promise<string> => {
        const tombstone = tombstoneFor(memoryFixture({ orgId, content: `fact ${Math.random()}`, ...overrides }), 1)!;
        await store.bury(tombstone);
        return tombstone.tombstoneId;
      };
      const bobs = await bury({ ownerId: 'bob', scope: 'user' });
      const inSession = await bury({ ownerId: 'alice', scope: 'session', sessionId: 'ses-erased' });
      const alices = await bury({ ownerId: 'alice', scope: 'user' });
      const elsewhere = await bury({ ownerId: 'bob', scope: 'user' }, MEMORY_OTHER_ORG);
      await store.eraseUser(MEMORY_ORG, 'bob');
      await store.eraseSession(MEMORY_ORG, 'ses-erased');
      expect(await store.buried(MEMORY_ORG, [bobs, inSession, alices])).to.deep.equal(new Set([alices]));
      await store.eraseOrg(MEMORY_ORG);
      expect(await store.buried(MEMORY_ORG, [alices])).to.deep.equal(new Set());
      expect(await store.buried(MEMORY_OTHER_ORG, [elsewhere])).to.deep.equal(new Set([elsewhere]));
    });

    it('MS-5b (ADR-MEM-04): a delete that names the content it read removes it only while it still holds that content', async () => {
      const entry = memoryFixture({ content: 'Works at Acme.' });
      await store.propose(entry);
      expect(await store.delete(entry.orgId, entry.memoryId, { content: 'Works at Beta.' })).to.equal(false);
      expect(await store.get(entry.orgId, entry.memoryId)).to.not.equal(null);
      expect(await store.delete(entry.orgId, entry.memoryId, { content: 'Works at Acme.' })).to.equal(true);
      expect(await store.get(entry.orgId, entry.memoryId)).to.equal(null);
      expect(await store.delete(entry.orgId, entry.memoryId, { content: 'Works at Acme.' })).to.equal(false);
    });

    it('MS-6: session, user and org erasure remove exactly theirs', async () => {
      const fromSession = memoryFixture({ sessionId: 'ses-erased', scope: 'agent', agentKey: 'a', ownerId: 'carol' });
      const sessionScoped = memoryFixture({ sessionId: 'ses-erased', scope: 'session' });
      const kept = memoryFixture({ sessionId: 'ses-kept' });
      const bobs = memoryFixture({ ownerId: 'bob', sessionId: 'ses-kept' });
      const otherOrg = memoryFixture({ orgId: MEMORY_OTHER_ORG, sessionId: 'ses-erased', ownerId: 'bob' });
      for (const entry of [fromSession, sessionScoped, kept, bobs, otherOrg]) await store.propose(entry);
      expect(await store.eraseSession(MEMORY_ORG, 'ses-erased')).to.equal(2);
      expect(await store.get(MEMORY_ORG, fromSession.memoryId)).to.equal(null);
      expect(await store.get(MEMORY_ORG, kept.memoryId)).to.not.equal(null);
      expect(await store.eraseUser(MEMORY_ORG, 'bob')).to.equal(1);
      expect(await store.get(MEMORY_ORG, bobs.memoryId)).to.equal(null);
      expect(await store.get(MEMORY_OTHER_ORG, otherOrg.memoryId)).to.not.equal(null);
      expect(await store.eraseOrg(MEMORY_ORG)).to.equal(1);
      expect(await store.list(MEMORY_ORG, { limit: 10 })).to.deep.equal([]);
      expect(await store.list(MEMORY_OTHER_ORG, { limit: 10 })).to.have.length(1);
    });

    it('FIX-R2 C2: a memory superseded by a correction goes when the correction goes, transitively, and nothing else', async () => {
      const oldest = memoryFixture({ sessionId: 'ses-a' });
      const old = memoryFixture({ sessionId: 'ses-a', replaces: oldest.memoryId });
      const current = memoryFixture({ sessionId: 'ses-b', replaces: old.memoryId });
      const unrelated = memoryFixture({ sessionId: 'ses-a' });
      for (const entry of [oldest, old, current, unrelated]) await store.propose(entry);
      await store.update(MEMORY_ORG, oldest.memoryId, { supersededBy: old.memoryId, updatedAt: 2 }, 'accepted');
      await store.update(MEMORY_ORG, old.memoryId, { supersededBy: current.memoryId, updatedAt: 2 }, 'accepted');
      expect((await store.get(MEMORY_ORG, old.memoryId))?.supersededBy).to.equal(current.memoryId);
      expect(await store.delete(MEMORY_ORG, current.memoryId)).to.equal(true);
      expect(await store.get(MEMORY_ORG, old.memoryId)).to.equal(null);
      expect(await store.get(MEMORY_ORG, oldest.memoryId)).to.equal(null);
      expect(await store.get(MEMORY_ORG, unrelated.memoryId)).to.not.equal(null);
    });

    it('FIX-R2 C2: erasing the session a correction came from erases what it superseded; erasing the old one\'s keeps the correction', async () => {
      const old = memoryFixture({ sessionId: 'ses-taught' });
      const correction = memoryFixture({ sessionId: 'ses-corrected', replaces: old.memoryId });
      const other = memoryFixture({ sessionId: 'ses-taught' });
      const elsewhere = memoryFixture({ orgId: MEMORY_OTHER_ORG, sessionId: 'ses-corrected' });
      for (const entry of [old, correction, other, elsewhere]) await store.propose(entry);
      await store.update(MEMORY_ORG, old.memoryId, { supersededBy: correction.memoryId, updatedAt: 2 }, 'accepted');
      expect(await store.eraseSession(MEMORY_ORG, 'ses-corrected')).to.equal(2);
      expect(await store.get(MEMORY_ORG, old.memoryId)).to.equal(null);
      expect(await store.get(MEMORY_ORG, other.memoryId)).to.not.equal(null);
      expect(await store.get(MEMORY_OTHER_ORG, elsewhere.memoryId)).to.not.equal(null);

      const again = memoryFixture({ sessionId: 'ses-taught-2' });
      const fix = memoryFixture({ sessionId: 'ses-fixed-2', replaces: again.memoryId });
      for (const entry of [again, fix]) await store.propose(entry);
      await store.update(MEMORY_ORG, again.memoryId, { supersededBy: fix.memoryId, updatedAt: 2 }, 'accepted');
      expect(await store.eraseSession(MEMORY_ORG, 'ses-taught-2')).to.equal(1);
      expect(await store.get(MEMORY_ORG, fix.memoryId)).to.not.equal(null);
    });

    it('FX4-6: pendingRuns lists the runs with proposals pending from before a time, oldest first, bounded, across orgs', async () => {
      const pending = (overrides: Partial<MemoryEntry>) =>
        memoryFixture({ status: 'pending', label: null, ...overrides });
      for (const entry of [
        pending({ runId: 'run-b', createdAt: 20 }),
        pending({ runId: 'run-a', createdAt: 10 }),
        pending({ runId: 'run-a', createdAt: 30 }),
        pending({ orgId: MEMORY_OTHER_ORG, runId: 'run-a', createdAt: 15 }),
        pending({ runId: 'run-late', createdAt: 100 }),
        pending({ runId: null, createdAt: 5 }),
        memoryFixture({ runId: 'run-settled', status: 'proposed', createdAt: 1 }),
      ]) {
        await store.propose(entry);
      }
      expect(await store.pendingRuns(50, 10)).to.deep.equal([
        { orgId: MEMORY_ORG, runId: 'run-a' },
        { orgId: MEMORY_OTHER_ORG, runId: 'run-a' },
        { orgId: MEMORY_ORG, runId: 'run-b' },
      ]);
      expect(await store.pendingRuns(50, 2)).to.deep.equal([
        { orgId: MEMORY_ORG, runId: 'run-a' },
        { orgId: MEMORY_OTHER_ORG, runId: 'run-a' },
      ]);
      expect(await store.pendingRuns(10, 10)).to.deep.equal([]);
    });

    it('pendingRuns shares a batch between orgs: at most perOrg runs of each, oldest first, skipped orgs and runs left out', async () => {
      const pending = (orgId: string, runId: string, createdAt: number) =>
        memoryFixture({ orgId, runId, status: 'pending', label: null, createdAt });
      for (let i = 0; i < 5; i += 1) await store.propose(pending(MEMORY_ORG, `busy-${String(i)}`, 10 + i));
      await store.propose(pending(MEMORY_OTHER_ORG, 'quiet', 40));
      expect(await store.pendingRuns(100, 3)).to.deep.equal([
        { orgId: MEMORY_ORG, runId: 'busy-0' },
        { orgId: MEMORY_ORG, runId: 'busy-1' },
        { orgId: MEMORY_ORG, runId: 'busy-2' },
      ]);
      expect(await store.pendingRuns(100, 3, { perOrg: 2 })).to.deep.equal([
        { orgId: MEMORY_ORG, runId: 'busy-0' },
        { orgId: MEMORY_ORG, runId: 'busy-1' },
        { orgId: MEMORY_OTHER_ORG, runId: 'quiet' },
      ]);
      expect(await store.pendingRuns(100, 10, { perOrg: 2, skipOrgs: [MEMORY_ORG] })).to.deep.equal([
        { orgId: MEMORY_OTHER_ORG, runId: 'quiet' },
      ]);
      expect(await store.pendingRuns(100, 10, { skipOrgs: [MEMORY_ORG, MEMORY_OTHER_ORG] })).to.deep.equal([]);
      expect(
        await store.pendingRuns(100, 3, {
          perOrg: 2,
          skipRuns: [
            { orgId: MEMORY_ORG, runId: 'busy-0' },
            { orgId: MEMORY_OTHER_ORG, runId: 'busy-1' },
          ],
        }),
        'a run looked at already is left out, in its own org only',
      ).to.deep.equal([
        { orgId: MEMORY_ORG, runId: 'busy-1' },
        { orgId: MEMORY_ORG, runId: 'busy-2' },
        { orgId: MEMORY_OTHER_ORG, runId: 'quiet' },
      ]);
      await store.propose(memoryFixture({ orgId: MEMORY_ORG, ownerId: 'someone-else', runId: 'other-person', status: 'pending', label: null, createdAt: 50 }));
      expect(
        (await store.pendingRuns(100, 10, { skipOwners: [{ orgId: MEMORY_ORG, ownerId: memoryFixture({}).ownerId }] })).map((run) => run.runId),
        'a person left out is left out in their org only',
      ).to.deep.equal(['quiet', 'other-person']);
    });

    it('AM-1 (H2): agent erasure removes every memory of that agent, any status, and nothing else', async () => {
      const accepted = memoryFixture({ scope: 'agent', agentKey: 'agent-x', ownerId: 'carol' });
      const proposed = memoryFixture({ scope: 'agent', agentKey: 'agent-x', status: 'proposed', label: null });
      const otherAgent = memoryFixture({ scope: 'agent', agentKey: 'agent-y' });
      const userInRun = memoryFixture({ scope: 'user', agentKey: 'agent-x' });
      const sessionInRun = memoryFixture({ scope: 'session', agentKey: 'agent-x' });
      const otherOrg = memoryFixture({ orgId: MEMORY_OTHER_ORG, scope: 'agent', agentKey: 'agent-x' });
      for (const entry of [accepted, proposed, otherAgent, userInRun, sessionInRun, otherOrg]) await store.propose(entry);
      expect(await store.eraseAgent(MEMORY_ORG, 'agent-x')).to.equal(2);
      expect(await store.get(MEMORY_ORG, accepted.memoryId)).to.equal(null);
      expect(await store.get(MEMORY_ORG, proposed.memoryId)).to.equal(null);
      for (const kept of [otherAgent, userInRun, sessionInRun]) {
        expect(await store.get(MEMORY_ORG, kept.memoryId), kept.scope).to.not.equal(null);
      }
      expect(await store.get(MEMORY_OTHER_ORG, otherOrg.memoryId)).to.not.equal(null);
      expect(await store.eraseAgent(MEMORY_ORG, 'agent-x')).to.equal(0);
    });

    describe('CIT-03: memory citations, found from a record id through memory\'s own index', () => {
      const cite = (citationId: string, recordId: string) => ({
        citationId,
        recordId,
        sourceKind: 'indexed',
        blockId: `blk-${citationId}`,
        quote: { exact: 'the quoted words', prefix: 'before ', suffix: ' after' },
        quoteHash: 'sha256-AAAAAAAAAAAAAAAA',
      });

      it('a memory keeps its citations as written', async () => {
        const entry = memoryFixture({ citations: [cite('c1', 'rec-a'), cite('c2', 'rec-b')] });
        await store.propose(entry);
        expect(await store.get(MEMORY_ORG, entry.memoryId)).to.deep.equal(entry);
      });

      it('answers the memories citing a record, by id, bounded, and none of another record, another org or without citations', async () => {
        const second = memoryFixture({ memoryId: 'mem_cite_2', citations: [cite('c3', 'rec-x'), cite('c4', 'rec-a')] });
        const first = memoryFixture({ memoryId: 'mem_cite_1', citations: [cite('c1', 'rec-a')] });
        const third = memoryFixture({ memoryId: 'mem_cite_3', status: 'pending', label: null, citations: [cite('c5', 'rec-a')] });
        const otherRecord = memoryFixture({ citations: [cite('c6', 'rec-b')] });
        const uncited = memoryFixture();
        const otherOrg = memoryFixture({ orgId: MEMORY_OTHER_ORG, citations: [cite('c7', 'rec-a')] });
        for (const entry of [second, first, third, otherRecord, uncited, otherOrg]) await store.propose(entry);

        const ids = async (limit: number) =>
          (await store.citing(MEMORY_ORG, 'rec-a', { limit })).map((entry) => entry.memoryId);
        expect(await ids(10)).to.deep.equal(['mem_cite_1', 'mem_cite_2', 'mem_cite_3']);
        expect(await ids(2)).to.deep.equal(['mem_cite_1', 'mem_cite_2']);
        expect((await store.citing(MEMORY_ORG, 'rec-a', { limit: 10 }))[1]).to.deep.equal(second);
        expect(await store.citing(MEMORY_ORG, 'rec-none', { limit: 10 })).to.deep.equal([]);
        expect((await store.citing(MEMORY_OTHER_ORG, 'rec-a', { limit: 10 })).map((entry) => entry.memoryId)).to.deep.equal([otherOrg.memoryId]);
      });

      it('pages on from the last id answered, never skipping or repeating one; a limit below 1 answers none', async () => {
        const ids = Array.from({ length: 7 }, (_, i) => `mem_page_${i}`);
        for (const memoryId of [...ids].reverse()) {
          await store.propose(memoryFixture({ memoryId, citations: [cite(`c-${memoryId}`, 'rec-paged'), cite(`d-${memoryId}`, 'rec-paged')] }));
        }
        await store.propose(memoryFixture({ memoryId: 'mem_page_x', citations: [cite('c-x', 'rec-other')] }));
        const seen: string[] = [];
        let after: string | undefined;
        for (let pages = 0; pages < 10; pages += 1) {
          const page = await store.citing(MEMORY_ORG, 'rec-paged', { limit: 3, ...(after !== undefined ? { after } : {}) });
          if (page.length === 0) break;
          expect(page.length).to.be.at.most(3);
          seen.push(...page.map((entry) => entry.memoryId));
          after = page[page.length - 1]!.memoryId;
        }
        expect(seen).to.deep.equal(ids);
        expect(await store.citing(MEMORY_ORG, 'rec-paged', { limit: 0 })).to.deep.equal([]);
        expect(await store.citing(MEMORY_ORG, 'rec-paged', { limit: -5 })).to.deep.equal([]);
        expect((await store.citing(MEMORY_ORG, 'rec-paged', { limit: 1e9 })).map((e) => e.memoryId)).to.deep.equal(ids);
      });

      it('a deleted memory is no longer found from the record it cited', async () => {
        const entry = memoryFixture({ citations: [cite('c1', 'rec-gone')] });
        await store.propose(entry);
        expect(await store.delete(MEMORY_ORG, entry.memoryId)).to.equal(true);
        expect(await store.citing(MEMORY_ORG, 'rec-gone', { limit: 10 })).to.deep.equal([]);
      });
    });
  });
}
