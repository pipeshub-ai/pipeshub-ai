import mongoose, { Schema, Model } from 'mongoose';
import { IChatSessionDocument } from '../types/conversation.interfaces';
import { REASONING_EFFORT_VALUES } from '../constants/constants';
import { schemaExtensions } from '../../../edition-schemas';

/**
 * Single collection backing both plain chat and agent chat threads
 * (`sessionType` discriminates). Replaces the separate `conversations` and
 * `agentConversations` collections. `messages` lives in `ChatSessionMessage`
 * (see chat.session.message.schema.ts) — not embedded here, to stay clear of
 * MongoDB's 16MB document limit and keep session reads/writes small.
 *
 * `sessionType` and `nextSeq` are internal bookkeeping fields, not part of
 * any documented API response shape, so they are `select: false` — this is
 * the structural guard against leaking them into a response even from a
 * `.lean()` query that forgets to project them out explicitly. A session
 * just created still holds every `select: false` field, so `attachMessages()`
 * leaves them all out of a response built from one.
 */
const chatSessionSchema = new Schema<IChatSessionDocument>(
  {
    sessionType: {
      type: String,
      enum: ['chat', 'agent'],
      required: true,
      default: 'chat',
      select: false,
    },
    // Monotonic counter used solely to allocate message `seq` values; never
    // read as a message count (messages can be soft/hard-removed leaving gaps).
    nextSeq: { type: Number, default: 0, select: false },
    // A session cannot switch execution semantics between turns. Legacy
    // rows remain unpinned until first admission through either path.
    harnessVersion: {
      type: String,
      enum: ['legacy', 'durable-v1'],
      select: false,
    },
    // SLASH3 `/engine`: this chat's coding engine (a kind or `none`); absent: the person's or the org's.
    codingEngine: { type: String, select: false },
    // C14.01: the engine version (`kind@version`) the chat's engine turns run on, until `/engine` moves it.
    codingEnginePin: { type: String, select: false },
    // GIT-FLOW (WP-26): the GitHub repository the chat's engine works on, as its owner chose it.
    repository: {
      type: {
        _id: false,
        url: { type: String, required: true, maxlength: 2048 },
        baseRef: { type: String, maxlength: 200 },
        toolsetInstanceId: { type: String, required: true, maxlength: 128 },
      },
      select: false,
    },
    // The messages the durable harness has accounted for (imported or written
    // by its runs); a later durable run imports what legacy wrote after it.
    harnessLedger: {
      type: {
        _id: false,
        seq: { type: Number, required: true },
        digest: { type: String, required: true },
        diverged: { type: Boolean },
      },
      select: false,
    },

    userId: { type: Schema.Types.ObjectId, required: true },
    orgId: { type: Schema.Types.ObjectId, required: true, index: true },
    title: { type: String },
    initiator: { type: Schema.Types.ObjectId, required: true, index: true },
    isShared: { type: Boolean, default: false },
    shareLink: { type: String },
    sharedWith: [
      {
        userId: { type: Schema.Types.ObjectId },
        accessLevel: {
          type: String,
          enum: ['read', 'write'],
          default: 'read',
        },
      },
      { _id: false },
    ],
    isDeleted: { type: Boolean, default: false },
    deletedBy: { type: Schema.Types.ObjectId },
    // When the delete happened (ms); the purge takes the session once the grace window has passed. A deleted session
    // without it was deleted before the field existed and waits for the backfill task.
    deletedAt: { type: Number, select: false },
    // When the people the chat was shared with lost access to its attachments and artifacts; unset while owed.
    accessRevokedAt: { type: Number, select: false },
    // Written with `isDeleted` by every delete that enqueues erasure (E7B). A
    // deleted session without it was deleted before erasure existed: only the
    // operator's backfill (enterprise_search/ops/erasure-backfill-cli) erases those, never a sweep.
    erasureRequestedAt: { type: Number, select: false },
    // ADR-UI-01 D2: when each person last opened the session (`{userId: ms}`), for "finished, not seen yet" on their
    // chat list. Never selected with the session: one person's marks are not another's to read.
    harnessSeen: { type: Schema.Types.Mixed, select: false },
    isArchived: { type: Boolean, default: false },
    archivedBy: { type: Schema.Types.ObjectId },
    lastActivityAt: { type: Number, default: Date.now },
    /**
     * Owner's pin. Deliberately no default: pinning writes `true`, unpinning
     * removes the field, so every unpinned row (including those created before
     * this field existed) is "missing". A stored `false` would sort ahead of
     * missing rows in a descending sort and scramble recency order.
     */
    isPinned: { type: Boolean },
    // Same sparse shape as isPinned: only temporary chats store `true`.
    // A default `false` would appear on every list DTO and break strict response schemas.
    isTemporary: { type: Boolean },
    // The person's memory switch for this conversation: false when turned off; absent means on. Read through the
    // repository (`currentPartVersions`, `findHarnessSession`) only.
    memoryOn: { type: Boolean, select: false },
    // Bumped by a copy in the transaction that reads this conversation's memory switch, so a switch written meanwhile
    // conflicts with the copy and one of them retries. Nothing reads it.
    copyFence: { type: Number, select: false },
    expiresAt: { type: Date },
    /** Identifies the run that currently owns the thread, so only it can release or keep it alive. Internal: never selected. */
    activeRunId: { type: String, select: false },
    status: {
      type: String,
      enum: ['None', 'Inprogress', 'Complete', 'Failed', 'Stopped'],
    },
    failReason: { type: String },
    // Who asked the run that left the session `Failed`: only they are told it failed.
    failedRunBy: { type: Schema.Types.ObjectId },
    // Model information used for this session
    modelInfo: {
      modelKey: { type: String },
      modelName: { type: String },
      modelProvider: { type: String },
      chatMode: { type: String, default: 'quick' },
      modelFriendlyName: { type: String },
      reasoningEffort: { type: String, enum: REASONING_EFFORT_VALUES },
    },
    // Errors array to track errors during the session
    conversationErrors: [
      {
        message: { type: String, required: true },
        errorType: { type: String },
        timestamp: { type: Date, default: Date.now },
        messageId: { type: Schema.Types.ObjectId },
        stack: { type: String },
        metadata: { type: Map, of: Schema.Types.Mixed },
        // Who asked the run that failed: a reader is given only the failures of runs they asked.
        requestedBy: { type: Schema.Types.ObjectId },
      },
    ],
    // Additional metadata for useful information
    metadata: {
      type: Map,
      of: Schema.Types.Mixed,
    },

    // ---- Agent-only fields (undefined when sessionType === 'chat') ----
    agentKey: { type: String }, // Reference to agent _key in ArangoDB
    conversationSource: {
      type: String,
      enum: ['agent_chat'],
    },
    // Context compaction: deterministic summary of older turns, populated
    // lazily by a background job or on session load when turn count
    // exceeds a threshold.
    compactedSummary: { type: String },
    compactedAtTurnIndex: { type: Number },
    compactedAtTimestamp: { type: Number },

    // ---- Project linking (optional on both chat and agent sessions) ----
    /** Reference to `projects` collection. Absent = not linked to a project. */
    projectId: { type: Schema.Types.ObjectId },
    /**
     * Per-conversation override of the owning project's `chatSharing`
     * default. 'project' exposes this chat to every project member with at
     * least viewer access; 'private' (default) keeps it visible only to its
     * owner even inside a shared project. See ProjectService.computeRole /
     * getProjectConversations for the read-side of this rule.
     */
    projectVisibility: { type: String, enum: ['private', 'project'] },
    // When it last became visible to its project, written by every change to `project` and cleared on `private`:
    // the project's readers count as readers from before the privacy rules only while no such change is recorded.
    projectVisibleAt: { type: Date },
    // Bumped on every visible change, so a reader can tell its copy is stale.
    rev: { type: Number, default: 0 },

    // ---- Compare models: a hidden branch of another chat; no default, so ordinary chats never carry the key ----
    compareOf: { type: Schema.Types.ObjectId, index: true },
    compareFromMessageId: { type: Schema.Types.ObjectId },
  },
  { timestamps: true, collection: 'chatSessions' },
);

// Create additional indexes as needed
// List indexes end in `_id` so each list branch is read in sort order (`lastActivityAt`, then `_id`).
// No single-field userId, agentKey or projectId index: each leads a compound index below.
chatSessionSchema.index({
  sessionType: 1,
  orgId: 1,
  userId: 1,
  lastActivityAt: -1,
  _id: -1,
});
chatSessionSchema.index({ sessionType: 1, orgId: 1, initiator: 1 });
chatSessionSchema.index({ agentKey: 1, orgId: 1 });
chatSessionSchema.index({ userId: 1, agentKey: 1 });
chatSessionSchema.index({ isShared: 1 });
chatSessionSchema.index({
  projectId: 1,
  orgId: 1,
  isDeleted: 1,
  lastActivityAt: -1,
  _id: -1,
});
// One person's chats in one project, newest first: the "Your chats" section of a project's list reads its page and
// its count here, so both read only the caller's chats in that project, however large the project.
chatSessionSchema.index({
  userId: 1,
  projectId: 1,
  orgId: 1,
  isDeleted: 1,
  lastActivityAt: -1,
  _id: -1,
});
// A project's chats that someone other than their creator may read (shared, readable by the project, or with share
// rows), newest first: the shared section of a project's list reads its page and its count here, so neither reads
// the caller's private chats however many and however new they are. The section's filter states one of these three
// conditions in each branch, as MongoDB uses a partial index only for a query that states its filter.
chatSessionSchema.index(
  { orgId: 1, projectId: 1, isDeleted: 1, lastActivityAt: -1, _id: -1 },
  {
    name: 'project_shared_chats',
    partialFilterExpression: {
      $or: [
        { isShared: true },
        { projectVisibility: 'project' },
        { 'sharedWith.0': { $type: 'object' } },
      ],
    },
  },
);
chatSessionSchema.index({ lastActivityAt: -1 });
// Only sessions whose erasure is still under way carry the marker (erasure
// deletes the document), so the sweeper's lost-enqueue pass reads a small index.
chatSessionSchema.index(
  { erasureRequestedAt: 1, _id: 1 },
  {
    name: 'erasure_requested',
    partialFilterExpression: { erasureRequestedAt: { $exists: true } },
  },
);
chatSessionSchema.index(
  { expiresAt: 1, _id: 1 },
  { partialFilterExpression: { isTemporary: true } },
);
// Only live agent chats still in a project, which none should be: the start-up move-out pages them by id on every
// start (`listAgentSessionsInProjects`), and once they are all out the index is empty and a page reads nothing.
chatSessionSchema.index(
  { sessionType: 1, _id: 1 },
  {
    name: 'agent_chats_in_projects',
    partialFilterExpression: {
      sessionType: 'agent',
      projectId: { $type: 'objectId' },
      isDeleted: false,
    },
  },
);

schemaExtensions.chatSession(chatSessionSchema);
chatSessionSchema.index(
  { deletedAt: 1, _id: 1 },
  { name: 'deleted_purge', partialFilterExpression: { isDeleted: true } },
);

export const ChatSession: Model<IChatSessionDocument> =
  mongoose.model<IChatSessionDocument>('ChatSession', chatSessionSchema);
