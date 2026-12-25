import type { MemoryIndexFeed } from '../../../../modules/agent-harness/ports/memory-index-feed';
import { pickHarnessStore } from '../stores';
import { MongoMemoryIndexFeed } from './mongo';
import { PgMemoryIndexFeed } from './pg';
import type { Tx } from '../../uow';

export const createMemoryIndexFeed = (): MemoryIndexFeed<Tx> =>
  pickHarnessStore<MemoryIndexFeed<Tx>>('agent-harness/memory-index-feed', {
    mongo: () => new MongoMemoryIndexFeed(),
    postgres: () => new PgMemoryIndexFeed(),
  });
