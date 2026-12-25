import { expect } from 'chai';
import { pageAsOf } from '../../../src/modules/agent-harness/domain/memory-index';
import { InMemoryMemoryIndexFeed } from '../../../src/modules/agent-harness/adapters/in-memory-memory-index-feed';
import { newObjectId } from '../../../src/libs/repositories/ids';
import { describeMemoryIndexFeedContract } from './support/memory-index-feed-contract';

describe('the memory index feed in memory', () => {
  describeMemoryIndexFeedContract({
    feed: () => shared,
    newId: newObjectId,
  });
});

const shared = new InMemoryMemoryIndexFeed();

describe('pageAsOf: since over two reads that may not share a snapshot', () => {
  it('reads again when a mark moved the head between the reads, so no content is left out of the page', async () => {
    // Content A was marked at 1; a mark moves it to 2 after the head read and before the contents read.
    const heads = [1, 2, 2, 2];
    let headReads = 0;
    const page = await pageAsOf(
      0,
      10,
      async () => ({ seq: heads[headReads++] ?? 2, floor: 0 }),
      async (_after, seq) => (seq >= 2 ? ['A'] : []),
    );
    expect(page).to.deep.equal({ seq: 2, contentKeys: ['A'] });
  });

  it('cannot say when the head keeps moving', async () => {
    let seq = 0;
    const page = await pageAsOf(
      0,
      10,
      async () => ({ seq: ++seq, floor: 0 }),
      async () => [],
    );
    expect(page).to.equal(null);
  });

  it('a page past its limit, an after before the floor or ahead of the head: cannot say; at the head: empty', async () => {
    const head = async () => ({ seq: 5, floor: 2 });
    expect(await pageAsOf(2, 1, head, async () => ['A', 'B'])).to.equal(null);
    expect(await pageAsOf(1, 10, head, async () => [])).to.equal(null);
    expect(await pageAsOf(6, 10, head, async () => [])).to.equal(null);
    expect(await pageAsOf(5, 10, head, async () => ['X'])).to.deep.equal({
      seq: 5,
      contentKeys: [],
    });
    expect(await pageAsOf(2, 10, head, async () => ['B', 'A'])).to.deep.equal({
      seq: 5,
      contentKeys: ['A', 'B'],
    });
  });
});
