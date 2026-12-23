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
