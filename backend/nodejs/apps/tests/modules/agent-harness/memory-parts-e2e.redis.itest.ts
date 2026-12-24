/**
 * MEM-V2 V1.1 PR 3 end to end on a real Redis broker, correctness only (QA-P3-3): at 100 conversation writes/s with
 * injected outages, every written message is registered within 30 s, a bulk delete removes every holder, both consumer
 * groups end at lag 0. The latency budget is the perf tier's (`memory-parts-lag.perf.itest.ts`): a shared CI runner's
 * load must not fail this one. Body and variables: support/memory-parts-e2e.ts.
 *
 *   test:itest: MONGO_IT_URI (replica set), REDIS_IT_URL
 */
import { describePartsE2e } from './support/memory-parts-e2e';

describePartsE2e('MEM-V2 parts registry end to end on a real Redis broker', { registerDeadlineMs: 30_000 });
