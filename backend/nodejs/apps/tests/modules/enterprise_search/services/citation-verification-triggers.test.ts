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
  CheckedCitationResult,
  CitationVerification,
  CitationVerificationResult,
  CitationVerificationWriter,
  VerificationBasis,
} from '../../../../src/libs/repositories/citation-verification';
import type { MemoryCitation, MemoryEntry } from '../../../../src/modules/agent-harness/domain/memory';
import type { VerifierCitation } from '../../../../src/modules/enterprise_search/adapters/query-citation-verifier';
import {
  CITATION_SWEEP_TASK,
  EVENT_MEMORY_BUDGET,
  EVENT_PAGE,
  EVENT_ABORT_GRACE_MS,
  EVENT_ATTEMPT_DEADLINE_MS,
  EVENT_PARK_DEADLINE_MS,
  EVENT_RETRY_DELAYS_MS,
  KeyValueParkedRecords,
  PARKED_PER_PASS,
  PARKED_TTL_MS,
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
import { CITATION_VERIFY_LIVENESS_MS } from '../../../../src/libs/services/message-broker.factory';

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
    if ((this.rows.get(`${org}:${result.citationId}`)?.version ?? 0) !== read.version) return false;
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
  inFlight = 0;
  peak = 0;

  async verify(_org: string, citations: readonly VerifierCitation[], signal?: AbortSignal): Promise<CheckedCitationResult[]> {
    this.asked.push(citations.map((c) => c.citationId));
    this.inFlight += 1;
    this.peak = Math.max(this.peak, this.inFlight);
    try {
      // As the real client: an aborted call stops at once.
      if (this.hold)
        await Promise.race([
          this.hold,
          new Promise<never>((_r, reject) => signal?.addEventListener('abort', () => reject(new Error('aborted')), { once: true })),
        ]);
    } finally {
      this.inFlight -= 1;
    }
    if (this.failing) throw new Error('query service at 10.0.0.7 refused');
    return citations.map((c) => ({
      citationId: c.citationId, status: 'verified', verifiedRevision: null, checks: [], policy: { mode: 'on_event', maxAgeMs: null },
      basis: c['verificationBasis'] as VerificationBasis, // handed back as sent, like the real verifier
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

/** The key-value calls the parking lot makes, in memory; `down` refuses them, `hang` never answers a `set`. */
class MemKv {
  map = new Map<string, unknown>();
  down = false;
  hang = false;

  async set(key: string, value: unknown): Promise<void> {
    if (this.down) throw new Error('kv down');
    if (this.hang) await new Promise(() => undefined);
    this.map.set(key, value);
  }

  async delete(key: string): Promise<void> {
    if (this.down) throw new Error('kv down');
    this.map.delete(key);
  }

  async listKeysInDirectory(dir: string): Promise<string[]> {
    if (this.down) throw new Error('kv down');
    return [...this.map.keys()].filter((k) => k.startsWith(dir));
  }
}

const timing = (slept: number[] = []): RecordIndexedTiming => ({
  retryDelaysMs: [1, 2],
  attemptDeadlineMs: 60_000,
  abortGraceMs: 1_000,
  parkDeadlineMs: 60_000,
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
  let kv: MemKv;
  let parking: KeyValueParkedRecords;
  const parkedIds = async (): Promise<string[]> => (await parking.parked(ORG, 100)).map((r) => r.recordId);

  beforeEach(() => {
    writer = new FakeWriter();
    verifier = new FakeVerifier();
    memories = new FakeMemories();
    on = { harness: true, memory: true };
    kv = new MemKv();
    parking = new KeyValueParkedRecords(kv as never, () => NOW);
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

  it('a result lands only on the row its check started from, for a view, an indexing event and the sweep', async () => {
    const newer = NOW - 1;
    memories.memories = [memory('m1', [cite('c1')])];
    const task = createCitationVerificationTask({
      listOrgIds: async () => [ORG],
      storedCitationIds: async () => new Set(),
      available: () => true,
    });
    const sweep = () =>
      task.runBatch({ cursor: {}, now: new Date(NOW), task: { dryRun: false }, logger: Logger.getInstance() } as unknown as JanitorContext);
    for (const [what, check] of [
      ['view', () => viewed([cite('c1') as never])],
      ['indexed', () => checkRecordIndexed(ORG, 'rec-1')],
      ['sweep', sweep],
    ] as const) {
      writer.rows.clear();
      writer.seed(ORG, 'c1', 0);
      verifier.asked = [];
      let release = (): void => undefined;
      verifier.hold = new Promise((resolve) => (release = resolve));
      const running = check();
      while (verifier.asked.length === 0) await new Promise((resolve) => setImmediate(resolve));
      // Another check records its own result while this one is still reading the source.
      writer.seed(ORG, 'c1', newer);
      const row = { ...writer.rows.get(`${ORG}:c1`)!, version: 2, status: 'changed' as const };
      writer.rows.set(`${ORG}:c1`, row);
      release();
      await running;
      expect(writer.rows.get(`${ORG}:c1`), what).to.deep.equal(row);
    }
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
      expect(await parkedIds()).to.deep.equal(['rec-1']);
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
      expect(await parkedIds()).to.deep.equal([]);
      expect(writer.rows.has(`${ORG}:c1`)).to.equal(true);
    });

    it('an attempt that outlasts its deadline counts as failed, and the record is parked', async () => {
      memories.memories = [memory('m1', [cite('c1')])];
      verifier.hold = new Promise(() => undefined);
      sinon.stub(Logger.prototype, 'warn');
      await new RecordIndexedSubscriber(unused, { ...timing(), attemptDeadlineMs: 1, abortGraceMs: 1 }).handle(recordIndexed('rec-1'));
      expect(await parkedIds()).to.deep.equal(['rec-1']);
    });

    it('QA-CIT3b3-4: an attempt past its deadline is aborted before the next starts: a slow verifier has at most one check in flight', async () => {
      memories.memories = [memory('m1', [cite('c1')])];
      verifier.hold = new Promise(() => undefined);
      sinon.stub(Logger.prototype, 'warn');
      await new RecordIndexedSubscriber(unused, { ...timing(), attemptDeadlineMs: 5 }).handle(recordIndexed('rec-1'));
      expect(verifier.asked).to.have.length(3);
      expect(verifier.peak).to.equal(1);
      expect(await parkedIds()).to.deep.equal(['rec-1']);
    });

    it('QA-CIT3b3-5: a park that hangs is bounded like an attempt: the handler throws, so the broker delivers again', async () => {
      memories.memories = [memory('m1', [cite('c1')])];
      verifier.failing = true;
      kv.hang = true;
      let thrown: unknown;
      try {
        await new RecordIndexedSubscriber(unused, { ...timing(), parkDeadlineMs: 5 }).handle(recordIndexed('rec-1'));
      } catch (error) {
        thrown = error;
      }
      expect(thrown).to.be.instanceOf(Error);
    });

    it('the whole handler, park included, fits inside the consumer\'s liveness', () => {
      const attempts = EVENT_RETRY_DELAYS_MS.length + 1;
      const worst = attempts * (EVENT_ATTEMPT_DEADLINE_MS + EVENT_ABORT_GRACE_MS) +
        EVENT_RETRY_DELAYS_MS.reduce((a, b) => a + b, 0) + EVENT_PARK_DEADLINE_MS;
      expect(worst).to.be.below(CITATION_VERIFY_LIVENESS_MS);
    });

    it('a park the store refuses throws, so the broker delivers the event again: an outage is never acknowledged', async () => {
      memories.memories = [memory('m1', [cite('c1')])];
      verifier.failing = true;
      kv.down = true;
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

    it('a stop ends a start-retry wait at once, not when the wait would have run out', async () => {
      sinon.stub(Logger.prototype, 'warn');
      // The real timing: the first wait after a failed start is a second.
      const subscriber = new RecordIndexedSubscriber(() => { throw new Error('broker away'); });
      let ended = false;
      const loop = subscriber.startWithRetry().then(() => { ended = true; });
      await new Promise((resolve) => setImmediate(resolve));
      await subscriber.stop();
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(ended, 'the retry loop outlived its stop').to.equal(true);
      await loop;
    });

    it('a start that a stop overtakes disconnects its consumer instead of keeping it', async () => {
      let connected = false;
      let release: () => void = () => undefined;
      const disconnect = sinon.stub().callsFake(async () => { connected = false; });
      const consumer = {
        connect: () => new Promise<void>((resolve) => { release = () => { connected = true; resolve(); }; }),
        subscribe: async () => undefined,
        consume: async () => undefined,
        isConnected: () => connected,
        disconnect,
      };
      const subscriber = new RecordIndexedSubscriber(() => consumer as never, timing());
      const loop = subscriber.startWithRetry();
      await subscriber.stop();
      release();
      await loop;
      expect(disconnect.calledOnce, 'the consumer a stop overtook is disconnected').to.equal(true);
      expect(connected).to.equal(false);
    });

    it('a start that fails after connecting disconnects that consumer before the next attempt', async () => {
      sinon.stub(Logger.prototype, 'warn');
      const made: Array<{ connected: boolean; disconnect: sinon.SinonStub }> = [];
      const subscriber = new RecordIndexedSubscriber(() => {
        const consumer = {
          connected: false,
          connect: async () => { consumer.connected = true; },
          subscribe: async () => { if (made.length === 1) throw new Error('subscribe refused'); },
          consume: async () => undefined,
          isConnected: () => consumer.connected,
          disconnect: sinon.stub().callsFake(async () => { consumer.connected = false; }),
        };
        made.push(consumer);
        return consumer as never;
      }, timing());
      await subscriber.startWithRetry();
      expect(made).to.have.length(2);
      expect(made[0]!.disconnect.calledOnce, 'the failed start keeps no connection').to.equal(true);
      expect(made[0]!.connected).to.equal(false);
      expect(made[1]!.disconnect.called, 'the started consumer is kept').to.equal(false);
      await subscriber.stop();
    });

    it('a failed start reports its own error when the disconnect fails too', async () => {
      const consumer = {
        connect: async () => undefined,
        subscribe: async () => { throw new Error('subscribe refused'); },
        consume: async () => undefined,
        isConnected: () => true,
        disconnect: sinon.stub().rejects(new Error('disconnect failed')),
      };
      const subscriber = new RecordIndexedSubscriber(() => consumer as never, timing());
      let thrown: unknown;
      try { await subscriber.start(); } catch (error) { thrown = error; }
      expect((thrown as Error).message).to.equal('subscribe refused');
      expect(consumer.disconnect.calledOnce).to.equal(true);
    });

    it('a start that fails after a stop reports nothing and is not tried again', async () => {
      const warn = sinon.stub(Logger.prototype, 'warn');
      let tries = 0;
      let fail: (error: Error) => void = () => undefined;
      const consumer = {
        connect: () => new Promise<void>((_resolve, reject) => { fail = reject; }),
        isConnected: () => false,
      };
      const subscriber = new RecordIndexedSubscriber(() => { tries += 1; return consumer as never; }, timing());
      const loop = subscriber.startWithRetry();
      await subscriber.stop();
      fail(new Error('broker away'));
      await loop;
      expect(tries).to.equal(1);
      expect(warn.args.map(([message]) => message)).to.not.include('citation_verify.indexed_events_not_started');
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
      expect(await parkedIds()).to.deep.equal(['rec-bad']);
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

    it('QA-CIT3b3-2: parked records rotate: records that keep failing go to the back, and the others are reached', async () => {
      let now = 1_000;
      parking = new KeyValueParkedRecords(kv as never, () => now);
      configureCitationTriggers({ parking });
      const bad = Array.from({ length: PARKED_PER_PASS }, (_, i) => `a${String(i).padStart(2, '0')}`);
      memories.memories = [...bad, 'zz-good'].map((r, i) => memory(`m${i}`, [cite(`c-${r}`, r)]));
      for (const r of [...bad, 'zz-good']) await parking.park(ORG, r);
      const verify = verifier.verify.bind(verifier);
      verifier.verify = async (org, citations, signal) => {
        if (citations.some((c) => String(c.recordId).startsWith('a'))) throw new Error('down for this record');
        return verify(org, citations, signal);
      };
      sinon.stub(Logger.prototype, 'warn');
      for (let pass = 0; pass < 3; pass += 1) {
        now += 1_000;
        await task().runBatch(ctx({}));
      }
      expect(verifier.asked.flat()).to.include('c-zz-good');
      expect(await parkedIds()).to.not.include('zz-good');
      expect(await parkedIds()).to.have.length(PARKED_PER_PASS);
    });

    it('QA-CIT3b3-11: an org\'s parked records are retried once a pass, on its first page only', async () => {
      const ids = Array.from({ length: 205 }, (_, i) => `o${String(i).padStart(4, '0')}`);
      for (const id of ids) writer.seed(ORG, id, NOW);
      memories.memories = [memory('p', [cite('c-parked', 'rec-parked')])];
      await parking.park(ORG, 'rec-parked');
      const verify = verifier.verify.bind(verifier);
      let parkedChecks = 0;
      verifier.verify = async (org, citations, signal) => {
        if (citations.some((c) => c.recordId === 'rec-parked')) {
          parkedChecks += 1;
          throw new Error('still down');
        }
        return verify(org, citations, signal);
      };
      sinon.stub(Logger.prototype, 'warn');
      const first = await task().runBatch(ctx({}));
      await task().runBatch(ctx(first.cursor!));
      expect(parkedChecks).to.equal(1);
    });

    it('a parked record whose re-check fails stays parked, even when its attempt cannot be written', async () => {
      memories.memories = [memory('p', [cite('c-parked', 'rec-parked')])];
      await parking.park(ORG, 'rec-parked');
      verifier.verify = async () => {
        kv.down = true;
        throw new Error('still down');
      };
      sinon.stub(Logger.prototype, 'warn');
      await task().runBatch(ctx({})).catch(() => undefined);
      kv.down = false;
      expect(await parkedIds()).to.deep.equal(['rec-parked']);
    });

    it('an org whose checks are off leaves its parked records unread and in place', async () => {
      on.memory = false;
      await parking.park(ORG, 'rec-1');
      const listed = sinon.spy(kv, 'listKeysInDirectory');
      await task().runBatch(ctx({}));
      expect(listed.called).to.equal(false);
      expect(kv.map.size).to.equal(1);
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

  it('KeyValueParkedRecords lists an org\'s own records, least recently attempted first, and unparks exactly what it read', async () => {
    const kv = new MemKv();
    let now = 100;
    const lot = new KeyValueParkedRecords(kv as never, () => now);
    await lot.park('o1', 'r2');
    now = 200;
    await lot.park('o1', 'r1');
    await lot.park('o2', 'r9');
    expect((await lot.parked('o1', 10)).map((r) => r.recordId)).to.deep.equal(['r2', 'r1']);
    expect((await lot.parked('o1', 1)).map((r) => r.recordId)).to.deep.equal(['r2']);
    // r2 fails again: to the back of the queue
    now = 300;
    await lot.attempted('o1', (await lot.parked('o1', 1))[0]!);
    expect((await lot.parked('o1', 10)).map((r) => r.recordId)).to.deep.equal(['r1', 'r2']);
    await lot.unpark('o1', (await lot.parked('o1', 1))[0]!);
    expect((await lot.parked('o1', 10)).map((r) => r.recordId)).to.deep.equal(['r2']);
    expect((await lot.parked('o2', 10)).map((r) => r.recordId)).to.deep.equal(['r9']);
  });

  it('QA-CIT3b3-3: an unpark never removes a park written after the read', async () => {
    const kv = new MemKv();
    let now = 1;
    const lot = new KeyValueParkedRecords(kv as never, () => now);
    await lot.park('o1', 'r1');
    const read = (await lot.parked('o1', 10))[0]!;
    now = 2;
    await lot.park('o1', 'r1'); // a newer recordIndexed failed and parked the record again
    await lot.unpark('o1', read);
    expect((await lot.parked('o1', 10)).map((r) => [r.recordId, r.parkedAt])).to.deep.equal([['r1', 2]]);
  });

  it(`QA-CIT3b3-6: a park older than ${PARKED_TTL_MS / 86_400_000} days is dropped, and keys of other shapes are never read as records`, async () => {
    const kv = new MemKv();
    let now = 1_000;
    const lot = new KeyValueParkedRecords(kv as never, () => now);
    await lot.park('o1', 'old');
    now = 1_000 + PARKED_TTL_MS + 1;
    await lot.park('o1', 'fresh');
    kv.map.set('/services/citationVerify/parked/o1/../x/1.1.0011223344556677', 1);
    kv.map.set('/services/citationVerify/parked/o1/r3', 1);
    expect((await lot.parked('o1', 10)).map((r) => r.recordId)).to.deep.equal(['fresh']);
    expect([...kv.map.keys()].some((k) => k.includes('/old/'))).to.equal(false);
  });

  it('a failed retry keeps the latest park time, so a record parked again for newer content keeps its full TTL', async () => {
    const kv = new MemKv();
    const day = 86_400_000;
    let now = 1_000;
    const lot = new KeyValueParkedRecords(kv as never, () => now);
    await lot.park('o1', 'r1');
    now += 6 * day;
    await lot.park('o1', 'r1'); // newer content indexed; its check failed and parked the record again
    await lot.attempted('o1', (await lot.parked('o1', 10))[0]!);
    now += day + 1; // past the first park's TTL, one day after the newer park
    expect((await lot.parked('o1', 10)).map((r) => [r.recordId, r.parkedAt])).to.deep.equal([['r1', 1_000 + 6 * day]]);
  });

  it('switched off, the citation-verify group is dropped on PostgreSQL, where it would keep collecting deliveries', async () => {
    const dropIdleGroup = sinon.stub().resolves(true);
    expect(await dropCitationVerifyGroup(MessageBrokerType.POSTGRES, () => ({ dropIdleGroup }))).to.equal(true);
    expect(dropIdleGroup.calledOnceWithExactly('citation-verify', 'entity-events')).to.equal(true);
    dropIdleGroup.resetHistory();
    await dropCitationVerifyGroup(MessageBrokerType.KAFKA, () => ({ dropIdleGroup }));
    await dropCitationVerifyGroup(MessageBrokerType.REDIS, () => ({ dropIdleGroup }));
    expect(dropIdleGroup.called).to.equal(false);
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
