/**
 * MEM-V2-CIT-3b: when citations are checked. On view (asynchronous, budgeted, never for a row checked recently), on a
 * record's indexing (its memory citations through `citing`, paged), and in the janitor's budgeted, resumable sweep that
 * also deletes rows no citation holds. Nothing runs for an org without the harness and memory on.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { currentOrgContext, makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext';
import { Logger } from '../../../../src/libs/services/logger.service';
import type {
  CitationVerification,
  CitationVerificationResult,
  CitationVerificationWriter,
} from '../../../../src/libs/repositories/citation-verification';
import type { MemoryCitation, MemoryEntry } from '../../../../src/modules/agent-harness/domain/memory';
import type { VerifierCitation } from '../../../../src/modules/enterprise_search/adapters/query-citation-verifier';
import {
  CITATION_SWEEP_TASK,
  EVENT_MEMORY_BUDGET,
  EVENT_PAGE,
  KeyValueParkedRecords,
  RecordIndexedSubscriber,
  dropCitationVerifyGroup,
  type RecordIndexedTiming,
  SWEEP_CHECKS_PER_ORG,
  SWEEP_MAX_AGE_MS,
  VIEW_BUDGET,
  VIEW_CONCURRENCY,
  VIEW_MAX_AGE_MS,
  checkOnView,
  checkRecordIndexed,
  citationChecksOn,
  citationsOfMessages,
  configureCitationTriggers,
  createCitationVerificationTask,
  recordIndexedOf,
  resetCitationTriggers,
} from '../../../../src/modules/enterprise_search/services/citation-verification-triggers';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';
import { MessageBrokerType } from '../../../../src/libs/types/messaging.types';

const ORG = 'org-1';
/** Called as the conversation route calls it: inside the viewer's request context. */
const viewed = (citations: VerifierCitation[]): Promise<number> =>
  runWithOrgContext(makeOrgContext({ orgId: ORG, userId: 'u-1', kind: 'user', source: 'jwt' }), () => checkOnView(ORG, citations));
const NOW = 10_000_000_000;

class FakeWriter implements CitationVerificationWriter {
  rows = new Map<string, CitationVerification>();
  orgsRead: string[] = [];

  seed(org: string, citationId: string, checkedAt: number, maxAgeMs: number | null = null): void {
    this.rows.set(`${org}:${citationId}`, {
      citationId, status: 'verified', lastVerifiedAt: new Date(checkedAt), verifiedRevision: null, checks: [],
      policy: { mode: 'on_event', maxAgeMs }, lastAttemptAt: new Date(checkedAt), lastAttemptStatus: 'verified', version: 1,
    });
  }

  async getVerifications(org: string, ids: readonly string[]): Promise<Map<string, CitationVerification>> {
    this.orgsRead.push(currentOrgContext().orgId ?? '');
    return new Map(ids.flatMap((id) => (this.rows.has(`${org}:${id}`) ? [[id, this.rows.get(`${org}:${id}`)!]] : [])));
  }

  async recordVerification(org: string, result: CitationVerificationResult, read: { version: number }): Promise<boolean> {
    const at = new Date(NOW);
    this.rows.set(`${org}:${result.citationId}`, {
      ...result, lastVerifiedAt: at, lastAttemptAt: at, lastAttemptStatus: result.status, version: read.version + 1,
    });
    return true;
  }

  async listVerifications(org: string, page: { after?: string; limit: number }): Promise<CitationVerification[]> {
    expect(currentOrgContext().orgId).to.equal(org);
    return [...this.rows.entries()]
      .filter(([key, row]) => key.startsWith(`${org}:`) && (page.after === undefined || row.citationId > page.after))
      .map(([, row]) => row)
      .sort((a, b) => (a.citationId < b.citationId ? -1 : 1))
      .slice(0, page.limit);
  }

  async deleteVerifications(org: string, ids: readonly string[]): Promise<number> {
    let n = 0;
    for (const id of ids) n += this.rows.delete(`${org}:${id}`) ? 1 : 0;
    return n;
  }
}

class FakeVerifier {
  asked: string[][] = [];
  hold: Promise<void> | null = null;
  failing = false;

  async verify(_org: string, citations: readonly VerifierCitation[]): Promise<CitationVerificationResult[]> {
    this.asked.push(citations.map((c) => c.citationId));
    if (this.hold) await this.hold;
    if (this.failing) throw new Error('query service at 10.0.0.7 refused');
    return citations.map((c) => ({
      citationId: c.citationId, status: 'verified', verifiedRevision: null, checks: [], policy: { mode: 'on_event', maxAgeMs: null },
    }));
  }
}

const cite = (citationId: string, recordId = 'rec-1'): MemoryCitation => ({ citationId, recordId, quote: { exact: 'q' } });

class FakeMemories {
  memories: MemoryEntry[] = [];
  pages: Array<string | undefined> = [];

  async citing(org: string, recordId: string, page: { limit: number; after?: string }): Promise<MemoryEntry[]> {
    expect(currentOrgContext().orgId).to.equal(org);
    this.pages.push(page.after);
    return this.memories
      .filter((m) => m.orgId === org && (m.citations ?? []).some((c) => c.recordId === recordId))
      .filter((m) => page.after === undefined || m.memoryId > page.after)
      .slice(0, page.limit);
  }

  async citationsByIds(org: string, ids: readonly string[]): Promise<MemoryCitation[]> {
    expect(currentOrgContext().orgId).to.equal(org);
    return this.memories.filter((m) => m.orgId === org).flatMap((m) => m.citations ?? []).filter((c) => ids.includes(c.citationId));
  }
}

class FakeParking {
  keys = new Set<string>();
  down = false;

  async park(org: string, record: string): Promise<void> {
    if (this.down) throw new Error('kv down');
    this.keys.add(`${org}/${record}`);
  }

  async parked(org: string, limit: number): Promise<string[]> {
    return [...this.keys].filter((k) => k.startsWith(`${org}/`)).map((k) => k.slice(org.length + 1)).sort().slice(0, limit);
  }

  async unpark(org: string, record: string): Promise<void> {
    this.keys.delete(`${org}/${record}`);
  }
}

const timing = (slept: number[] = []): RecordIndexedTiming => ({
  retryDelaysMs: [1, 2],
  attemptDeadlineMs: 60_000,
  startRetryDelaysMs: [1],
  sleep: async (ms) => {
    slept.push(ms);
  },
});
const recordIndexed = (recordId: string) =>
  ({ value: { eventType: 'recordIndexed', payload: { orgId: ORG, recordId } } }) as never;
const unused = (): never => {
  throw new Error('unused');
};

const memory = (memoryId: string, citations: MemoryCitation[], orgId = ORG): MemoryEntry =>
  ({ memoryId, orgId, citations }) as unknown as MemoryEntry;

describe('MEM-V2-CIT-3b citation verification triggers', () => {
  let writer: FakeWriter;
  let verifier: FakeVerifier;
  let memories: FakeMemories;
  let on: { harness: boolean; memory: boolean };
  let parking: FakeParking;

  beforeEach(() => {
    writer = new FakeWriter();
    verifier = new FakeVerifier();
    memories = new FakeMemories();
    on = { harness: true, memory: true };
    parking = new FakeParking();
    configureCitationTriggers({
      verifier,
      writer: () => writer,
      memories,
      parking,
      harnessOn: async () => on.harness,
      memoryOn: async () => on.memory,
      now: () => NOW,
    });
  });
  afterEach(() => {
    sinon.restore();
    resetCitationTriggers();
  });

  describe('gating', () => {
    it('checks only with the harness and memory on and a verifier to ask; a predicate that fails is off', async () => {
      expect(await citationChecksOn(ORG)).to.equal(true);
      on.harness = false;
      expect(await citationChecksOn(ORG)).to.equal(false);
      on = { harness: true, memory: false };
      expect(await citationChecksOn(ORG)).to.equal(false);
      configureCitationTriggers({ memoryOn: () => Promise.reject(new Error('unreadable')) });
      expect(await citationChecksOn(ORG)).to.equal(false);
      resetCitationTriggers();
      expect(await citationChecksOn(ORG)).to.equal(false); // nothing composed: no verifier, memory off
    });

    it('an org with the harness or memory off gets no view check, no event check and no sweep, rows and all', async () => {
      on.memory = false;
      memories.memories = [memory('m1', [cite('c1')])];
      writer.seed(ORG, 'orphan', 0);
      expect(await viewed([{ citationId: 'c1', recordId: 'r' }])).to.equal(0);
      expect(await checkRecordIndexed(ORG, 'rec-1')).to.equal(0);
      const batch = await createCitationVerificationTask({ listOrgIds: async () => [ORG], storedCitationIds: async () => new Set() })
        .runBatch(ctx({}));
      expect(batch.deleted).to.equal(0);
      expect(verifier.asked).to.deep.equal([]);
      expect(writer.rows.size).to.equal(1);
      expect(memories.pages).to.deep.equal([]);
    });
  });

  describe('on view', () => {
    it('returns at once: the page never waits for the check, which then records its results', async () => {
      let release!: () => void;
      verifier.hold = new Promise((resolve) => {
        release = resolve;
      });
      let done = false;
      const work = viewed([{ citationId: 'c1', recordId: 'r' }]).then((n) => {
        done = true;
        return n;
      });
      await Promise.resolve();
      expect(done).to.equal(false);
      release();
      expect(await work).to.equal(1);
      expect(writer.rows.get(`${ORG}:c1`)?.status).to.equal('verified');
    });

    it('checks at most the budget, never a row checked within the max age; a stale row is checked again', async () => {
      writer.seed(ORG, 'fresh', NOW - VIEW_MAX_AGE_MS + 1);
      writer.seed(ORG, 'stale', NOW - VIEW_MAX_AGE_MS);
      const others = Array.from({ length: VIEW_BUDGET + 5 }, (_, i) => ({ citationId: `n${String(i).padStart(2, '0')}`, recordId: 'r' }));
      await viewed([{ citationId: 'fresh', recordId: 'r' }, { citationId: 'stale', recordId: 'r' }, ...others]);
      expect(verifier.asked).to.have.length(1);
      expect(verifier.asked[0]).to.have.length(VIEW_BUDGET);
      expect(verifier.asked[0]).to.include('stale').and.not.include('fresh');
    });

    it('runs in the request\'s org context, and a call bound to no org checks nothing', async () => {
      expect(await viewed([{ citationId: 'c1', recordId: 'r' }])).to.equal(1);
      expect(writer.orgsRead).to.not.be.empty;
      expect(writer.orgsRead.every((o) => o === ORG)).to.equal(true);
      sinon.stub(Logger.prototype, 'warn');
      expect(await checkOnView(ORG, [{ citationId: 'c2', recordId: 'r' }])).to.equal(0);
      expect(verifier.asked.flat()).to.deep.equal(['c1']);
    });

    it(`at most ${VIEW_CONCURRENCY} view checks run at once in a process; another view checks nothing`, async () => {
      let release!: () => void;
      verifier.hold = new Promise((resolve) => {
        release = resolve;
      });
      const busy = Array.from({ length: VIEW_CONCURRENCY }, (_, i) => viewed([{ citationId: `b${i}`, recordId: 'r' }]));
      expect(await viewed([{ citationId: 'late', recordId: 'r' }])).to.equal(0);
      release();
      await Promise.all(busy);
      expect(verifier.asked.flat()).to.not.include('late');
      expect(await viewed([{ citationId: 'after', recordId: 'r' }])).to.equal(1); // the slots are free again
    });

    it('QA-CIT3b2-3: only the kinds the verifier answers count against the budget; web, live, chat and generated are never sent', async () => {
      const web = Array.from({ length: VIEW_BUDGET }, (_, i) => ({ citationId: `w${i}`, recordId: `https://x/${i}`, citationType: 'web|search', origin: 'WEB_SEARCH' }));
      const others = [
        { citationId: 'live', recordId: 'live:drive:1' },
        { citationId: 'chat', recordId: 's1', sourceKind: 'chat' },
        { citationId: 'gen', recordId: 'g1', sourceKind: 'generated' },
      ];
      expect(await viewed([...web, ...others, { citationId: 'idx', recordId: 'rec-1' }])).to.equal(1);
      expect(verifier.asked).to.deep.equal([['idx']]);
      expect(await viewed(web)).to.equal(0);
      expect(verifier.asked).to.have.length(1); // a page of nothing checkable costs no verifier call
    });

    it('QA-CIT3b2-9: the gate is read before a slot is taken, so views of orgs without checks never hold one', async () => {
      configureCitationTriggers({ harnessOn: (org) => (org === 'slow-org' ? new Promise(() => undefined) : Promise.resolve(true)) });
      for (let i = 0; i < VIEW_CONCURRENCY + 2; i += 1)
        void runWithOrgContext(makeOrgContext({ orgId: 'slow-org', userId: 'u', kind: 'user', source: 'jwt' }), () =>
          checkOnView('slow-org', [{ citationId: `s${i}`, recordId: 'r' }]));
      expect(await viewed([{ citationId: 'mine', recordId: 'r' }])).to.equal(1);
    });

    it('QA-CIT3b2-1: each configuration is a new service: view checks left pending by an earlier one hold none of its slots', async () => {
      verifier.hold = new Promise(() => undefined);
      for (let i = 0; i < VIEW_CONCURRENCY; i += 1) void viewed([{ citationId: `old${i}`, recordId: 'r' }]);
      expect(await viewed([{ citationId: 'blocked', recordId: 'r' }])).to.equal(0); // the old service's slots are all taken
      const fresh = new FakeVerifier();
      configureCitationTriggers({ verifier: fresh });
      expect(await viewed([{ citationId: 'next', recordId: 'r' }])).to.equal(1);
      expect(fresh.asked).to.deep.equal([['next']]);
    });

    it('a failed check is one text-free warning and fails nothing', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn');
      verifier.failing = true;
      expect(await viewed([{ citationId: 'c1', recordId: 'r' }])).to.equal(0);
      const lines = warn.getCalls().filter((c) => c.args[0] === 'citation_verify.view_check_failed');
      expect(lines).to.have.length(1);
      expect(JSON.stringify(lines[0]!.args)).to.not.include('10.0.0.7');
    });

    it('reads a page\'s populated citations as references only, once each, without their content', () => {
      const populated = (id: string) => ({
        citationId: { _id: id, content: 'secret words', citationType: 'vectordb|document', metadata: { recordId: 'r1', blockId: 'b1', orgId: ORG, recordName: 'Plan.pdf' } },
      });
      const citations = citationsOfMessages([{ citations: [populated('c1'), populated('c1')] }, { citations: [{ citationId: 'unpopulated' }] }, {}]);
      expect(citations).to.deep.equal([{ citationId: 'c1', citationType: 'vectordb|document', recordId: 'r1', blockId: 'b1' }]);
    });
  });

  describe('a record indexed', () => {
    it('re-checks the memory citations of that record only, found through citing, page by page', async () => {
      memories.memories = Array.from({ length: EVENT_PAGE + 3 }, (_, i) =>
        memory(`m${String(i).padStart(4, '0')}`, [cite(`c${i}`), cite(`other${i}`, 'rec-2')]));
      memories.memories.push(memory('theirs', [cite('t1')], 'org-2'));
      expect(await checkRecordIndexed(ORG, 'rec-1')).to.equal(EVENT_PAGE + 3);
      expect(memories.pages).to.deep.equal([undefined, `m${String(EVENT_PAGE - 1).padStart(4, '0')}`]);
      const asked = verifier.asked.flat();
      expect(asked).to.have.length(EVENT_PAGE + 3);
      expect(asked.some((id) => id.startsWith('other') || id === 't1')).to.equal(false);
    });

    it(`reads at most ${EVENT_MEMORY_BUDGET} memories of a record per event; the sweep covers the rest`, async () => {
      memories.memories = Array.from({ length: EVENT_MEMORY_BUDGET + 50 }, (_, i) =>
        memory(`m${String(i).padStart(5, '0')}`, [cite(`c${i}`)]));
      expect(await checkRecordIndexed(ORG, 'rec-1')).to.equal(EVENT_MEMORY_BUDGET);
      expect(memories.pages).to.have.length(EVENT_MEMORY_BUDGET / EVENT_PAGE);
    });

    it('the subscriber takes recordIndexed only; malformed and other events are acknowledged at once', async () => {
      expect(recordIndexedOf(JSON.stringify({ eventType: 'recordIndexed', payload: { orgId: ORG, recordId: 'rec-1' } })))
        .to.deep.equal({ orgId: ORG, recordId: 'rec-1' });
      expect(recordIndexedOf({ eventType: 'agentChanged', payload: { orgId: ORG, agentKey: 'a' } })).to.equal(null);
      expect(recordIndexedOf({ eventType: 'recordDeleted', payload: { orgId: ORG, recordId: 'rec-1' } })).to.equal(null);
      expect(recordIndexedOf({ eventType: 'recordIndexed', payload: { orgId: ORG, recordId: '../x' } })).to.equal(null);
      expect(recordIndexedOf('not json')).to.equal(null);
      await new RecordIndexedSubscriber(unused, timing()).handle({ value: 'not json' } as never);
      expect(verifier.asked).to.deep.equal([]);
    });

    it('a failing check is tried again with backoff; still failing, it is parked and only then acknowledged', async () => {
      memories.memories = [memory('m1', [cite('c1')])];
      verifier.failing = true;
      const warn = sinon.stub(Logger.prototype, 'warn');
      const slept: number[] = [];
      await new RecordIndexedSubscriber(unused, timing(slept)).handle(recordIndexed('rec-1'));
      expect(verifier.asked).to.have.length(3);
      expect(slept).to.deep.equal([1, 2]);
      expect(await parking.parked(ORG, 10)).to.deep.equal(['rec-1']);
      const lines = warn.getCalls().filter((c) => c.args[0] === 'citation_verify.indexed_check_parked');
      expect(lines).to.have.length(1);
      expect(JSON.stringify(lines[0]!.args)).to.not.include('10.0.0.7');
    });

    it('a check that recovers on a retry is not parked', async () => {
      memories.memories = [memory('m1', [cite('c1')])];
      let failures = 1;
      const verify = verifier.verify.bind(verifier);
      verifier.verify = async (org, citations) => {
        if (failures-- > 0) throw new Error('down once');
        return verify(org, citations);
      };
      await new RecordIndexedSubscriber(unused, timing()).handle(recordIndexed('rec-1'));
      expect(await parking.parked(ORG, 10)).to.deep.equal([]);
      expect(writer.rows.has(`${ORG}:c1`)).to.equal(true);
    });

    it('an attempt that outlasts its deadline counts as failed, and the record is parked', async () => {
      memories.memories = [memory('m1', [cite('c1')])];
      verifier.hold = new Promise(() => undefined);
      sinon.stub(Logger.prototype, 'warn');
      await new RecordIndexedSubscriber(unused, { ...timing(), attemptDeadlineMs: 1 }).handle(recordIndexed('rec-1'));
      expect(await parking.parked(ORG, 10)).to.deep.equal(['rec-1']);
    });

    it('a park the store refuses throws, so the broker delivers the event again: an outage is never acknowledged', async () => {
      memories.memories = [memory('m1', [cite('c1')])];
      verifier.failing = true;
      parking.down = true;
      let thrown: unknown;
      try {
        await new RecordIndexedSubscriber(unused, timing()).handle(recordIndexed('rec-1'));
      } catch (error) {
        thrown = error;
      }
      expect(thrown).to.be.instanceOf(Error);
      configureCitationTriggers({ parking: null });
      verifier.failing = true;
      thrown = undefined;
      try {
        await new RecordIndexedSubscriber(unused, timing()).handle(recordIndexed('rec-1'));
      } catch (error) {
        thrown = error;
      }
      expect(thrown).to.be.instanceOf(Error);
    });

    it('a start that fails is tried again with backoff until it starts, and a stop ends the tries', async () => {
      sinon.stub(Logger.prototype, 'warn');
      let tries = 0;
      const consumer = { connect: async () => undefined, subscribe: async () => undefined, consume: async () => undefined, isConnected: () => false };
      const slept: number[] = [];
      const subscriber = new RecordIndexedSubscriber(() => {
        tries += 1;
        if (tries < 3) throw new Error('broker away');
        return consumer as never;
      }, { ...timing(slept), startRetryDelaysMs: [10, 20] });
      await subscriber.startWithRetry();
      expect(tries).to.equal(3);
      expect(slept).to.deep.equal([10, 20]);
      const never = new RecordIndexedSubscriber(() => { throw new Error('broker away'); }, {
        ...timing(), sleep: async () => { await never.stop(); },
      });
      await never.startWithRetry(); // ends once stopped
    });
  });

  describe('the sweep', () => {
    const task = (orgs = [ORG], stored = new Set<string>()) =>
      createCitationVerificationTask({ listOrgIds: async () => orgs, storedCitationIds: async (_org, ids) => new Set(ids.filter((id) => stored.has(id))) });

    it('deletes rows no citation holds, keeps answer rows, re-checks only stale memory rows, by its injected clock', async () => {
      memories.memories = [memory('m1', [cite('mem-fresh'), cite('mem-stale'), cite('mem-own-age')])];
      writer.seed(ORG, 'mem-fresh', NOW - SWEEP_MAX_AGE_MS + 1);
      writer.seed(ORG, 'mem-stale', NOW - SWEEP_MAX_AGE_MS);
      writer.seed(ORG, 'mem-own-age', NOW - 1000, 1000);
      const answer = 'aaaaaaaaaaaaaaaaaaaaaaaa';
      writer.seed(ORG, answer, 0);
      writer.seed(ORG, 'orphan', NOW);
      const batch = await task([ORG], new Set([answer])).runBatch(ctx({}));
      expect(batch.deleted).to.equal(1);
      expect([...writer.rows.keys()].sort()).to.deep.equal([`${ORG}:${answer}`, `${ORG}:mem-fresh`, `${ORG}:mem-own-age`, `${ORG}:mem-stale`]);
      expect(verifier.asked).to.deep.equal([['mem-own-age', 'mem-stale']]);
      expect(batch.cursor).to.deep.equal({ orgIds: [ORG], orgIndex: 1 });
    });

    it('checks at most the per-org budget in a pass, then goes on to the next org; the next pass reaches the rest', async () => {
      const ids = Array.from({ length: SWEEP_CHECKS_PER_ORG + 10 }, (_, i) => `m${String(i).padStart(4, '0')}`);
      memories.memories = [memory('m', ids.map((id) => cite(id)))];
      for (const id of ids) writer.seed(ORG, id, 0);
      const first = await task([ORG, 'org-2']).runBatch(ctx({}));
      expect(verifier.asked.flat()).to.have.length(SWEEP_CHECKS_PER_ORG);
      expect(first.skipped).to.equal(10);
      expect(first.cursor).to.deep.equal({ orgIds: [ORG, 'org-2'], orgIndex: 1 });
      verifier.asked = [];
      await task([ORG]).runBatch(ctx({}));
      expect(verifier.asked.flat()).to.deep.equal(ids.slice(SWEEP_CHECKS_PER_ORG));
    });

    it('resumes from its cursor: a full page continues the same org after the last row read', async () => {
      memories.memories = [];
      for (let i = 0; i < 205; i += 1) writer.seed(ORG, `o${String(i).padStart(4, '0')}`, NOW);
      const first = await task().runBatch(ctx({}));
      expect(first).to.include({ more: true, deleted: 200 });
      expect(first.cursor).to.deep.equal({ orgIds: [ORG], orgIndex: 0, after: 'o0199', checked: 0 });
      const second = await task().runBatch(ctx(first.cursor!));
      expect(second.deleted).to.equal(5);
      expect(second.cursor).to.deep.equal({ orgIds: [ORG], orgIndex: 1 });
      const done = await task().runBatch(ctx(second.cursor!));
      expect(done).to.include({ more: false });
      expect(done.cursor).to.deep.equal({});
    });

    it('QA-CIT3b2-7: the per-org budget is carried across pages: a second page checks only what the first left', async () => {
      const ids = Array.from({ length: 260 }, (_, i) => `m${String(i).padStart(4, '0')}`);
      memories.memories = [memory('m', ids.map((id) => cite(id)))];
      // 60 stale rows on each of the two pages, the rest fresh.
      ids.forEach((id, i) => writer.seed(ORG, id, (i < 60 || (i >= 200 && i < 260)) ? 0 : NOW));
      const first = await task([ORG]).runBatch(ctx({}));
      expect(verifier.asked.flat()).to.have.length(60);
      expect(first.cursor).to.deep.include({ orgIndex: 0, checked: 60 });
      verifier.asked = [];
      const second = await task([ORG]).runBatch(ctx(first.cursor!));
      expect(verifier.asked.flat()).to.deep.equal(ids.slice(200, 200 + SWEEP_CHECKS_PER_ORG - 60));
      expect(second.cursor).to.deep.equal({ orgIds: [ORG], orgIndex: 1 });
    });

    it('QA-CIT3b2-4: an org\'s pass first checks its parked records again; a check that passes unparks, one that fails stays', async () => {
      memories.memories = [memory('m1', [cite('c1', 'rec-ok'), cite('c2', 'rec-bad')])];
      await parking.park(ORG, 'rec-ok');
      await parking.park(ORG, 'rec-bad');
      const verify = verifier.verify.bind(verifier);
      verifier.verify = async (org, citations) => {
        if (citations.some((c) => c.citationId === 'c2')) throw new Error('still down');
        return verify(org, citations);
      };
      sinon.stub(Logger.prototype, 'warn');
      const batch = await task().runBatch(ctx({}));
      expect(await parking.parked(ORG, 10)).to.deep.equal(['rec-bad']);
      expect(writer.rows.has(`${ORG}:c1`)).to.equal(true);
      expect(batch.failed).to.equal(1);
    });

    it('an outage of the memory store fails the batch and deletes nothing: an outage is not an absence', async () => {
      memories.memories = [memory('m1', [cite('held')])];
      writer.seed(ORG, 'held', 0);
      writer.seed(ORG, 'orphan', 0);
      memories.citationsByIds = async () => {
        throw new Error('memory store down');
      };
      let thrown: unknown;
      try {
        await task().runBatch(ctx({}));
      } catch (error) {
        thrown = error;
      }
      expect(thrown).to.be.instanceOf(Error);
      expect(writer.rows.size).to.equal(2);
    });

    it('is available only with the harness switched on', () => {
      const env = process.env.AGENT_HARNESS_WORKER_ENABLED;
      try {
        process.env.AGENT_HARNESS_WORKER_ENABLED = 'false';
        expect(createCitationVerificationTask().available()).to.equal(false);
        process.env.AGENT_HARNESS_WORKER_ENABLED = 'true';
        expect(createCitationVerificationTask().available()).to.equal(true); // the test store is MongoDB
      } finally {
        if (env === undefined) delete process.env.AGENT_HARNESS_WORKER_ENABLED;
        else process.env.AGENT_HARNESS_WORKER_ENABLED = env;
      }
    });

    it('in dry run deletes nothing and checks nothing, and counts what it would delete', async () => {
      memories.memories = [memory('m1', [cite('mem-stale')])];
      writer.seed(ORG, 'mem-stale', 0);
      writer.seed(ORG, 'orphan', 0);
      const batch = await task().runBatch(ctx({}, true));
      expect(batch.deleted).to.equal(1);
      expect(writer.rows.size).to.equal(2);
      expect(verifier.asked).to.deep.equal([]);
    });

    it('is a leased janitor task named for the janitor', () => {
      expect(task()).to.include({ name: CITATION_SWEEP_TASK, leased: true });
    });
  });
});

describe('MEM-V2-CIT-3b parked records and the switched-off group', () => {
  afterEach(() => sinon.restore());

  it('KeyValueParkedRecords keeps one key per org and record, lists an org\'s only, and unparks', async () => {
    const store = new Map<string, unknown>();
    const kv = {
      set: async (key: string, value: unknown) => void store.set(key, value),
      delete: async (key: string) => void store.delete(key),
      listKeysInDirectory: async (dir: string) => [...store.keys()].filter((k) => k.startsWith(dir)),
    };
    const lot = new KeyValueParkedRecords(kv as never, () => 42);
    await lot.park('o1', 'r2');
    await lot.park('o1', 'r1');
    await lot.park('o2', 'r9');
    expect(await lot.parked('o1', 10)).to.deep.equal(['r1', 'r2']);
    expect(await lot.parked('o1', 1)).to.deep.equal(['r1']);
    expect(store.get('/services/citationVerify/parked/o1/r1')).to.deep.equal({ parkedAt: 42 });
    await lot.unpark('o1', 'r1');
    expect(await lot.parked('o1', 10)).to.deep.equal(['r2']);
  });

  it('switched off, the citation-verify group is dropped on PostgreSQL, where it would keep collecting deliveries', async () => {
    const dropGroup = sinon.stub().resolves();
    await dropCitationVerifyGroup(MessageBrokerType.POSTGRES, () => ({ dropGroup }));
    expect(dropGroup.calledOnceWithExactly('citation-verify', 'entity-events')).to.equal(true);
    dropGroup.resetHistory();
    await dropCitationVerifyGroup(MessageBrokerType.KAFKA, () => ({ dropGroup }));
    await dropCitationVerifyGroup(MessageBrokerType.REDIS, () => ({ dropGroup }));
    expect(dropGroup.called).to.equal(false);
  });
});

function ctx(cursor: Record<string, unknown>, dryRun = false): JanitorContext {
  return {
    cursor,
    now: new Date(NOW),
    task: { enabled: true, dryRun },
    attempts: { blocked: () => false, fail: () => undefined, succeed: () => undefined } as never,
    settings: {} as never,
    logger: Logger.getInstance({ service: 'test' }),
  };
}
