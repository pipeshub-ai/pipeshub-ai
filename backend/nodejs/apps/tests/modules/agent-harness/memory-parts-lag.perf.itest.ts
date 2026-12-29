/**
 * MEM-V2 V1.1 PR 3, perf tier (speed.yml, memory-parts, nightly and by hand): the same run as the correctness itest with
 * the coordinator's budget, conversation write → registered p95 ≤ 2 s at 100 writes/s on a real Redis broker (also
 * outbox → broker p95 and a run dispatch behind a bulk delete). `PARTS_LAG_BUDGET_MS` overrides the budget.
 *
 *   MONGO_IT_URI (replica set), REDIS_IT_URL; PostgreSQL by hand as support/memory-parts-e2e.ts says
 */
import { describePartsE2e } from './support/memory-parts-e2e';

describePartsE2e('MEM-V2 parts registry latency budget on a real Redis broker', {
  registerDeadlineMs: 180_000,
  latencyBudgetMs: Number(process.env.PARTS_LAG_BUDGET_MS ?? 2000),
});
