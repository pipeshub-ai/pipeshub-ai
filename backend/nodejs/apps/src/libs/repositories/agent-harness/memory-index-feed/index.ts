import type { MemoryIndexFeed } from '../../../../modules/agent-harness/ports/memory-index-feed';
import { pickHarnessStore } from '../stores';
import { MongoMemoryIndexFeed } from './mongo';
import { PgMemoryIndexFeed } from './pg';

export const createMemoryIndexFeed = (): MemoryIndexFeed =>
  pickHarnessStore<MemoryIndexFeed>('agent-harness/memory-index-feed', {
    mongo: () => new MongoMemoryIndexFeed(),
    postgres: () => new PgMemoryIndexFeed(),
  });
