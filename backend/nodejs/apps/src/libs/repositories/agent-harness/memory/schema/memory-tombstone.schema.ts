import { Schema } from 'mongoose';
import type { MemoryTombstone } from '../../../../../modules/agent-harness/domain/memory-tombstones';
import { harnessModel } from '../../schema/harness-model.schema';

/** `_id` is `<orgId>:<tombstoneId>` (ADR-MEM-03 D4): a tombstone holds no memory text. */
export type MemoryTombstoneDocument = MemoryTombstone & { _id: string };

export const TOMBSTONES_BY_OWNER_INDEX = 'org_owner';
export const TOMBSTONES_BY_SESSION_INDEX = 'org_session';

const tombstoneSchema = new Schema<MemoryTombstoneDocument>(
  {
    _id: { type: String, required: true },
    orgId: { type: String, required: true },
    tombstoneId: { type: String, required: true },
    ownerId: { type: String, required: true },
    scope: { type: String, required: true },
    sessionId: { type: String, default: null },
    buriedAt: { type: Number, required: true },
    memoryIds: { type: [String], default: [] },
  },
  { collection: 'agentMemoryTombstones', versionKey: false, autoIndex: false },
);
// The person's erasure.
tombstoneSchema.index(
  { orgId: 1, ownerId: 1 },
  { name: TOMBSTONES_BY_OWNER_INDEX },
);
// The conversation's erasure.
tombstoneSchema.index(
  { orgId: 1, sessionId: 1 },
  {
    name: TOMBSTONES_BY_SESSION_INDEX,
    partialFilterExpression: { sessionId: { $type: 'string' } },
  },
);

export const AgentMemoryTombstoneModel = harnessModel(
  'AgentHarnessMemoryTombstone',
  tombstoneSchema,
);
