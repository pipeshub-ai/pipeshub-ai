/**
 * MEM-V2 V1.3 on a MongoDB replica set: the memory index feed's contract on `agentMemoryIndexFeed` with its migration's
 * index. Run as execution-store.mongo.itest.ts says.
 */
import 'reflect-metadata';
import { Model } from 'mongoose';
import { AgentMemoryIndexFeedModel } from '../../../src/libs/repositories/agent-harness/memory-index-feed/schema/memory-index-feed.schema';
import { MongoMemoryIndexFeed } from '../../../src/libs/repositories/agent-harness/memory-index-feed/mongo';
import { newObjectId } from '../../../src/libs/repositories/ids';
import { describeMemoryIndexFeedContract } from './support/memory-index-feed-contract';
import {
  connectHarnessMongo,
  disconnectHarnessMongo,
  registerHarnessModels,
} from './support/harness-mongo';

registerHarnessModels([AgentMemoryIndexFeedModel] as unknown as Array<Model<never>>);

describe('the memory index feed on a MongoDB replica set (MEM-V2 V1.3)', function () {
  this.timeout(60_000);
  before(connectHarnessMongo);
  after(disconnectHarnessMongo);

  describeMemoryIndexFeedContract({
    feed: () => new MongoMemoryIndexFeed(),
    newId: newObjectId,
  });
});
