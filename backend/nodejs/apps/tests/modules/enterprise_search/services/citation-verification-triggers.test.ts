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
  EVENT_PAGE,
  RecordIndexedSubscriber,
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

const memory = (memoryId: string, citations: MemoryCitation[], orgId = ORG): MemoryEntry =>
  ({ memoryId, orgId, citations }) as unknown as MemoryEntry;

describe('MEM-V2-CIT-3b citation verification triggers', () => {
  let writer: FakeWriter;
  let verifier: FakeVerifier;
  let memories: FakeMemories;
  let on: { harness: boolean; memory: boolean };

  beforeEach(() => {
    writer = new FakeWriter();
    verifier = new FakeVerifier();
    memories = new FakeMemories();
    on = { harness: true, memory: true };
    configureCitationTriggers({
      verifier,
      writer: () => writer,
      memories,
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
      const others = Array.from({ length: VIEW_BUDGET + 5 }, (_, i) => ({ citationId: `n${String(i).padStart(2, '0')}` }));
      await viewed([{ citationId: 'fresh' }, { citationId: 'stale' }, ...others]);
      expect(verifier.asked).to.have.length(1);
      expect(verifier.asked[0]).to.have.length(VIEW_BUDGET);
      expect(verifier.asked[0]).to.include('stale').and.not.include('fresh');
    });

    it('runs in the request\'s org context, and a call bound to no org checks nothing', async () => {
      expect(await viewed([{ citationId: 'c1' }])).to.equal(1);
      expect(writer.orgsRead).to.not.be.empty;
      expect(writer.orgsRead.every((o) => o === ORG)).to.equal(true);
      sinon.stub(Logger.prototype, 'warn');
      expect(await checkOnView(ORG, [{ citationId: 'c2' }])).to.equal(0);
      expect(verifier.asked.flat()).to.deep.equal(['c1']);
    });

    it(`at most ${VIEW_CONCURRENCY} view checks run at once in a process; another view checks nothing`, async () => {
      let release!: () => void;
      verifier.hold = new Promise((resolve) => {
        release = resolve;
      });
      const busy = Array.from({ length: VIEW_CONCURRENCY }, (_, i) => viewed([{ citationId: `b${i}` }]));
      expect(await viewed([{ citationId: 'late' }])).to.equal(0);
      release();
      await Promise.all(busy);
      expect(verifier.asked.flat()).to.not.include('late');
      expect(await viewed([{ citationId: 'after' }])).to.equal(1); // the slots are free again
    });

    it('a failed check is one text-free warning and fails nothing', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn');
      verifier.failing = true;
      expect(await viewed([{ citationId: 'c1' }])).to.equal(0);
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

    it('the subscriber takes recordIndexed only, and a failed check is logged and acknowledged', async () => {
      expect(recordIndexedOf(JSON.stringify({ eventType: 'recordIndexed', payload: { orgId: ORG, recordId: 'rec-1' } })))
        .to.deep.equal({ orgId: ORG, recordId: 'rec-1' });
      expect(recordIndexedOf({ eventType: 'agentChanged', payload: { orgId: ORG, agentKey: 'a' } })).to.equal(null);
      expect(recordIndexedOf({ eventType: 'recordDeleted', payload: { orgId: ORG, recordId: 'rec-1' } })).to.equal(null);
      expect(recordIndexedOf({ eventType: 'recordIndexed', payload: { orgId: ORG, recordId: '../x' } })).to.equal(null);
      expect(recordIndexedOf('not json')).to.equal(null);
      memories.memories = [memory('m1', [cite('c1')])];
      verifier.failing = true;
      const warn = sinon.stub(Logger.prototype, 'warn');
      const subscriber = new RecordIndexedSubscriber(() => { throw new Error('unused'); });
      await subscriber.handle({ value: { eventType: 'recordIndexed', payload: { orgId: ORG, recordId: 'rec-1' } } } as never);
      expect(warn.getCalls().filter((c) => c.args[0] === 'citation_verify.indexed_check_failed')).to.have.length(1);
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
