/**
 * The admission memory step's latency baseline (not a test; not part of `npm test`). Times
 * `MemoryService.admission`, the step a durable run's admission runs before it is pinned, on each document store, at
 * 200 and 1,000 kept memories and at 1,000 kept plus 1,000 replaced by corrections, with 1 and 16 concurrent
 * clients, first call on a fresh org (one sample, mostly warm-up) and warm. Labels are source-free, so the step's own
 * cost is measured, not a records service's; one more case gives 20 memories labels of 2,000 sources each, granted,
 * so the label check is timed at large labels. The worker's pre-run fetch (`recallForRun`) is timed on the pin each
 * admission made. Every case checks what it was given before it is timed: a kept-only scale that recalls nothing, or
 * recalls a memory that was replaced, fails. Prints one JSON line per case.
 *
 *   npm run bench:memory
 *
 * Add MONGO_IT_URI (a replica set, as the *.mongo.itest.ts) for MongoDB and the PG_TEST_* variables (as the
 * *.pg.itest.ts) for PostgreSQL; a store whose variables are missing is left out.
 */
import 'reflect-metadata';
import { performance } from 'node:perf_hooks';
import { Model } from 'mongoose';
import { MemoryService } from '../../../src/modules/agent-harness/application/memory-service';
import { SharedCitationService } from '../../../src/modules/agent-harness/application/shared-citations';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { InMemoryRecordReadAccess } from '../../../src/modules/agent-harness/adapters/in-memory-record-access';
import { MemoryStore } from '../../../src/modules/agent-harness/ports/memory-store';
import { SourceReadQuery, SourceStatus } from '../../../src/modules/agent-harness/ports/record-access';
import { MongoMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/mongo';
import { PgMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/pg';
import { AgentMemoryModel } from '../../../src/libs/repositories/agent-harness/memory/schema/memory.schema';
import { MAX_RECALLED_MEMORIES, MemoryEntry } from '../../../src/modules/agent-harness/domain/memory';
import { TurnLabel } from '../../../src/modules/agent-harness/domain/turn-labels';
import { memoryFixture } from './support/memory-store-contract';
import { connectHarnessMongo, disconnectHarnessMongo, registerHarnessModels } from './support/harness-mongo';
import { PgStack, hexOrg, pgBins, pgSuite, resetHarnessPg, scopedStore, startHarnessPg } from './support/harness-pg';

registerHarnessModels([AgentMemoryModel] as unknown as Array<Model<never>>);

const LABEL_SOURCES = 2_000;
const SCALES = [
  { name: '200', kept: 200, replaced: 0, sources: 0 },
  { name: '1000', kept: 1_000, replaced: 0, sources: 0 },
  { name: '1000+1000 replaced', kept: 1_000, replaced: 1_000, sources: 0 },
  { name: `20 x ${String(LABEL_SOURCES)}-source labels`, kept: 20, replaced: 0, sources: LABEL_SOURCES },
];
const CLIENTS = [1, 16];
const WARM_CALLS = 200;
const ORG_ARGS = { get: 0, byIds: 0, list: 0, update: 0, delete: 0, eraseSession: 0, eraseUser: 0, eraseOrg: 0, eraseAgent: 0 };

/** The fake without its call log: at 40,000 sources a call the log held about 2 GB, and its collection was timed. */
class UnloggedRecordReadAccess extends InMemoryRecordReadAccess {
  override async decide(query: SourceReadQuery): Promise<ReadonlyMap<string, SourceStatus>> {
    const decided = await super.decide(query);
    this.queries.length = 0;
    return decided;
  }
}

const percentile = (values: number[], p: number): number => {
  const sorted = [...values].sort((a, b) => a - b);
  return Number(sorted[Math.min(sorted.length - 1, Math.floor((p / 100) * sorted.length))]!.toFixed(2));
};

const WORDS = ['billing', 'travel', 'passport', 'invoice', 'office', 'lisbon', 'report', 'tables', 'budget', 'team'];

const sourcesOf = (i: number, count: number): TurnLabel['sources'] =>
  Array.from({ length: count }, (_, s) => ({ kind: 'indexed' as const, recordId: `rec_${String(i)}_${String(s)}` }));

async function seed(
  store: MemoryStore,
  records: InMemoryRecordReadAccess,
  orgId: string,
  { kept, replaced, sources }: (typeof SCALES)[number],
): Promise<Set<string>> {
  // Proposals go in batches, so seeding is not what the run's time is spent on.
  const all = Array.from({ length: kept + replaced }, (_, i) =>
    memoryFixture({
      orgId,
      memoryId: `mem_${orgId.slice(0, 6)}_${String(i).padStart(5, '0')}`,
      ownerId: 'alice',
      kind: i % 5 === 0 ? 'preference' : 'fact',
      content: `Note ${String(i)} about ${WORDS[i % WORDS.length]!} and ${WORDS[(i * 7) % WORDS.length]!}.`,
      label: { complete: true, sources: sourcesOf(i, sources) },
      createdAt: 1_000 + i,
      updatedAt: 1_000 + i,
      // The newest are the replaced ones: today they use up the listing limit first.
      supersededBy: i >= kept ? `mem_fix_${String(i)}` : null,
    }),
  );
  for (let i = 0; i < all.length; i += 50) {
    await Promise.all(all.slice(i, i + 50).map((entry) => store.propose(entry)));
  }
  for (const entry of all) {
    records.grant('Bearer alice', ...(entry.label?.sources ?? []).map((source) => (source as { recordId: string }).recordId));
  }
  return new Set(all.filter((entry: MemoryEntry) => entry.supersededBy === null).map((entry) => entry.memoryId));
}

const timed = async <T>(work: () => Promise<T>): Promise<{ ms: number; value: T }> => {
  const started = performance.now();
  const value = await work();
  return { ms: performance.now() - started, value };
};

async function measure(storeName: string, make: () => Promise<MemoryStore>): Promise<void> {
  for (const scale of SCALES) {
    const store = await make();
    const orgId = hexOrg();
    const records = new UnloggedRecordReadAccess();
    const kept = await seed(store, records, orgId, scale);
    let subject: unknown = null;
    const service = new MemoryService({
      store,
      settings: { read: async () => ({ mode: 'user', review: 'auto' }) },
      access: new SharedCitationService(records),
      runs: { readClaimSubject: async () => subject as never, readEnding: async () => null },
    });
    const admit = () =>
      timed(() =>
        service.admission({
          orgId,
          actorId: 'alice',
          authorization: 'Bearer alice',
          sessionId: 'ses-bench',
          query: 'What do you know about my travel and billing?',
        }),
      );
    const first = await admit();
    const recalled = first.value?.recalled.map((m) => m.memoryId) ?? [];
    // The pin a run admitted now holds, as the worker's fetch reads it.
    const pinned = recalled.slice(0, MAX_RECALLED_MEMORIES);
    subject = {
      run: { orgId, runId: 'run-bench', actorId: 'alice', sessionId: 'ses-bench' },
      agentDefinition: null,
      via: 'session',
      pinned: { spec: { extensions: { 'x.pipeshub': { memory: { recalled: pinned, writeScopes: ['user'] } } } } },
    };
    const fetchedNow = (await service.recallForRun(orgId, 'run-bench')).length;
    const checked = { recalled: recalled.length, pinned: pinned.length, fetched: fetchedNow };
    // Only the replaced scale may come back empty: on `main` its read holds only replaced rows (the bug it measures).
    if (
      scale.replaced === 0 &&
      (pinned.length < Math.min(MAX_RECALLED_MEMORIES, scale.kept) || fetchedNow !== pinned.length)
    ) {
      throw new Error(`${storeName} ${scale.name}: admission gave the wrong memories ${JSON.stringify(checked)}`);
    }
    if (!recalled.every((id) => kept.has(id))) {
      throw new Error(`${storeName} ${scale.name}: a replaced memory was recalled`);
    }
    for (const [bench, work, firstMs] of [
      ['memory.admission', async () => (await admit()).ms, first.ms],
      ['memory.recall_for_run', async () => (await timed(() => service.recallForRun(orgId, 'run-bench'))).ms, null],
    ] as const) {
      for (const clients of CLIENTS) {
        const times: number[] = [];
        const rounds = Math.ceil(WARM_CALLS / clients);
        for (let r = 0; r < rounds; r += 1) {
          times.push(...(await Promise.all(Array.from({ length: clients }, work))));
        }
        console.log(
          JSON.stringify({
            bench,
            store: storeName,
            scale: scale.name,
            clients,
            calls: times.length,
            ...checked,
            ...(firstMs !== null ? { firstCallMs: Number(firstMs.toFixed(2)) } : {}),
            p50Ms: percentile(times, 50),
            p95Ms: percentile(times, 95),
            p99Ms: percentile(times, 99),
          }),
        );
      }
    }
  }
}

describe('admission memory step latency', function () {
  this.timeout(1_800_000);

  it('in-memory store', () => measure('in-memory', async () => new InMemoryMemoryStore()));

  const mongo = process.env.MONGO_IT_URI ?? process.env.AGENT_HARNESS_TEST_MONGO_URI;
  (mongo !== undefined ? describe : describe.skip)('MongoDB (replica set)', () => {
    before(connectHarnessMongo);
    after(disconnectHarnessMongo);
    it('measures', () =>
      measure('mongodb', async () => {
        await AgentMemoryModel.deleteMany({});
        return new MongoMemoryStore();
      }));
  });

  pgSuite('PostgreSQL behind PgBouncer', () => {
    let stack: PgStack;
    before(async () => {
      stack = await startHarnessPg(pgBins()[0]!, 'harness_memory_bench');
    });
    after(async () => {
      await stack?.stop();
    });
    it('measures', () =>
      measure('postgres', async () => {
        await resetHarnessPg(stack);
        return scopedStore(new PgMemoryStore(), ORG_ARGS);
      }));
  });
});
