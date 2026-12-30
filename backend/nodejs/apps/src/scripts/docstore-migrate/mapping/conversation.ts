import { createHash } from 'node:crypto';
import { cleanStoredCitation } from '../../../libs/repositories/conversation/citation-fields';
import type {
  ChildMap,
  CollectionMapping,
  FieldMap,
  IgnoredCollection,
} from './types';

type Doc = Record<string, unknown>;

/**
 * Copy order: sessions, messages (their rows need the session row), saved searches, citations (nothing references a citation
 * row by key; the owning organisation is the one inside its metadata), redacted records.
 */

const lower = (v: unknown): string => String(v).toLowerCase();

/** `sharedWith[]` as the member table holds it: one entry per user (first place and id kept, highest level), ids lower-case. */
function dedupeShared(parent: unknown, list: unknown): Doc[] {
  const seen = new Map<string, Doc>();
  for (const raw of Array.isArray(list) ? (list as unknown[]) : []) {
    const e = raw as Doc | null;
    if (
      !e ||
      typeof e !== 'object' ||
      e.userId === undefined ||
      e.userId === null
    )
      continue;
    const user = lower(e.userId);
    const level = e.accessLevel === 'write' ? 'write' : 'read';
    const had = seen.get(user);
    if (had) {
      if (level === 'write') had.accessLevel = 'write';
      continue;
    }
    seen.set(user, {
      userId: user,
      accessLevel: level,
      _id:
        e._id !== undefined && e._id !== null
          ? lower(e._id)
          : createHash('sha256')
              .update(`${lower(parent)}:${user}`)
              .digest('hex')
              .slice(0, 24),
    });
  }
  return [...seen.values()];
}

const sharedTransform = {
  name: 'sharedWith: one entry per user (highest level), entry id derived when missing',
  apply(doc: Doc): boolean {
    if (!Array.isArray(doc.sharedWith)) return false;
    const before = doc.sharedWith.length;
    doc.sharedWith = dedupeShared(doc._id, doc.sharedWith);
    return (doc.sharedWith as unknown[]).length !== before;
  },
};

const MEMBER_FIELDS: FieldMap[] = [
  { col: 'user_id', path: 'userId', type: 'oid' },
  { col: 'access_level', path: 'accessLevel', type: 'text' },
  { col: 'entry_id', path: '_id', type: 'oid' },
];

const sharedChild = (table: string, parentCol: string): ChildMap => ({
  table,
  parentCol,
  path: 'sharedWith',
  orderCol: 'pos',
  fields: MEMBER_FIELDS,
  derived: ['org_id'],
});

/** The message fields the `harness` column holds (the store's `shapeHarnessFields`, written separately here). */
export const MESSAGE_HARNESS_FIELDS = [
  'foreignTurn',
  'copied',
  'runId',
  'errorCode',
  'errorDetail',
  'errorServers',
  'errorStop',
  'truncatedBy',
  'budgetScope',
  'runOutcome',
  'notFound',
  'limits',
  'sourceRemoved',
  'command',
  'earlierResults',
  'sourcesRead',
  'answers',
  'answerChoices',
  'openCardReply',
  'sourcesGiven',
  'carriedThread',
  'filesPutBy',
  'memoryServable',
];

const jsonArray = (col: string, path: string): FieldMap => ({
  col,
  path,
  type: 'json',
  readAbsentAs: [],
});

export const chatSessions: CollectionMapping = {
  collection: 'chatSessions',
  repository: 'conversation',
  table: 'conversation.chat_sessions',
  idCol: 'id',
  orgPath: 'orgId',
  orgCol: 'org_id',
  versionCol: 'version',
  nullsCol: 'nulls',
  fields: [
    { col: 'org_id', path: 'orgId', type: 'oid' },
    {
      col: 'session_type',
      path: 'sessionType',
      type: 'text',
      readAbsentAs: 'chat',
    },
    { col: 'user_id', path: 'userId', type: 'oid' },
    { col: 'initiator', path: 'initiator', type: 'oid' },
    { col: 'title', path: 'title', type: 'text' },
    { col: 'is_shared', path: 'isShared', type: 'bool', readAbsentAs: false },
    { col: 'share_link', path: 'shareLink', type: 'text' },
    { col: 'is_deleted', path: 'isDeleted', type: 'bool', readAbsentAs: false },
    { col: 'deleted_by', path: 'deletedBy', type: 'oid' },
    {
      col: 'is_archived',
      path: 'isArchived',
      type: 'bool',
      readAbsentAs: false,
    },
    { col: 'archived_by', path: 'archivedBy', type: 'oid', presence: 'listed' },
    // the application stores the pin only while set; a stored false reads as unset (transform below)
    { col: 'is_pinned', path: 'isPinned', type: 'bool', absentWhen: false },
    {
      col: 'is_temporary',
      path: 'isTemporary',
      type: 'bool',
      readAbsentAs: false,
    },
    { col: 'expires_at', path: 'expiresAt', type: 'date' },
    // a conversation's own memory switch, stored only when off (conversation_0016)
    { col: 'memory_on', path: 'memoryOn', type: 'bool' },
    { col: 'last_activity_at', path: 'lastActivityAt', type: 'epoch_ms' },
    { col: 'status', path: 'status', type: 'text' },
    { col: 'fail_reason', path: 'failReason', type: 'text' },
    { col: 'active_run_id', path: 'activeRunId', type: 'text' },
    { col: 'next_seq', path: 'nextSeq', type: 'int', readAbsentAs: 0 },
    {
      col: 'model_info',
      path: 'modelInfo',
      type: 'json',
      readAbsentAs: { chatMode: 'quick' },
    },
    jsonArray('conversation_errors', 'conversationErrors'),
    { col: 'metadata', path: 'metadata', type: 'json' },
    { col: 'agent_key', path: 'agentKey', type: 'text' },
    { col: 'conversation_source', path: 'conversationSource', type: 'text' },
    { col: 'compacted_summary', path: 'compactedSummary', type: 'text' },
    {
      col: 'compacted_at_turn_index',
      path: 'compactedAtTurnIndex',
      type: 'int',
    },
    {
      col: 'compacted_at_timestamp',
      path: 'compactedAtTimestamp',
      type: 'bigint',
    },
    { col: 'project_id', path: 'projectId', type: 'oid' },
    { col: 'project_visibility', path: 'projectVisibility', type: 'text' },
    // the agent harness's fields of a session (conversation_0003, conversation_0004)
    { col: 'harness_version', path: 'harnessVersion', type: 'text' },
    { col: 'harness_ledger', path: 'harnessLedger', type: 'json' },
    { col: 'erasure_requested_at', path: 'erasureRequestedAt', type: 'bigint' },
    { col: 'harness_seen', path: 'harnessSeen', type: 'json' },
    // the chat's change counter and who asked the run it failed on (conversation_0010)
    { col: 'rev', path: 'rev', type: 'int', readAbsentAs: 0 },
    { col: 'failed_run_by', path: 'failedRunBy', type: 'oid' },
    // the chat lifecycle's dates of a delete (conversation_0007)
    { col: 'deleted_at', path: 'deletedAt', type: 'bigint' },
    { col: 'access_revoked_at', path: 'accessRevokedAt', type: 'bigint' },
    { col: 'created_at', path: 'createdAt', type: 'date' },
    { col: 'updated_at', path: 'updatedAt', type: 'date' },
  ],
  children: [sharedChild('conversation.chat_session_members', 'session_id')],
  // conversation_0003 added these, but the PostgreSQL store keeps a chat's engine choices in harness.personal_choices and
  // never writes or reads the columns: they stay NULL (the fields are held below)
  derived: ['coding_engine', 'coding_engine_pin', 'repository'],
  held: [
    {
      path: 'codingEngine',
      reason:
        "a chat's coding engine lives in harness.personal_choices on PostgreSQL (R45MIGR-FU-1)",
    },
    {
      path: 'codingEnginePin',
      reason:
        "a chat's engine version pin lives in harness.personal_choices on PostgreSQL (R45MIGR-FU-1)",
    },
    {
      path: 'repository',
      reason:
        "a chat's chosen repository lives in harness.personal_choices on PostgreSQL (R45MIGR-FU-1)",
    },
  ],
  // A Compare models branch is a chat of its own that the chat list leaves out. This store keeps no branch marker, so a
  // copied branch would be listed as an ordinary chat: it is not copied, and its messages are refused with it (their
  // session has no row).
  skip: (doc) =>
    doc.compareOf !== undefined && doc.compareOf !== null
      ? 'a Compare models branch: Compare models is off on the PostgreSQL document store, so branches are not copied'
      : null,
  dropped: [
    {
      path: 'copyFence',
      reason:
        'a counter a MongoDB copy bumps so a concurrent memory switch conflicts with it; PostgreSQL locks the row instead',
    },
    {
      path: 'projectVisibleAt',
      reason:
        'when the chat last became visible to its project, which decides who reads it as a reader from before; the PostgreSQL store keeps no such field',
    },
    {
      path: 'compareOf',
      reason:
        'Compare models is off on the PostgreSQL document store; branches are not copied yet',
    },
    {
      path: 'compareFromMessageId',
      reason:
        'Compare models is off on the PostgreSQL document store; branches are not copied yet',
    },
  ],
  transforms: [
    sharedTransform,
    {
      name: 'isPinned: false read as unset',
      apply(doc: Doc): boolean {
        if (doc.isPinned !== false) return false;
        delete doc.isPinned;
        return true;
      },
    },
  ],
};

export const chatSessionMessages: CollectionMapping = {
  collection: 'chatSessionMessages',
  repository: 'conversation',
  table: 'conversation.chat_messages',
  idCol: 'id',
  orgPath: 'orgId',
  orgCol: 'org_id',
  fields: [
    { col: 'org_id', path: 'orgId', type: 'oid' },
    { col: 'session_id', path: 'sessionId', type: 'oid' },
    { col: 'seq', path: 'seq', type: 'int' },
    { col: 'message_type', path: 'messageType', type: 'text' },
    { col: 'content', path: 'content', type: 'text', readAbsentAs: '' },
    { col: 'content_format', path: 'contentFormat', type: 'text' },
    { col: 'status', path: 'status', type: 'text' },
    { col: 'confidence', path: 'confidence', type: 'text' },
    jsonArray('citations', 'citations'),
    jsonArray('follow_up_questions', 'followUpQuestions'),
    jsonArray('feedback', 'feedback'),
    { col: 'metadata', path: 'metadata', type: 'json' },
    { col: 'model_info', path: 'modelInfo', type: 'json' },
    { col: 'applied_filters', path: 'appliedFilters', type: 'json' },
    jsonArray('attachments', 'attachments'),
    jsonArray('reference_data', 'referenceData'),
    jsonArray('tools', 'tools'),
    jsonArray('reasoning', 'reasoning'),
    jsonArray('parts', 'parts'),
    // the agent harness's fields of a message (conversation_0003): a collaborator's turn's sender, the answer's label, and the
    // rest as one object whose keys sit at the top of the document
    { col: 'sender_id', path: 'senderId', type: 'oid' },
    { col: 'label', path: 'label', type: 'json' },
    { col: 'harness', path: '', type: 'json', spread: MESSAGE_HARNESS_FIELDS },
    { col: 'created_at', path: 'createdAt', type: 'date' },
    { col: 'updated_at', path: 'updatedAt', type: 'date' },
    { col: 'label_ver', path: 'labelVer', type: 'text' },
    { col: 'provenance', path: 'provenance', type: 'json' },
    jsonArray('label_history', 'labelHistory'),
    { col: 'consent', path: 'consent', type: 'json' },
    jsonArray('consent_to', 'consentTo'),
    jsonArray('share_requests', 'shareRequests'),
    jsonArray('unavailable_tools', 'unavailableTools'),
    // who asked a row and the question an answer replies to, its change stamp, and a removal: a removed row is kept as an
    // emptied marker, as on MongoDB, which every read skips (conversation_0010)
    { col: 'author_user_id', path: 'authorUserId', type: 'oid' },
    { col: 'requested_by', path: 'requestedBy', type: 'oid' },
    { col: 'in_reply_to', path: 'inReplyTo', type: 'oid' },
    { col: 'change_rev', path: 'changeRev', type: 'int' },
    { col: 'removed_at', path: 'removedAt', type: 'date' },
    { col: 'removed_by', path: 'removedBy', type: 'oid' },
    // the content revision: moved by every write of the row's text, absent (NULL) on a row never rewritten (conversation_0015)
    { col: 'content_rev', path: 'contentRev', type: 'int' },
  ],
  derived: [],
  // An answer with no confidence is saved with `confidence: null` (the legacy chat and the durable projection both; R48MIGFIX-1):
  // every reader treats null and absent alike, and the column holds NULL for both.
  nullOk: ['confidence'],
  transforms: [
    {
      name: 'confidence null compared as absent (no confidence, as the column keeps it)',
      apply(doc: Doc): boolean {
        if (doc.confidence !== null) return false;
        delete doc.confidence;
        return true;
      },
    },
    {
      name: 'command without args read as args {} (the schema default)',
      apply(doc: Doc): boolean {
        const c = doc.command as Doc | null | undefined;
        if (!c || typeof c !== 'object' || c.args !== undefined) return false;
        c.args = {};
        return true;
      },
    },
  ],
  dropped: [
    {
      path: 'sourceRecordIds',
      reason:
        'messages keep no source-record list; the citations hold the records',
    },
    {
      path: 'answerMatchType',
      reason:
        'marks a capability card answer for display; the PostgreSQL store keeps none, and the card reads as an answer',
    },
  ],
};

export const searches: CollectionMapping = {
  collection: 'searches',
  repository: 'semantic-search',
  table: 'conversation.semantic_searches',
  idCol: 'id',
  orgPath: 'orgId',
  orgCol: 'org_id',
  versionCol: 'version',
  nullsCol: 'nulls',
  fields: [
    { col: 'org_id', path: 'orgId', type: 'oid' },
    { col: 'query', path: 'query', type: 'text' },
    { col: 'result_limit', path: 'limit', type: 'int' },
    { col: 'user_id', path: 'userId', type: 'oid' },
    { col: 'citation_ids', path: 'citationIds', type: 'oid_array' },
    { col: 'records', path: 'records', type: 'json', readAbsentAs: {} },
    { col: 'is_shared', path: 'isShared', type: 'bool', readAbsentAs: false },
    { col: 'share_link', path: 'shareLink', type: 'text' },
    {
      col: 'is_archived',
      path: 'isArchived',
      type: 'bool',
      readAbsentAs: false,
    },
    { col: 'archived_by', path: 'archivedBy', type: 'oid', presence: 'listed' },
    { col: 'created_at', path: 'createdAt', type: 'date' },
    { col: 'updated_at', path: 'updatedAt', type: 'date' },
  ],
  children: [sharedChild('conversation.semantic_search_members', 'search_id')],
  derived: [],
  dropped: [
    {
      path: 'recordKeys',
      reason:
        "finds the searches that list a deleted record; PostgreSQL indexes the records' own keys",
    },
  ],
  transforms: [
    sharedTransform,
    {
      name: 'absent citationIds read as []',
      apply(doc: Doc): boolean {
        if (doc.citationIds !== undefined) return false;
        doc.citationIds = [];
        return true;
      },
    },
  ],
};

export const citations: CollectionMapping = {
  collection: 'citations',
  repository: 'conversation',
  table: 'conversation.citations',
  idCol: 'id',
  // a citation has no organisation of its own: the one inside its metadata (a string) owns the row
  orgPath: 'metadata.orgId',
  orgCol: 'org_id',
  versionCol: 'version',
  fields: [
    { col: 'content', path: 'content', type: 'text' },
    { col: 'chunk_index', path: 'chunkIndex', type: 'int' },
    { col: 'citation_type', path: 'citationType', type: 'text' },
    { col: 'metadata', path: 'metadata', type: 'json' },
    { col: 'created_at', path: 'createdAt', type: 'date' },
    { col: 'updated_at', path: 'updatedAt', type: 'date' },
  ],
  // org_id, record_id and record_name are copies of metadata.orgId, .recordId and .recordName (checked by the invariants below)
  derived: ['org_id', 'record_id', 'record_name'],
  transforms: [
    {
      // The rules every citation write keeps (citation-fields.ts): a row a raw MongoDB write left unclean is not copied so.
      name: 'citation fields cleaned',
      apply(doc: Doc): boolean {
        const r = cleanStoredCitation(doc);
        if (r.changed) Object.assign(doc, r.doc);
        return r.changed;
      },
    },
  ],
};

export const redactedRecords: CollectionMapping = {
  collection: 'redactedRecords',
  repository: 'conversation',
  table: 'conversation.redacted_records',
  idCol: 'id',
  stringId: true,
  orgPath: 'orgId',
  orgCol: 'org_id',
  fields: [
    { col: 'org_id', path: 'orgId', type: 'oid' },
    { col: 'record_id', path: 'recordId', type: 'text' },
    { col: 'at', path: 'at', type: 'date' },
    // The redaction version it finished at, and when; absent while unfinished (conversation_0018).
    { col: 'version', path: 'version', type: 'int' },
    { col: 'done_at', path: 'doneAt', type: 'date' },
    // The request that reached it last, which only its caller finishes.
    { col: 'request', path: 'request', type: 'text' },
  ],
  derived: [],
};

export const citationVerifications: CollectionMapping = {
  collection: 'citationVerifications',
  repository: 'citation-verification',
  table: 'conversation.citation_verifications',
  idCol: 'id',
  stringId: true,
  orgPath: 'orgId',
  orgCol: 'org_id',
  fields: [
    { col: 'org_id', path: 'orgId', type: 'text' },
    { col: 'citation_id', path: 'citationId', type: 'text' },
    { col: 'status', path: 'status', type: 'text' },
    {
      col: 'last_verified_at',
      path: 'lastVerifiedAt',
      type: 'date',
      presence: 'null',
    },
    {
      col: 'verified_revision',
      path: 'verifiedRevision',
      type: 'text',
      presence: 'null',
    },
    { col: 'checks', path: 'checks', type: 'json' },
    { col: 'policy_mode', path: 'policy.mode', type: 'text' },
    {
      col: 'policy_max_age_ms',
      path: 'policy.maxAgeMs',
      type: 'bigint',
      presence: 'null',
    },
    {
      col: 'last_attempt_at',
      path: 'lastAttemptAt',
      type: 'date',
      presence: 'null',
    },
    {
      col: 'last_attempt_status',
      path: 'lastAttemptStatus',
      type: 'text',
      presence: 'null',
    },
    { col: 'version', path: 'version', type: 'bigint' },
  ],
  derived: [],
};

export const CONVERSATION_MAPPINGS: CollectionMapping[] = [
  chatSessions,
  chatSessionMessages,
  searches,
  citations,
  redactedRecords,
  citationVerifications,
];

export const CONVERSATION_IGNORED: IgnoredCollection[] = [
  {
    collection: 'conversations',
    reason:
      'boot migration chat_sessions must have run; preflight is red while they hold documents',
  },
  {
    collection: 'agentconversations',
    reason:
      'boot migration chat_sessions must have run; preflight is red while they hold documents',
  },
  {
    collection: 'chatAnswerClosures',
    reason:
      "the reader check's closures of answer versions, a cache: PostgreSQL makes each again from the labels on its first read",
    tables: ['conversation.answer_closures'],
  },
];

/**
 * Invariants on the copied rows: each query returns the ids that break the rule (none is the pass). Unlike the mappers they
 * look at the rows as stored, so a wrong organisation stamp that row policies do not stop is found here.
 */
export const CONVERSATION_INVARIANTS: Array<{ name: string; sql: string }> = [
  {
    name: 'a citation belongs to the organisation of the message that cites it',
    // expanded once, then hash-joined: a containment test per citation would scan every message for every citation
    sql: `SELECT c.id FROM conversation.citations c
            JOIN (SELECT m.org_id, e->>'citationId' AS cid FROM conversation.chat_messages m, jsonb_array_elements(m.citations) e
                   WHERE jsonb_typeof(m.citations) = 'array') x ON x.cid = c.id WHERE x.org_id <> c.org_id`,
  },
  {
    name: 'a citation belongs to the organisation of the saved search that lists it',
    sql: `SELECT c.id FROM conversation.citations c JOIN (SELECT s.org_id, unnest(s.citation_ids) AS cid FROM conversation.semantic_searches s) x ON x.cid = c.id
            WHERE x.org_id <> c.org_id`,
  },
  {
    name: 'a citation row repeats its metadata (organisation, record id and name)',
    sql: `SELECT c.id FROM conversation.citations c
            WHERE c.org_id <> c.metadata->>'orgId' OR c.record_id <> c.metadata->>'recordId' OR c.record_name IS DISTINCT FROM c.metadata->>'recordName'`,
  },
  {
    name: "no message's change stamp is past its session's counter (a new stamp would repeat it)",
    sql: `SELECT m.id FROM conversation.chat_messages m JOIN conversation.chat_sessions s ON s.org_id = m.org_id AND s.id = m.session_id
            WHERE m.change_rev > s.rev`,
  },
  {
    name: 'no message is beyond the session allocator (next_seq is the last position handed out)',
    sql: `SELECT s.id FROM conversation.chat_sessions s WHERE EXISTS (SELECT 1 FROM conversation.chat_messages m WHERE m.org_id = s.org_id AND m.session_id = s.id AND m.seq > s.next_seq)`,
  },
];

citations.invariants = CONVERSATION_INVARIANTS;
