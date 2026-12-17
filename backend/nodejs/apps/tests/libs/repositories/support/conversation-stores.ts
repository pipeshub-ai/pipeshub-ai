/**
 * What counts as the conversation store, for the write-seam architecture test and the runtime write guard, and the
 * writers allowed outside `ConversationRepository` (`libs/repositories/conversation/`). The names are checked against
 * the real models by `conversation-write-seam.test.ts`, so they cannot drift.
 */

/** MongoDB model names (`Model.modelName`) of conversations: sessions, rows, citations, answer closures, legacy copies. */
export const CONVERSATION_MODEL_NAMES = [
  'ChatSession',
  'ChatSessionMessage',
  'citation',
  'ChatAnswerClosure',
  'conversations',
  'agentConversations',
] as const;

/** Their collections (`Model.collection.collectionName`). */
export const CONVERSATION_COLLECTIONS = [
  'chatSessions',
  'chatSessionMessages',
  'citations',
  'chatAnswerClosures',
  'conversations',
  'agentconversations',
] as const;

/** The schema modules that define them, and the document interfaces their models are typed with. */
export const CONVERSATION_SCHEMA_MODULES = [
  'modules/enterprise_search/schema/chat.session.schema.ts',
  'modules/enterprise_search/schema/chat.session.message.schema.ts',
  'modules/enterprise_search/schema/citation.schema.ts',
  'modules/enterprise_search/schema/chat.answer.closure.schema.ts',
  'modules/enterprise_search/schema/conversation.schema.ts',
  'modules/enterprise_search/schema/agent.conversation.schema.ts',
] as const;

/** PostgreSQL tables of conversations (the `conversation` schema also holds saved searches, which are not). */
export const CONVERSATION_TABLES = [
  'chat_sessions',
  'chat_session_members',
  'chat_messages',
  'citations',
  'answer_closures',
] as const;

/** The repository's own package: everything under it is the seam. */
export const SEAM = 'libs/repositories/conversation/';

export type WriterKind =
  /** Another repository's writes to conversation rows: to move behind `ConversationRepository`. */
  | 'repository'
  /** Deletes and erasure of conversations, their rows or the uploads they name. */
  | 'erasure'
  /** Runs outside requests: boot migrations and the document-store migration tools. */
  | 'store-tooling'
  /** Writes no conversation text: a session setting, a saved search's citations, share members. */
  | 'no-text';

export interface Writer {
  kind: WriterKind;
  why: string;
  /**
   * Its writes take the collection or table from a run-time value (a list of models, a backup manifest), so no static
   * analysis can see them: listed by hand, and kept only while the file still names a conversation store.
   */
  dynamic?: true;
  /** For a dynamic writer that names no conversation store itself: what in its source still does the writing. */
  stillWrites?: RegExp;
}

/** Modules outside the seam that write conversations, as of this change. The list only shrinks. */
export const WRITERS_OUTSIDE_THE_SEAM: Readonly<Record<string, Writer>> = {
  'libs/repositories/agent-harness/chat-session-repository/mongo.ts': {
    kind: 'repository',
    why: 'creates and binds the durable session at admission (its harness fields and ledger)',
  },
  'libs/repositories/agent-harness/session-fields/mongo.ts': {
    kind: 'repository',
    why: "pins a fork's executor from its source (pinForkExecutor), and marks a deleted session's erasure requested (markErasureRequested, erasure)",
  },
  'libs/repositories/agent-harness/session-forks/mongo.ts': {
    kind: 'repository',
    why: 'writes a fork: its session, its copied rows and their citations',
  },
  'libs/repositories/agent-harness/conversation-retention/mongo.ts': {
    kind: 'erasure',
    why: 'marks a conversation past its retention deleted',
  },
  'libs/repositories/agent-harness/conversation-eraser/mongo.ts': {
    kind: 'erasure',
    why: "erases a deleted conversation's rows, closures, citations and session, and marks an erased upload removed on other rows",
  },
  'libs/repositories/agent-harness/org-deletion/mongo.ts': {
    kind: 'erasure',
    why: "hands a departing person's conversations over, and marks an org's conversations erased",
  },
  'libs/repositories/agent-harness/principal-erasure/mongo.ts': {
    kind: 'erasure',
    why: "marks a person's or an org's conversations deleted",
  },
  'libs/repositories/org-erase/mongo.ts': {
    kind: 'erasure',
    why: "deletes every org-owned model's documents, conversations included (the models come from mongoose.modelNames())",
    dynamic: true,
    stillWrites: /modelNames\(\)[\s\S]*deleteMany/,
  },
  'libs/repositories/org-erase/pg.ts': {
    kind: 'erasure',
    why: "deletes every org-owned table's rows, conversations included (the tables come from a list)",
    dynamic: true,
  },
  'libs/repositories/agent-harness/session-backup/mongo.ts': {
    kind: 'repository',
    why: "restores a session backup's documents into the collections its manifest names",
    dynamic: true,
    stillWrites: /\.collection\(name\)\.insertMany\(/,
  },
  'libs/repositories/agent-harness/session-backup/pg.ts': {
    kind: 'repository',
    why: "restores a session backup's rows into the tables its manifest names",
    dynamic: true,
  },
  'libs/repositories/agent-harness/migrations/mongo.ts': {
    kind: 'store-tooling',
    why: 'boot-time fix of stored `/review` questions (typedReviewMessages)',
  },
  'modules/configuration_manager/services/migrations/chat_sessions.migration.ts': {
    kind: 'store-tooling',
    why: 'copies the legacy frozen conversations into session rows',
  },
  'modules/configuration_manager/services/migrations/chat_kb_filters.migration.ts': {
    kind: 'store-tooling',
    why: "boot migration of the legacy frozen conversations' knowledge-base filters (a loop over both models, typed Model<any>)",
    dynamic: true,
  },
  'scripts/docstore-migrate/drain.ts': {
    kind: 'store-tooling',
    why: 'the MongoDB to PostgreSQL cutover: drains writes before the copy',
  },
  'libs/repositories/agent-harness/coding-engine-preferences/mongo.ts': {
    kind: 'no-text',
    why: "a conversation's coding-engine choice, a session setting",
  },
  'libs/repositories/semantic-search/mongo.ts': {
    kind: 'no-text',
    why: "a saved search's hits, stored as citations",
  },
  'libs/repositories/semantic-search/pg.ts': {
    kind: 'no-text',
    why: "a saved search's hits, stored as citations",
  },
  'libs/repositories/members.ts': {
    kind: 'no-text',
    why: "share members, written for the PostgreSQL conversation repository's own share writes",
  },
};

/** Modules outside the seam that read conversations directly (no write). The list only shrinks. */
export const READERS_OUTSIDE_THE_SEAM: Readonly<Record<string, string>> = {
  'libs/repositories/agent-harness/attachment-carriers/mongo.ts': 'finds the rows that carry an attachment',
  'libs/repositories/agent-harness/audit-names/mongo.ts': 'conversation titles for audit lines',
  'libs/repositories/agent-harness/conversation-backfill-source/mongo.ts': 'reads sessions and legacy copies for the erasure backfill',
  'libs/repositories/agent-harness/conversation-reader/mongo.ts': "reads a durable run's finished conversation",
  'libs/repositories/agent-harness/schedule-notifier/mongo.ts': "reads a scheduled run's answer rows",
  'libs/repositories/agent-harness/session-roles/mongo.ts': "reads a session's owner and members",
  'libs/repositories/agent-harness/principal-erasure/pg.ts': 'counts the sessions and rows an erasure removed (names the tables)',
  'libs/repositories/generated/docstore-tables.ts': 'the generated table list of the document-store migration',
  'libs/services/mongo.service.ts': 'pre-creates the collections at start (DocumentDB); no document write',
  'modules/agent-harness/domain/session-erasure.ts': "names the conversation collections in the erasure census (SESSION_DATA_STORES)",
  'modules/agent-harness/domain/erasure-backfill.ts': "names the stores the erasure backfill counts",
  'scripts/docstore-migrate/carry/choices.ts': 'the document-store migration carry rules for session fields',
  'libs/repositories/slack-thread/pg-import.ts': 'reads session orgs while importing Slack threads',
  'modules/configuration_manager/services/migrations/superseded_chat_indexes.migration.ts': 'drops superseded indexes (no document write)',
  'scripts/docstore-migrate/mapping/conversation.ts': 'the column mapping of the document-store migration',
  'scripts/docstore-migrate/preflight.ts': 'the cutover preflight: aggregates and finds only',
  'scripts/docstore-migrate/slack-threads.ts': 'reads sessions to fill Slack-thread orgs (its writes go to the Slack-thread tables)',
};

/** Generic helpers that write on behalf of their caller: the runtime guard looks past their frames to the caller. */
export const PASS_THROUGH_HELPERS = ['libs/repositories/fence.ts'] as const;

/**
 * The transaction write batcher: it queues a model's writes (`insert`, `update`, `createInTransaction`, `insertRaw`) and sends them
 * later in one client-level bulk write. The guard judges each write where it is queued, so the batcher's own send is
 * not judged again.
 */
export const WRITE_BATCHER = 'libs/repositories/agent-harness/transaction-writes/mongo.ts';
