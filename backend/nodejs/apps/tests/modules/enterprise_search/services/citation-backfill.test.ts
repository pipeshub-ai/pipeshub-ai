/**
 * MEM-V2-CIT-5: the citation backfill fills `blockId` and `blockHash` on older answer citations where the query service
 * finds their block, leaves every other citation as it is, never writes a verification row, and marks an org done.
 */
import { expect } from 'chai';
import sinon from 'sinon';
import { currentOrgContext } from '../../../../src/libs/context/orgContext';
import { Logger } from '../../../../src/libs/services/logger.service';
import type { JanitorContext } from '../../../../src/libs/services/janitor/types';
import type {
  CitationBlockFill,
  CitationDto,
} from '../../../../src/libs/repositories/conversation/types';
import type { CitationVerificationWriter } from '../../../../src/libs/repositories/citation-verification';
import type { VerifierCitation } from '../../../../src/modules/enterprise_search/adapters/query-citation-verifier';
import {
  BACKFILL_PAGE,
  CITATION_BACKFILL_TASK,
  createCitationBackfillTask,
} from '../../../../src/modules/enterprise_search/services/citation-backfill';
import {
  configureCitationTriggers,
  resetCitationTriggers,
} from '../../../../src/modules/enterprise_search/services/citation-verification-triggers';
import { CITATION_BACKFILL_DONE_PREFIX } from '../../../../src/libs/utils/citation-parked-keys';
import { NODE_JANITOR_TASKS } from '../../../../src/libs/janitor/data-retention';

const ORG = 'a'.repeat(24);
const OTHER = 'b'.repeat(24);
const NOW = 1_800_000_000_000;
const id = (n: number): string => n.toString(16).padStart(24, '0');

const legacy = (
  n: number,
  over: Record<string, unknown> = {},
): CitationDto => ({
  _id: id(n),
  content: 'chunk',
  chunkIndex: 0,
  citationType: 'vectordb|document',
  metadata: {
    orgId: ORG,
    recordId: 'r1',
    blockNum: [n + 1],
    blockType: 'text',
    blockText: `text ${String(n)}`,
    mimeType: 'text/plain',
    ...over,
  },
});

class Repo {
  rows: CitationDto[] = [];
  fills: CitationBlockFill[][] = [];
  orgsRead: Array<string | null | undefined> = [];

  async citationsAfter(
    orgId: string,
    page: { after?: string; limit: number },
  ): Promise<CitationDto[]> {
    this.orgsRead.push(currentOrgContext()?.orgId);
    return this.rows
      .filter(
        (r) =>
          r.metadata.orgId === orgId &&
          (page.after === undefined || r._id > page.after),
      )
      .slice(0, page.limit);
  }

  async fillCitationBlocks(
    orgId: string,
    fills: readonly CitationBlockFill[],
  ): Promise<number> {
    this.fills.push([...fills]);
    let written = 0;
    for (const f of fills) {
      const row = this.rows.find(
        (r) => r._id === f.citationId && r.metadata.orgId === orgId,
      );
      if (row && !('blockId' in row.metadata)) {
        Object.assign(row.metadata, {
          blockId: f.blockId,
          ...(f.blockHash && { blockHash: f.blockHash }),
        });
        written += 1;
      }
    }
    return written;
  }
}

class Kv {
  map = new Map<string, unknown>();
  async get<T>(key: string): Promise<T | null> {
    return (this.map.get(key) as T | undefined) ?? null;
  }
  async set(key: string, value: string): Promise<void> {
    this.map.set(key, value);
  }
}

/** The query service: finds the block of every citation whose text starts with "text", and records what it was sent. */
class Locator {
  asked: VerifierCitation[][] = [];
  down = false;
  async locateBlocks(
    _orgId: string,
    citations: readonly VerifierCitation[],
  ): Promise<CitationBlockFill[]> {
    this.asked.push([...citations]);
    if (this.down) throw new Error('query service down: SECRET');
    return citations
      .filter(
        (c) =>
          typeof c.blockText === 'string' && c.blockText.startsWith('text'),
      )
      .map((c) => ({
        citationId: c.citationId,
        blockId: `blk-${c.citationId}`,
        blockHash: 'sha256-AAAAAAAAAAAA',
      }));
  }
}

function ctx(cursor: Record<string, unknown>, dryRun = false): JanitorContext {
  return {
    cursor,
    now: new Date(NOW),
    task: { enabled: true, dryRun },
    attempts: {
      blocked: () => false,
      fail: () => undefined,
      succeed: () => undefined,
    } as never,
    settings: {} as never,
    logger: Logger.getInstance({ service: 'test' }),
  };
}

describe('MEM-V2-CIT-5 citation backfill', () => {
  let repo: Repo;
  let kv: Kv;
  let locator: Locator;
  let writer: { calls: string[] };
  let on: { harness: boolean; memory: boolean };

  beforeEach(() => {
    repo = new Repo();
    kv = new Kv();
    locator = new Locator();
    on = { harness: true, memory: true };
    writer = { calls: [] };
    const record = (name: string) => async () => {
      writer.calls.push(name);
      return undefined as never;
    };
    configureCitationTriggers({
      verifier: { verify: async () => [] },
      locator,
      writer: () =>
        new Proxy(
          {},
          { get: (_t, name) => record(String(name)) },
        ) as unknown as CitationVerificationWriter,
      harnessOn: async () => on.harness,
      memoryOn: async () => on.memory,
    });
  });
  afterEach(() => {
    resetCitationTriggers();
    sinon.restore();
  });

  const task = (orgs = [ORG]) =>
    createCitationBackfillTask(kv, {
      listOrgIds: async () => orgs,
      repo: () => repo,
      available: () => true,
    });

  /** Runs batches until the pass ends, as the janitor would within one tick. */
  async function pass(
    t = task(),
    dryRun = false,
  ): Promise<Array<Awaited<ReturnType<ReturnType<typeof task>['runBatch']>>>> {
    const out = [];
    let cursor: Record<string, unknown> = {};
    for (let i = 0; i < 50; i++) {
      const r = await t.runBatch(ctx(cursor, dryRun));
      out.push(r);
      if (!r.more) break;
      cursor = r.cursor ?? {};
    }
    return out;
  }

  it('fills the citations whose block is found, leaves the rest, and writes no verification row', async () => {
    repo.rows = [
      legacy(1),
      legacy(2, { blockText: 'edited since' }),
      legacy(3),
    ];
    const [first] = await pass();
    expect(repo.rows.map((r) => r.metadata.blockId)).to.deep.equal([
      `blk-${id(1)}`,
      undefined,
      `blk-${id(3)}`,
    ]);
    expect(first!.processed).to.equal(2);
    expect(first!.skipped).to.equal(1);
    expect(
      writer.calls,
      'no verification row: the citations stay unverified',
    ).to.deep.equal([]);
    expect(repo.orgsRead).to.deep.equal([ORG]);
  });

  it('sends the query service only what it needs to find a block, and no citation that already has a block id', async () => {
    repo.rows = [
      legacy(1, {
        recordName: 'Secret plan.pdf',
        webUrl: 'https://x',
        content: 'x',
      }),
      legacy(2, { blockId: 'emitted' }),
    ];
    await pass();
    expect(locator.asked).to.have.length(1);
    expect(locator.asked[0]!.map((c) => c.citationId)).to.deep.equal([id(1)]);
    expect(Object.keys(locator.asked[0]![0]!).sort()).to.deep.equal([
      'blockNum',
      'blockText',
      'blockType',
      'citationId',
      'citationType',
      'recordId',
    ]);
  });

  it('pages an org in id order, resumes from its cursor, and marks the org done at its end, in epoch ms', async () => {
    repo.rows = Array.from({ length: BACKFILL_PAGE + 5 }, (_, i) =>
      legacy(i + 1),
    );
    const batches = await pass();
    expect(batches.map((b) => b.processed)).to.deep.equal([
      BACKFILL_PAGE,
      5,
      0,
    ]);
    expect(batches[0]!.cursor).to.deep.include({
      orgIndex: 0,
      after: id(BACKFILL_PAGE),
    });
    expect(
      repo.rows.every((r) => typeof r.metadata.blockId === 'string'),
    ).to.equal(true);
    expect(kv.map.get(`${CITATION_BACKFILL_DONE_PREFIX}${ORG}`)).to.equal(
      String(NOW),
    );
  });

  it('a done org is not read again', async () => {
    repo.rows = [legacy(1)];
    await pass();
    repo.rows.push(legacy(2));
    locator.asked = [];
    await pass();
    expect(locator.asked).to.deep.equal([]);
    expect(repo.rows[1]!.metadata).to.not.have.property('blockId');
  });

  it('an outage keeps the page for the next run, writes nothing and marks nothing, with one text-free line', async () => {
    repo.rows = [legacy(1)];
    locator.down = true;
    const warn = sinon.spy();
    const c = {
      ...ctx({ orgIds: [ORG], orgIndex: 0 }),
      logger: { warn } as never,
    };
    const r = await task().runBatch(c);
    expect([r.failed, r.more]).to.deep.equal([1, false]);
    expect(r.cursor).to.deep.equal({ orgIds: [ORG], orgIndex: 0 });
    expect(repo.fills).to.deep.equal([]);
    expect(kv.map.size).to.equal(0);
    expect(warn.calledOnceWith('citation_backfill.page_failed')).to.equal(true);
    expect(JSON.stringify(warn.firstCall.args)).to.not.include('SECRET');
    locator.down = false;
    await task().runBatch(ctx(r.cursor!));
    expect(repo.rows[0]!.metadata.blockId).to.equal(`blk-${id(1)}`);
  });

  it('skips an org whose citations may not be checked, and does not mark it done, so it is backfilled once it may', async () => {
    repo.rows = [legacy(1)];
    on.memory = false;
    await pass();
    expect(locator.asked).to.deep.equal([]);
    expect(kv.map.size).to.equal(0);
    on.memory = true;
    await pass();
    expect(repo.rows[0]!.metadata.blockId).to.equal(`blk-${id(1)}`);
  });

  it('without a locator configured, nothing runs', async () => {
    configureCitationTriggers({ locator: null });
    repo.rows = [legacy(1)];
    await pass();
    expect(repo.fills).to.deep.equal([]);
  });

  it('in dry run writes nothing and marks nothing, and counts what it would fill', async () => {
    repo.rows = [legacy(1), legacy(2)];
    const [first] = await pass(task(), true);
    expect(first!.processed).to.equal(2);
    expect(repo.fills).to.deep.equal([]);
    expect(kv.map.size).to.equal(0);
  });

  it("goes org by org; another org's citations are never read under this one", async () => {
    repo.rows = [
      legacy(1),
      { ...legacy(2), metadata: { ...legacy(2).metadata, orgId: OTHER } },
    ];
    await pass(task([ORG, OTHER]));
    expect(repo.orgsRead).to.deep.equal([ORG, OTHER]);
    expect(repo.rows.map((r) => r.metadata.blockId)).to.deep.equal([
      `blk-${id(1)}`,
      `blk-${id(2)}`,
    ]);
  });

  it('is a leased janitor task the retention settings know by name', () => {
    expect(task()).to.include({
      name: CITATION_BACKFILL_TASK,
      leased: true,
      defaultDryRun: false,
    });
    expect(NODE_JANITOR_TASKS).to.include(CITATION_BACKFILL_TASK);
  });
});
