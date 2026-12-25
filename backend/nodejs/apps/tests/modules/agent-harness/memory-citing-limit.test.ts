/** QA-CIT2-2: a `citing` page answers none below 1 and at most MAX_CITING_MEMORIES, on every store. */
import { expect } from 'chai';
import { MAX_CITING_MEMORIES, citingLimit } from '../../../src/modules/agent-harness/domain/memory';
import { InMemoryMemoryStore } from '../../../src/modules/agent-harness/adapters/in-memory-memory-store';
import { MEMORY_ORG, memoryFixture } from './support/memory-store-contract';

describe('citingLimit (QA-CIT2-2)', () => {
  it('clamps a page to [0, MAX_CITING_MEMORIES]', () => {
    expect(citingLimit(0)).to.equal(0);
    expect(citingLimit(-3)).to.equal(0);
    expect(citingLimit(Number.NaN)).to.equal(0);
    expect(citingLimit(2.7)).to.equal(2);
    expect(citingLimit(MAX_CITING_MEMORIES + 1)).to.equal(MAX_CITING_MEMORIES);
    expect(citingLimit(Number.POSITIVE_INFINITY)).to.equal(MAX_CITING_MEMORIES);
  });

  it('a store answers at most MAX_CITING_MEMORIES however large the limit', async () => {
    const store = new InMemoryMemoryStore();
    for (let i = 0; i < MAX_CITING_MEMORIES + 3; i += 1) {
      await store.propose(memoryFixture({ memoryId: `m${String(i).padStart(4, '0')}`, citations: [{ citationId: `c${i}`, recordId: 'hot' }] }));
    }
    expect(await store.citing(MEMORY_ORG, 'hot', { limit: 10_000 })).to.have.length(MAX_CITING_MEMORIES);
  });
});
