/**
 * The admission memory step's latency baseline (not a test; not part of `npm test`). Times
 * `MemoryService.admission`, the step a durable run's admission runs before it is pinned, on each document store, at
 * 200 and 1,000 kept memories and at 1,000 kept plus 1,000 replaced by corrections, with 1 and 16 concurrent
 * clients, cold (the first call on a fresh org) and warm. Labels are source-free, so the step's own cost is measured,
 * not a records service's. Prints one JSON line per case.
 *
 *   TS_NODE_PROJECT=tsconfig.test.json npx mocha --no-config --require reflect-metadata --require ts-node/register \
 *     --exit --timeout 1800000 tests/modules/agent-harness/memory-admission.bench.ts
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
import { MongoMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/mongo';
import { PgMemoryStore } from '../../../src/libs/repositories/agent-harness/memory/pg';
import { AgentMemoryModel } from '../../../src/libs/repositories/agent-harness/memory/schema/memory.schema';
import { memoryFixture } from './support/memory-store-contract';
import { connectHarnessMongo, disconnectHarnessMongo, registerHarnessModels } from './support/harness-mongo';
import { PgStack, hexOrg, pgBins, pgSuite, resetHarnessPg, scopedStore, startHarnessPg } from './support/harness-pg';

registerHarnessModels([AgentMemoryModel] as unknown as Array<Model<never>>);

const SCALES = [
  { name: '200', kept: 200, replaced: 0 },
  { name: '1000', kept: 1_000, replaced: 0 },
  { name: '1000+1000 replaced', kept: 1_000, replaced: 1_000 },
];
const CLIENTS = [1, 16];
const WARM_CALLS = 200;
const ORG_ARGS = { get: 0, byIds: 0, list: 0, update: 0, delete: 0, eraseSession: 0, eraseUser: 0, eraseOrg: 0, eraseAgent: 0 };

const percentile = (values: number[], p: number): number => {
  const sorted = [...values].sort((a, b) => a - b);
  return Number(sorted[Math.min(sorted.length - 1, Math.floor((p / 100) * sorted.length))]!.toFixed(2));
};

const WORDS = ['billing', 'travel', 'passport', 'invoice', 'office', 'lisbon', 'report', 'tables', 'budget', 'team'];

async function seed(store: MemoryStore, orgId: string, kept: number, replaced: number): Promise<void> {
  const label = { complete: true, sources: [] };
  // Proposals go in batches, so seeding is not what the run's time is spent on.
  const all = Array.from({ length: kept + replaced }, (_, i) =>
    memoryFixture({
      orgId,
      memoryId: `mem_${orgId.slice(0, 6)}_${String(i).padStart(5, '0')}`,
      ownerId: 'alice',
      kind: i % 5 === 0 ? 'preference' : 'fact',
      content: `Note ${String(i)} about ${WORDS[i % WORDS.length]!} and ${WORDS[(i * 7) % WORDS.length]!}.`,
      label,
      createdAt: 1_000 + i,
      updatedAt: 1_000 + i,
      // The newest are the replaced ones: today they use up the listing limit first.
      supersededBy: i >= kept ? `mem_fix_${String(i)}` : null,
    }),
  );
  for (let i = 0; i < all.length; i += 50) {
    await Promise.all(all.slice(i, i + 50).map((entry) => store.propose(entry)));
  }
}

async function measure(storeName: string, make: () => Promise<MemoryStore>): Promise<void> {
  for (const scale of SCALES) {
    const store = await make();
    const orgId = hexOrg();
    await seed(store, orgId, scale.kept, scale.replaced);
    const service = new MemoryService({
      store,
      settings: { read: async () => ({ mode: 'user', review: 'auto' }) },
      access: new SharedCitationService(new InMemoryRecordReadAccess()),
      runs: { readClaimSubject: async () => null, readEnding: async () => null },
    });
    const call = async (): Promise<number> => {
      const started = performance.now();
      await service.admission({
        orgId,
        actorId: 'alice',
        authorization: 'Bearer alice',
        sessionId: 'ses-bench',
        query: 'What do you know about my travel and billing?',
      });
      return performance.now() - started;
    };
    const cold = await call();
    for (const clients of CLIENTS) {
      const times: number[] = [];
      const rounds = Math.ceil(WARM_CALLS / clients);
      for (let r = 0; r < rounds; r += 1) {
        times.push(...(await Promise.all(Array.from({ length: clients }, call))));
      }
      console.log(
        JSON.stringify({
          bench: 'memory.admission',
          store: storeName,
          scale: scale.name,
          clients,
          calls: times.length,
          coldMs: Number(cold.toFixed(2)),
          p50Ms: percentile(times, 50),
          p95Ms: percentile(times, 95),
          p99Ms: percentile(times, 99),
        }),
      );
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
