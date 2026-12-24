import { Schema } from 'mongoose';
import { harnessModel } from '../../schema/harness-model.schema';

/**
 * `_id` is `<orgId>:<partitionKey>:<contentKey>`. The row whose `contentKey` is empty is the partition's own: its `seq`
 * is the partition's sequence and `floor` the sequence of its last reset. Every other row is a content and the
 * sequence of its last change.
 */
export interface MemoryIndexFeedDocument {
  _id: string;
  orgId: string;
  partitionKey: string;
  contentKey: string;
  seq: number;
  floor?: number;
}

const feedSchema = new Schema<MemoryIndexFeedDocument>(
  {
    _id: { type: String, required: true },
    orgId: { type: String, required: true },
    partitionKey: { type: String, required: true },
    contentKey: { type: String, required: true, default: '' },
    seq: { type: Number, required: true },
    floor: { type: Number, default: 0 },
  },
  { collection: 'agentMemoryIndexFeed', versionKey: false, autoIndex: false },
);
// `since`: a partition's contents changed after a sequence.
feedSchema.index(
  { orgId: 1, partitionKey: 1, seq: 1 },
  { name: 'org_partition_seq' },
);

export const AgentMemoryIndexFeedModel = harnessModel(
  'AgentHarnessMemoryIndexFeed',
  feedSchema,
);
