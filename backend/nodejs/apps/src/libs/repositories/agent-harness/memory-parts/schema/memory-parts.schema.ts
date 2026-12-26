import { Schema } from 'mongoose';
import type {
  PartContent,
  PartHolder,
} from '../../../../../modules/agent-harness/domain/memory-parts';
import { harnessModel } from '../../schema/harness-model.schema';

/** `_id` is `<orgId>:<contentKey>`: one row per content, its text left in the conversation store. */
export type MemoryPartDocument = PartContent & {
  _id: string;
  orgId: string;
  partVersionId: string;
  registeredAt: number;
  /** Written by every holder put, so a put and the delete of an emptied row conflict inside their transactions. */
  touchedAt: number;
  gen?: number;
};

/** `_id` is `<orgId>:<sessionId>:<messageId>`: one row per message that carries a content. */
export type MemoryPartHolderDocument = PartHolder & {
  _id: string;
  orgId: string;
  contentKey: string;
  repairClaim?: string;
};

const originSchema = new Schema(
  { start: Number, end: Number, origin: String },
  { _id: false },
);

const partSchema = new Schema<MemoryPartDocument>(
  {
    _id: { type: String, required: true },
    orgId: { type: String, required: true },
    contentKey: { type: String, required: true },
    partVersionId: { type: String, required: true },
    authorId: { type: String, required: true },
    partitionKey: { type: String, required: true },
    speaker: { type: String, required: true },
    saidAt: { type: Number, required: true },
    zone: { type: String, default: null },
    origins: { type: [originSchema], default: [] },
    registeredAt: { type: Number, required: true },
    touchedAt: { type: Number, required: true },
    // Raised by every put and every emptiness check: a real write, so two transactions that rely on one content row
    // conflict (and one re-runs) instead of each acting on its own snapshot.
    gen: { type: Number, default: 0 },
  },
  { collection: 'agentMemoryParts', versionKey: false, autoIndex: false },
);
// The person's erasure.
partSchema.index({ orgId: 1, authorId: 1 }, { name: 'org_author' });

const holderSchema = new Schema<MemoryPartHolderDocument>(
  {
    _id: { type: String, required: true },
    orgId: { type: String, required: true },
    sessionId: { type: String, required: true },
    messageId: { type: String, required: true },
    contentKey: { type: String, required: true },
    partVersionId: { type: String, required: true },
    partKind: { type: String, required: true },
    contentRev: { type: Number, required: true },
    contentHash: { type: String, required: true },
    authorId: { type: String, required: true },
    suspended: { type: Boolean, required: true },
    projectId: { type: String, default: null },
    agentKey: { type: String, default: null },
    // Set by `repairOrphans` on a holder it means to delete; every put replaces the row, which drops it.
    repairClaim: { type: String },
  },
  {
    collection: 'agentMemoryPartHolders',
    versionKey: false,
    autoIndex: false,
  },
);
holderSchema.index(
  { orgId: 1, sessionId: 1, messageId: 1 },
  { name: 'org_session' },
);
holderSchema.index({ orgId: 1, contentKey: 1 }, { name: 'org_content' });

export const AgentMemoryPartModel = harnessModel(
  'AgentHarnessMemoryPart',
  partSchema,
);
export const AgentMemoryPartHolderModel = harnessModel(
  'AgentHarnessMemoryPartHolder',
  holderSchema,
);
