/**
 * What counts as the conversation store, for the write-seam architecture test and the runtime write guard, and the
 * writers allowed outside `ConversationRepository` (`libs/repositories/conversation/`). The names are checked against
 * the real models by `conversation-write-seam.test.ts`, so they cannot drift.
 */
import { EDITION_CONVERSATION_SEAM } from '../../../support/edition-conversation-seam';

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

/** The seam: the repository's own package and the directories of a build's own pieces of it (edition-conversation-seam.ts). */
export const SEAMS: readonly string[] = [SEAM, ...EDITION_CONVERSATION_SEAM.dirs];

/** Whether `path` (relative to `src/`) is part of the seam. */
export const inSeam = (path: string): boolean => SEAMS.some((dir) => path.startsWith(dir));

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
  /**
   * Why its writes need no change row (the repository writes one with every change of a conversation's rows or of who
   * can read it), or what repairs what they change instead.
   */
  changeRows: string;
  /** It writes message rows itself (allowed only with a reason in `changeRows`); every other writer must not. */
  writesMessageRows?: true;
}

/** Modules outside the seam that write conversations, as of this change. The list only shrinks. */
export const WRITERS_OUTSIDE_THE_SEAM: Readonly<Record<string, Writer>> = {
  'libs/repositories/agent-harness/chat-session-repository/mongo.ts': {
    kind: 'repository',
    why: 'creates and binds the durable session at admission (its harness fields and ledger)',
    changeRows: "creates and binds an empty session: no row yet, and its rows' appends write their change rows",
  },
  'libs/repositories/agent-harness/session-fields/mongo.ts': {
    kind: 'repository',
    why: "pins a fork's executor from its source (pinForkExecutor), and marks a deleted session's erasure requested (markErasureRequested, erasure)",
    changeRows: 'an executor pin and an erasure mark on a session already deleted, whose deletion wrote its change row',
  },
  'libs/repositories/agent-harness/conversation-eraser/mongo.ts': {
    kind: 'erasure',
    why: "erases a deleted conversation's rows, closures, citations and session, and marks an erased upload removed on other rows",
    changeRows:
      "erases only a conversation already deleted (the erasure job checks its state first), whose deletion wrote its change row; an erased upload's chip changes no row's text",
    writesMessageRows: true,
  },

  'libs/repositories/agent-harness/principal-erasure/mongo.ts': {
    kind: 'erasure',
    why: "an org's erasure deletes every org-owned store's documents, conversations among them, from a list of collection names; its sessions are marked deleted through the repository",
    dynamic: true,
    stillWrites: /\.collection\(name\)\.deleteMany\(/,
    changeRows: "the whole organisation goes, and its conversation change rows with it, delivered or not (the org erasers remove the `conversation-changes` rows that name it): no change row outlives the data it names",
    writesMessageRows: true,
  },
  'libs/repositories/org-erase/mongo.ts': {
    kind: 'erasure',
    why: "deletes every org-owned model's documents, conversations included (the models come from mongoose.modelNames())",
    dynamic: true,
    stillWrites: /modelNames\(\)[\s\S]*deleteMany/,
    changeRows: "the whole organisation goes, and its conversation change rows with it, delivered or not (the org erasers remove the `conversation-changes` rows that name it): no change row outlives the data it names",
    writesMessageRows: true,
  },
  'libs/repositories/org-erase/pg.ts': {
    kind: 'erasure',
    why: "deletes every org-owned table's rows, conversations included (the tables come from a list)",
    dynamic: true,
    changeRows: "the whole organisation goes, and its conversation change rows with it, delivered or not (the org erasers remove the `conversation-changes` rows that name it): no change row outlives the data it names",
    writesMessageRows: true,
  },
  'libs/repositories/agent-harness/session-backup/mongo.ts': {
    kind: 'repository',
    why: "restores a session backup's documents into the collections its manifest names",
    dynamic: true,
    stillWrites: /\.collection\(name\)\.insertMany\(/,
    changeRows: "an operator's restore writes rows from a manifest, outside any request: the reconciliation that follows a bulk operation registers them by their content hash",
    writesMessageRows: true,
  },
  'libs/repositories/agent-harness/session-backup/pg.ts': {
    kind: 'repository',
    why: "restores a session backup's rows into the tables its manifest names",
    dynamic: true,
    changeRows: "an operator's restore writes rows from a manifest, outside any request: the reconciliation that follows a bulk operation registers them by their content hash",
    writesMessageRows: true,
  },
  'libs/repositories/agent-harness/migrations/mongo.ts': {
    kind: 'store-tooling',
    why: 'boot-time fix of stored `/review` questions (typedReviewMessages)',
    changeRows: 'a boot migration rewrites stored /review questions once, before any reader of change rows starts: the reconciliation finds the rewrite by its content hash',
    writesMessageRows: true,
  },
  'modules/configuration_manager/services/migrations/chat_sessions.migration.ts': {
    kind: 'store-tooling',
    why: 'copies the legacy frozen conversations into session rows',
    changeRows: 'a boot migration copies legacy conversations into rows once: rows that exist before change rows are registered as found',
    writesMessageRows: true,
  },
  'modules/configuration_manager/services/migrations/chat_kb_filters.migration.ts': {
    kind: 'store-tooling',
    why: "boot migration of the legacy frozen conversations' knowledge-base filters (a loop over both models, typed Model<any>)",
    dynamic: true,
    changeRows: 'rewrites the knowledge-base filters of the frozen legacy copies, which hold no row a change row names',
  },
  'scripts/docstore-migrate/drain.ts': {
    kind: 'store-tooling',
    why: 'the MongoDB to PostgreSQL cutover: drains writes before the copy',
    changeRows: "the store move drains writes before the copy: it changes no conversation's rows or readers",
  },
  'libs/repositories/agent-harness/coding-engine-preferences/mongo.ts': {
    kind: 'no-text',
    why: "a conversation's coding-engine choice, a session setting",
    changeRows: "a coding-engine choice on the session: not a row's text and not who can read it",
  },
  'libs/repositories/semantic-search/mongo.ts': {
    kind: 'no-text',
    why: "a saved search's hits, stored as citations",
    changeRows: "a saved search's citations: not a message row and not a conversation's readers",
  },
  'libs/repositories/semantic-search/pg.ts': {
    kind: 'no-text',
    why: "a saved search's hits, stored as citations",
    changeRows: "a saved search's citations: not a message row and not a conversation's readers",
  },
  'libs/repositories/members.ts': {
    kind: 'no-text',
    why: "share members, written for the PostgreSQL conversation repository's own share writes",
    changeRows: 'the share members of ConversationRepository.setSharing, which writes the change row in the same unit',
  },
};

/** Modules outside the seam that read conversations directly (no write). The list only shrinks. */
export const READERS_OUTSIDE_THE_SEAM: Readonly<Record<string, string>> = {
  'libs/repositories/agent-harness/session-forks/mongo.ts': "reads a fork's source; writes the fork through the repository",
  'libs/repositories/agent-harness/conversation-retention/mongo.ts': 'reads idle conversations and erasure requests; expires one through the repository',
  'libs/repositories/agent-harness/audit-names/mongo.ts': 'conversation titles for audit lines',
  'libs/repositories/agent-harness/conversation-backfill-source/mongo.ts': 'reads sessions and legacy copies for the erasure backfill',
  'libs/repositories/agent-harness/conversation-reader/mongo.ts': "reads a durable run's finished conversation",
  'libs/repositories/agent-harness/run-admission-store/mongo.ts': 'whether a chat holds an answer that none of its own runs wrote: its rows matched with the runs in one read',
  'libs/repositories/agent-harness/run-admission-store/pg.ts': 'the same question on PostgreSQL (names the message table), read only',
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

/**
 * What a function of the seam that writes conversations owes the change stream: it writes the change rows of its writes
 * itself (`emits`), functions of the seam that call it write them (`emittedBy`, as `path::function`), or its writes
 * change neither a message's text nor who can read a conversation (`none`, with why).
 */
export type SeamWriteDuty =
  { emits: true } | { emittedBy: readonly string[] } | { none: string };

/** A call that writes change rows, as the seam's code makes it. */
export const CHANGE_CALL = /\b(?:appendChanges|appendPgChanges|this\.(?:changed|added|rewritten|sessionsChanged))\(/;

const R = 'libs/repositories/conversation/';
const MONGO = `${R}mongo.ts`;
const PG = `${R}pg.ts`;
const ROWS = `${R}row-writer/mongo.ts`;
const SHARES_MONGO = `${R}answer-shares/mongo.ts`;

const COUNTERS = { none: "the session's seq and change counters: what a row's own write stamps it with" } as const;
const TITLE = { none: "the conversation's title: not a message's text and not who can read it" } as const;
const RUN = { none: "the run's lease, state or model on the session: not a message's text and not who can read it" } as const;
const CITATIONS = { none: 'citations: the rows that name them change only through their own writes, which write change rows' } as const;
const SHARE_ASK = {
  none: 'one answer’s share requests and consent inside a shared conversation, whose answers are not ingested; the text and the conversation’s readers do not change',
} as const;

/** Every function of the repository's own package that writes conversations, by `path::function`. A new one must be added here. */
const CORE_SEAM_WRITE_DUTIES: Readonly<Record<string, SeamWriteDuty>> = {
  // MongoDB
  [`${MONGO}::withoutToolResultsOf`]: { emits: true },
  [`${MONGO}::cardsWithoutResults`]: { emits: true },
  [`${MONGO}::insertSession`]: { none: "a new session holds no row yet; the appends of its rows write their change rows" },
  [`${MONGO}::renameSession`]: TITLE,
  [`${MONGO}::setTitle`]: TITLE,
  [`${MONGO}::replaceTitle`]: TITLE,
  [`${MONGO}::softDeleteGrantedIn`]: { emits: true },
  [`${MONGO}::applyEditionUpdate`]: { emits: true },
  [`${MONGO}::unlinkProject`]: { emits: true },
  [`${MONGO}::unlinkFromProject`]: { emits: true },
  [`${MONGO}::unlinkTakenFrom`]: { emits: true },
  [`${MONGO}::closeToProjects`]: { emits: true },
  [`${MONGO}::bumpAclVersion`]: { none: "an access policy's version counter: a cache key, not who can read the conversation" },
  [`${MONGO}::recordRunState`]: RUN,
  [`${MONGO}::patchTurnSession`]: RUN,
  [`${MONGO}::setSharing`]: { emits: true },
  [`${MONGO}::setArchivedIn`]: { emits: true },
  [`${MONGO}::discardSessionIn`]: { emittedBy: [`${MONGO}::discardSession`] },
  [`${MONGO}::hardDeleteTemporaryIn`]: { emits: true },
  [`${MONGO}::setPinned`]: { none: "the owner's pin: not a message's text and not who can read it" },
  [`${MONGO}::softDeleteIn`]: { emits: true },
  [`${MONGO}::softDeleteAgentIn`]: { emittedBy: [`${MONGO}::softDeleteAgent`] },
  [`${MONGO}::softDeleteWhere`]: { emits: true },
  [`${MONGO}::setProjectLink`]: { emits: true },
  [`${MONGO}::setProjectVisibility`]: { emits: true },
  [`${MONGO}::reserveRun`]: RUN,
  [`${MONGO}::releaseRun`]: RUN,
  [`${MONGO}::touchRun`]: RUN,
  [`${MONGO}::holdRun`]: RUN,
  [`${MONGO}::dropCitations`]: CITATIONS,
  [`${MONGO}::deleteMessages`]: { emits: true },
  [`${MONGO}::saveAnswerClosures`]: { none: "the reader check's stored closures of answers: derived, not a message's text" },
  [`${MONGO}::createCitations`]: CITATIONS,
  [`${MONGO}::fillCitationBlocks`]: CITATIONS,
  [`${MONGO}::deleteCitations`]: CITATIONS,
  [`${MONGO}::setMemoryOn`]: { emits: true },
  [`${MONGO}::setHarnessFields`]: RUN,
  [`${MONGO}::markHarnessSeen`]: { none: "a person's seen-up-to mark: not a message's text and not who can read it" },
  [`${MONGO}::memoryOffOf`]: { none: "bumps a copy's source's `copyFence` so a concurrent memory switch conflicts: nothing reads it" },
  [`${MONGO}::expireIdleSession`]: { emits: true },
  [`${MONGO}::markAttachmentsRemoved`]: { none: "marks an erased upload's chip removed on other rows: their text and readers stay" },
  [`${MONGO}::redactRecordText`]: { none: "the frozen legacy copies and citations; the rows' own redaction is withoutToolResultsOf's, which emits" },
  [`${MONGO}::transferOwners`]: { emits: true },
  [`${MONGO}::markDeletedForErasureIn`]: { emittedBy: [`${MONGO}::markDeletedForErasure`] },
  [`${MONGO}::deleteOrgCitations`]: CITATIONS,
  [`${MONGO}::markAccessRevoked`]: { none: 'dates the end of access to a deleted conversation, whose deletion wrote its change row' },
  [`${MONGO}::markEphemeral`]: { emits: true },
  [`${MONGO}::setDeletedAtIfUndated`]: { none: 'dates a conversation already deleted, whose deletion wrote its change row' },
  [`${MONGO}::moveAgentSessionOutOfProject`]: { emits: true },
  [`${ROWS}::allocateRows`]: COUNTERS,
  [`${ROWS}::reserveChangeRevs`]: COUNTERS,
  [`${ROWS}::appendRows`]: { emittedBy: [`${MONGO}::appendMessages`, `${MONGO}::openSession`] },
  [`${ROWS}::replaceRow`]: { emittedBy: [`${MONGO}::replaceMessage`] },
  [`${ROWS}::rewriteQuestion`]: { emittedBy: [`${MONGO}::updateUserQueryContent`] },
  [`${ROWS}::writeMessageFields`]: { emittedBy: [`${ROWS}::setMessageFields`, `${MONGO}::retireMessages`] },
  [`${ROWS}::putActed`]: { none: 'that a failed try acted: not its text and not who can read it' },
  [`${ROWS}::putFeedback`]: { none: "a reader's feedback on an answer: not its text and not who can read it" },
  [`${R}durable-rows/mongo.ts::appendDurableRows`]: { emits: true },
  [`${SHARES_MONGO}::reserveChangeRev`]: COUNTERS,
  [`${SHARES_MONGO}::addShareRequest`]: SHARE_ASK,
  [`${SHARES_MONGO}::closeShareRequests`]: SHARE_ASK,
  [`${SHARES_MONGO}::setAnswerConsent`]: SHARE_ASK,
  [`${SHARES_MONGO}::changeAnswerConsent`]: SHARE_ASK,
  [`${SHARES_MONGO}::clearAnswerConsent`]: SHARE_ASK,
  [`${SHARES_MONGO}::clearArchivedConsents`]: SHARE_ASK,
  // PostgreSQL
  [`${R}answer-shares/pg.ts::writeAnswer`]: SHARE_ASK,
  [`${PG}::insertCitations`]: CITATIONS,
  [`${PG}::fillCitationBlocks`]: CITATIONS,
  [`${PG}::takeChangeRevs`]: COUNTERS,
  [`${PG}::insertSession`]: { none: "a new session holds no row yet; the appends of its rows write their change rows" },
  [`${PG}::renameSession`]: TITLE,
  [`${PG}::setTitle`]: TITLE,
  [`${PG}::replaceTitle`]: TITLE,
  [`${PG}::softDeleteGranted`]: { emits: true },
  [`${PG}::unlinkProject`]: { emits: true },
  [`${PG}::unlinkFromProject`]: { emits: true },
  [`${PG}::unlinkTakenFrom`]: { emits: true },
  [`${PG}::closeToProjects`]: { emits: true },
  [`${PG}::writeRunState`]: RUN,
  [`${PG}::patchTurnSession`]: RUN,
  [`${PG}::setSharing`]: { emits: true },
  [`${PG}::setArchived`]: { emits: true },
  [`${PG}::discardSession`]: { emits: true },
  [`${PG}::hardDeleteTemporary`]: { emits: true },
  [`${PG}::setPinned`]: { none: "the owner's pin: not a message's text and not who can read it" },
  [`${PG}::softDelete`]: { emits: true },
  [`${PG}::softDeleteAgent`]: { emits: true },
  [`${PG}::softDeleteWhere`]: { emits: true },
  [`${PG}::softDeleteInactiveBefore`]: { emits: true },
  [`${PG}::setProjectLink`]: { emits: true },
  [`${PG}::setProjectVisibility`]: { emits: true },
  [`${PG}::reserveRun`]: RUN,
  [`${PG}::releaseRun`]: RUN,
  [`${PG}::touchRun`]: RUN,
  [`${PG}::holdRun`]: RUN,
  [`${PG}::insertMessages`]: { emittedBy: [`${PG}::appendMessages`, `${PG}::openSession`] },
  [`${PG}::insertOne`]: { emittedBy: [`${PG}::appendMessages`, `${PG}::openSession`] },
  [`${PG}::replaceMessage`]: { emits: true },
  [`${PG}::retireMessages`]: { emits: true },
  [`${PG}::dropCitations`]: CITATIONS,
  [`${PG}::deleteMessages`]: { emits: true },
  [`${PG}::updateUserQueryContent`]: { emits: true },
  [`${PG}::markAnswerActed`]: { none: 'that a failed try acted: not its text and not who can read it' },
  [`${PG}::appendFeedback`]: { none: "a reader's feedback on an answer: not its text and not who can read it" },
  [`${PG}::saveAnswerClosures`]: { none: "the reader check's stored closures of answers: derived, not a message's text" },
  [`${PG}::markAnswerServable`]: { none: "an answer's memory mark: derived at its run's end and pinned to its revision, not a message's text and not who can read it" },
  [`${PG}::deleteCitations`]: CITATIONS,
  [`${PG}::setMemoryOn`]: { emits: true },
  [`${PG}::setHarnessFields`]: RUN,
  [`${PG}::markHarnessSeen`]: { none: "a person's seen-up-to mark: not a message's text and not who can read it" },
  [`${PG}::expireIdleSession`]: { emits: true },
  [`${PG}::markAttachmentsRemoved`]: { none: "marks an erased upload's chip removed on other rows: their text and readers stay" },
  [`${PG}::rowPass`]: { emits: true },
  [`${PG}::redactRecordText`]: { none: "the redacted citations; the rows' own redaction is rowPass's, which emits" },
  [`${PG}::transferOwners`]: { emits: true },
  [`${PG}::markDeletedForErasure`]: { emits: true },
  [`${PG}::deleteOrgCitations`]: CITATIONS,
  [`${PG}::markAccessRevoked`]: { none: 'dates the end of access to a deleted conversation, whose deletion wrote its change row' },
  [`${PG}::markEphemeral`]: { emits: true },
  [`${PG}::setDeletedAtIfUndated`]: { none: 'dates a conversation already deleted, whose deletion wrote its change row' },
  [`${PG}::moveAgentSessionOutOfProject`]: { emits: true },
  [`${PG}::softDeleteProjectSessions`]: { emits: true },
};

/** Every function of the seam that writes conversations: the package's own, then a build's (edition-conversation-seam.ts). */
export const SEAM_WRITE_DUTIES: Readonly<Record<string, SeamWriteDuty>> = {
  ...Object.fromEntries(
    Object.entries(CORE_SEAM_WRITE_DUTIES).filter(([key]) => EDITION_CONVERSATION_SEAM.replaced[key] === undefined),
  ),
  ...EDITION_CONVERSATION_SEAM.duties,
};

/** A message row, as a write finding names it: its model, collection or table. */
export const MESSAGE_ROWS = /IChatSessionMessageDocument|ChatSessionMessage|chatSessionMessages|chat_messages/;
