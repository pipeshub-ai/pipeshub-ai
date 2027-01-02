/**
 * PostgreSQL implementation of the conversation repository (`DOC_STORE=postgres`).
 *
 * Every statement names the org as `$1` in every reference to a table (the row policy is the second line of defence,
 * not the first; an extension that partitions by org prunes on it). The org comes from the unit of work (the ambient org context); an
 * `orgId` argument must equal it. Methods given a `tx` use it; methods that are not, join the unit already open in
 * the async context or open their own. The run lease always opens its own: it must never share a transaction with
 * a turn.
 *
 * Statements are static text with `@{NAME}` markers for shared column lists and predicates; values are always
 * parameters. Author-only message columns (tools, reasoning, parts, reference data) are projected per row inside
 * SQL, so another viewer's copy is never read from the table.
 */
import {
  shownTitle,
  THREAD_TITLE,
  UNTITLED_CHAT,
} from '../../../libs/utils/quoted-selection';
import {
  cameWithThreadText,
  THREAD_FORMS,
  THREAD_OPENING,
} from '../../../libs/utils/thread-text';
import { STEP_KEYS } from './message-label-fields';
import { randomUUID } from 'crypto';
import { pgRuntime, withJobsUow } from '../../db';
import {
  forEnumeratedOrg,
  orgContextStorage,
  system,
} from '../../context/orgContext';
import type { Tx as PgKernelTx } from '../../db';
import { CONVERSATION_STATUS } from '../../../modules/enterprise_search/constants/constants';
import { BadRequestError, InternalServerError } from '../../errors/http.errors';
import { ConflictError, NotFoundError } from '../errors';
import { stripNul } from '../strip-nul';
import {
  Params,
  asOrg,
  assertOrg,
  fill,
  inUnit,
  likeEscape,
  newObjectId,
  oidOf,
  oidsOf,
  unescapeRegex,
} from '../pg-util';
import { replaceMembers } from '../members';
import {
  archivedLabelHistory,
  replacedLabelHistory,
  sealAnswerForStorage,
} from '../../../modules/enterprise_search/services/conversation/privacy/label';
import type {
  FilePutBy,
  IMessage,
} from '../../../modules/enterprise_search/types/conversation.interfaces';
import { durableSessionAdmits } from './durable-session';
import type { Tx } from '../uow';
import {
  CitationSqlRow,
  MODEL_FIELDS,
  MessageSqlRow,
  SessionRow,
  citationDto,
  messageDto,
  sessionDto,
  storedAttachments,
  storedFeedback,
  storedMessage,
  storedModelInfo,
} from './pg-rows';
import { storedCitationMetadata } from './stored-shapes';
import {
  asOfItsOwner,
  chatsHolding,
  questionAfterEdit,
  HANDED_OVER,
  keepEarlierOwners,
  attachingRow,
  carryingRow,
  rowsCarrying,
  whoPutFiles,
  type CarryingRow,
  type FileRow,
  type HandedChat,
  type RowAuthorship,
} from './chat-files';
import { asItsWriters, TURN_WRITER } from './hand-overs/turn-writer';
import {
  cleanBlockFill,
  cleanCitation,
  logDroppedCitationFields,
} from './citation-fields';
import type {
  AgentArchiveGroup,
  ArchivedSearchResult,
  AttachmentsAndCitedRecords,
  ChatFileRef,
  ChatHoldingFiles,
  ChatSessionDto,
  CitationBlockFill,
  CitationDto,
  ConversationRepository,
  MessageDto,
  ConversationChange,
  ConversationChangeKind,
  AnswerQuestionRef,
  PartVersionDto,
  SessionStateDto,
  ConversationStateDto,
  MessageRow,
  NewCitation,
  NewMessage,
  QuestionFiles,
  QuestionWriter,
  NewSession,
  ContentMatches,
  VisibleSummaryRow,
  RunReservation,
  RunStateChange,
  SessionActor,
  SessionListQuery,
  SessionPage,
  SessionScope,
  SessionShareDto,
  SessionSummary,
  HarnessSessionRow,
  HarnessSessionPatch,
  DurableRows,
  DurableRowsWrite,
  NewSessionError,
  DurableSessionState,
  HarnessLedgerDto,
  HarnessVersionDto,
  ErasureRequestDto,
  SessionDeletionDto,
  RecordRedactionDto,
  RedactionRequestRef,
  UserSessionDto,
  MessageLabelRow,
  LabelledAnswerRow,
  RunStepsRow,
  AnswerConsentDto,
  EndedAnswerShare,
  AnswerClosureDoc,
  AnswerConsentChange,
  AnswerRowRef,
  ClosedShareRequestState,
  NewAnswerShare,
  ShareRequestDto,
  ShareMarkRow,
  OpeningMessageDto,
  DeletedSessionCursor,
  DeletedSessionDto,
  ExpiredTemporaryCursor,
  ExpiredTemporaryDto,
  IdleRunSession,
  UndatedDeletedSession,
  AgentSessionInProject,
  SessionAttachmentRef,
  EditionRowFilter,
  EditionSessionFilter,
  RowWriteOptions,
  SessionDetailDto,
  SessionLookup,
  TurnSessionPatch,
  ConversationListPart,
  ConversationListQuery,
  ConversationListSection,
  ContentCandidates,
  ContentSearchLimits,
  SessionPlaces,
  ListAccess,
  ListScope,
  OwnedForHandover,
} from './types';
import {
  CHAT_ATTACHMENT_CONNECTOR,
  MAX_ANSWER_LOOKUP,
  MAX_CONVERSATION_ERRORS,
  SessionExistsError,
} from './types';
import type { StoredMessage } from './pg-rows';
import type { Importable, ImportStats, NeutralDoc } from '../import';
import { importConversationDocs } from './pg-import';
import * as answerShares from './answer-shares/pg';
import { unusedCitationIds } from './citations';
import {
  NOTE_KEYS,
  REDACT_PAGE,
  namesGraphRecord,
  readRecordIds,
  redactableRecordIds,
  redactedCitationMetadata,
  goneRecordsOf,
  mentionsAny,
  rowWithoutRecords,
  redactionExpiredApprovals,
  uniqueApprovals,
  type SettledApproval,
  toolsWithoutResults,
  CURRENT_REDACTION_VERSION,
} from './record-redaction';
import { kernelTx } from '../pg';
import { dropVerificationsOf } from '../citation-verification/pg';
import { orgOrJobsUnit } from '../agent-harness/pg-documents/org-or-jobs';
import { appendPgChanges } from './change-rows/pg';
import {
  audienceOf,
  changesOfRows,
  sessionChanges,
  sharingOf,
} from './changes';
import { PART_AUTHOR_FIELD } from '../../../modules/agent-harness/domain/memory-parts';
import { readsDeleted } from '../../../modules/agent-harness/domain/sources-given';

const ACTIVE_RUN_WINDOW_MS = 10 * 60 * 1000;
const ACTIVE_RUN_SETTLE_MS = 15_000;
const ACTIVE_RUN_POLL_MS = 250;
const LIVE = CONVERSATION_STATUS.INPROGRESS;

const SESSION_COLS = `s.id, s.session_type, s.user_id, s.initiator, s.title, s.is_shared, s.share_link, s.is_deleted, s.deleted_by,
  s.is_archived, s.archived_by, s.last_activity_at, s.status, s.fail_reason, s.next_seq, s.model_info, s.conversation_errors, s.metadata,
  s.agent_key, s.conversation_source, s.compacted_summary, s.compacted_at_turn_index, s.compacted_at_timestamp, s.project_id,
  s.project_visibility, s.version, s.nulls, s.is_pinned, s.rev, s.is_temporary, s.expires_at, s.created_at, s.updated_at`;
const SHARED_WITH = `COALESCE((SELECT jsonb_agg(jsonb_build_object('userId', m.user_id, 'accessLevel', m.access_level, '_id', m.entry_id) ORDER BY m.pos)
  FROM conversation.chat_session_members m WHERE m.org_id = $1 AND m.session_id = s.id), '[]'::jsonb) AS shared_with`;

/** Of a row whose chat was handed over, whose the chat is and was (`asOfItsOwner`). */
const HANDED_CHAT = `(SELECT jsonb_build_object('ownerId', h.user_id, 'handedOver', h.metadata->'${HANDED_OVER}')
  FROM conversation.chat_sessions h WHERE h.org_id = m.org_id AND h.id = m.session_id AND h.metadata ? '${HANDED_OVER}') AS handed`;
/** The row `m` was written while its chat was its present owner's (`ownerAt`), or names them as its sender. */
const IN_OWNERS_TIME = `NOT EXISTS (SELECT 1 FROM conversation.chat_sessions h,
    LATERAL (SELECT e->>'from' AS owner FROM jsonb_array_elements(h.metadata->'${HANDED_OVER}') WITH ORDINALITY AS t(e, i)
      WHERE (e->>'seq')::bigint >= m.seq ORDER BY i LIMIT 1) before
  WHERE h.org_id = m.org_id AND h.id = m.session_id AND h.metadata ? '${HANDED_OVER}' AND before.owner <> h.user_id
    AND m.sender_id IS DISTINCT FROM h.user_id)`;
/** The row `m` names who asked, or is its chat's present owner's: one that names no one is the owner's of its time. */
const NAMED_OR_OWNERS = `(COALESCE(m.requested_by, m.author_user_id) IS NOT NULL OR ${IN_OWNERS_TIME})`;
/** The row `m` is not someone else's, or nobody's, by its turn's question (`TURN_WRITER`), read by its chat's owner. */
const NOT_OTHERS_TURN = `(SELECT s.user_id = COALESCE(${TURN_WRITER}, s.user_id)
  FROM conversation.chat_sessions s WHERE s.org_id = m.org_id AND s.id = m.session_id)`;

// The label columns (provenance, label_history) are left out on purpose: no statement that returns rows names them.
const MESSAGE_COLS = `m.id, m.session_id, m.seq, m.message_type, m.content, m.content_format, m.status, m.confidence,
  m.citations, m.follow_up_questions, m.feedback, m.metadata, m.model_info, m.applied_filters, m.attachments, m.reference_data,
  m.tools, m.reasoning, m.parts, m.unavailable_tools, m.label_ver, m.created_at, m.updated_at, m.sender_id, m.harness, m.author_user_id,
  m.requested_by, m.in_reply_to, m.change_rev, m.consent, ${HANDED_CHAT}, ${TURN_WRITER} AS turn_writer`;
/**
 * What the reader check reads of a message (`MESSAGE_LABEL_FIELDS`): the label and its archive, the text and steps it
 * is hashed over, who asked, the run that wrote it with what that read and was given, and its share with whom it covers. Never returned to a client.
 */
const LABEL_COLS = `m.id, m.session_id, m.seq, m.message_type, m.content, m.parts, m.label_ver, m.provenance, m.label_history,
  m.created_at, m.removed_at, m.requested_by, m.author_user_id, m.harness->>'runId' AS run_id, m.harness->'sourcesRead' AS sources_read,
  m.harness->'sourcesGiven' AS sources_given, COALESCE(m.harness->>'copied' = 'true', false) AS copied, m.consent, m.consent_to, m.sender_id,
  ${HANDED_CHAT}, ${TURN_WRITER} AS turn_writer`;
/** A list of steps with only what `STEP_KEYS` names of each; `below` is what is read of its sub-steps. */
const stepsOf = (list: string, step: string, below: string): string =>
  `CASE WHEN jsonb_typeof(${list}) = 'array' THEN (SELECT jsonb_agg(CASE WHEN jsonb_typeof(${step}) = 'object'
      THEN jsonb_strip_nulls(jsonb_build_object(${STEP_KEYS.map((key) => `'${key}', ${step}->'${key}'`).join(', ')})) ||
        CASE WHEN ${step}->'parts' IS NULL THEN '{}'::jsonb ELSE jsonb_build_object('parts', ${below}) END
      ELSE ${step} END ORDER BY ${step}_at) FROM jsonb_array_elements(${list}) WITH ORDINALITY AS ${step}_list(${step}, ${step}_at))
    ELSE ${list} END`;
/** The steps `listStepsOfRuns` reads: two levels cut to what is needed, the rest as stored. */
const STEPS_OF_ROW = stepsOf(
  'm.parts',
  's',
  stepsOf("s->'parts'", 'u', "u->'parts'"),
);
interface LabelSqlRow {
  id: string;
  session_id: string;
  seq: number;
  message_type: string;
  content: string;
  parts: unknown[];
  label_ver: string | null;
  provenance: unknown;
  label_history: unknown[] | null;
  created_at: Date;
  removed_at: Date | null;
  requested_by: string | null;
  author_user_id: string | null;
  run_id: string | null;
  sources_read: unknown;
  sources_given: unknown;
  copied: boolean;
  consent: unknown;
  consent_to: unknown[];
  sender_id: string | null;
  handed: HandedChat | null;
  turn_writer: string | null;
}
const storedLabelRow = (r: LabelSqlRow, orgId: string): MessageLabelRow => ({
  _id: r.id,
  sessionId: r.session_id,
  orgId,
  seq: r.seq,
  messageType: r.message_type,
  content: r.content,
  parts: r.parts,
  createdAt: r.created_at,
  ...(r.label_ver !== null && { labelVer: r.label_ver }),
  ...(r.provenance !== null && { provenance: r.provenance }),
  ...(r.label_history !== null && { labelHistory: r.label_history }),
  ...(r.removed_at !== null && { removedAt: r.removed_at }),
  ...(r.requested_by !== null && { requestedBy: r.requested_by }),
  ...(r.author_user_id !== null && { authorUserId: r.author_user_id }),
  ...(r.sender_id !== null && { senderId: r.sender_id }),
  ...(r.run_id !== null && { runId: r.run_id }),
  ...(r.sources_read != null && { sourcesRead: r.sources_read }),
  ...(r.sources_given != null && { sourcesGiven: r.sources_given }),
  ...(r.copied && { copied: true }),
  ...(r.consent !== null && { consent: r.consent }),
  ...(r.consent_to.length > 0 && { consentTo: r.consent_to }),
});
const labelRow = (r: LabelSqlRow, orgId: string): MessageLabelRow =>
  asOfItsOwner(
    asItsWriters(storedLabelRow(r, orgId), r.turn_writer),
    r.handed ?? undefined,
  );
/** A removed row stays, emptied, as a marker that it changed; every read of a chat's rows skips it. */
const LIVE_ROW = 'm.removed_at IS NULL';

/** Who a message row names as its writer (`writerOf`). */
const ROW_WRITER = `COALESCE(m.sender_id, m.author_user_id, CASE WHEN m.harness->>'copied' = 'true' THEN NULL ELSE m.requested_by END)`;
const CITATION_COLS = `c.id, c.content, c.chunk_index, c.citation_type, c.metadata, c.version, c.created_at, c.updated_at`;

/** The user is `$5` wherever these are used. */
const IS_WRITER = `EXISTS (SELECT 1 FROM conversation.chat_session_members w
  WHERE w.org_id = $1 AND w.session_id = s.id AND w.user_id = $5::text AND w.access_level = 'write')`;
const IS_MEMBER = `EXISTS (SELECT 1 FROM conversation.chat_session_members w
  WHERE w.org_id = $1 AND w.session_id = s.id AND w.user_id = $5::text)`;
/** The owner. A member a chat is shared with can read it but not continue, cancel or regenerate it. */
const OWNER = `s.user_id = $5::text`;
/** Who may delete or archive a chat: the person who started it, or a member it was shared with for writing. */
const INITIATOR_OR_WRITER = `(s.user_id = $5::text AND (s.initiator = $5::text OR ${IS_WRITER}))`;
/** An agent chat for the owner, or for a member it is shared with (at write level when asked); an archived chat is not shared on. */
const AGENT_READ = `(s.user_id = $5::text OR (s.is_shared AND NOT s.is_archived AND ${IS_MEMBER}))`;
const AGENT_WRITE = `(s.user_id = $5::text OR (s.is_shared AND NOT s.is_archived AND ${IS_WRITER}))`;

const quotedSql = (text: string): string => `'${text.replace(/'/g, "''")}'`;
/** A row's words as they are read (`asTyped`): of a question kept with what its thread said, the typed ones. */
const TYPED_WORDS = `CASE ${THREAD_FORMS.map(
  ({ open, mark }) =>
    `  WHEN m.content ~ ${quotedSql(`^${open}`)} AND m.content ~ ${quotedSql(mark)} THEN regexp_replace(m.content, ${quotedSql(`^.*${mark}`)}, '')`,
).join(
  '\n',
)} ${THREAD_FORMS.map(({ open }) => `WHEN m.content ~ ${quotedSql(`^${open}`)} THEN ''`).join(' ')} ELSE m.content END`;

const MACROS = {
  S: `${SESSION_COLS}, ${SHARED_WITH}`,
  SC: SESSION_COLS,
  M: MESSAGE_COLS,
  L: LABEL_COLS,
  LIVE: LIVE_ROW,
  NAMED: NAMED_OR_OWNERS,
  NOT_OTHERS_TURN,
  OWNERS_TIME: IN_OWNERS_TIME,
  C: CITATION_COLS,
  OW: OWNER,
  W: IS_WRITER,
  MEM: IS_MEMBER,
  WRITER: ROW_WRITER,
  HANDED: HANDED_OVER,
  TYPED: TYPED_WORDS,
};
const SQL = (text: string, extra: Record<string, string> = {}): string =>
  fill(text, { ...extra, ...MACROS });

/** Parameters, in this order, of every `FIND`: org, id, kind or null, agent key or null, user. */
const FIND = `/* pipeshub:conversation.find_session */ SELECT @{S} FROM conversation.chat_sessions s
  WHERE s.org_id = $1 AND s.id = $2::text AND ($3::text IS NULL OR s.session_type = $3) AND ($4::text IS NULL OR s.agent_key = $4)
    AND NOT s.is_deleted AND @{PRED}`;
const BY_ID = SQL(
  `/* pipeshub:conversation.session_by_id */ SELECT @{S} FROM conversation.chat_sessions s WHERE s.org_id = $1 AND s.id = $2::text`,
);
const find = (predicate: string): string => SQL(FIND, { PRED: predicate });

const FIND_FOR_TURN = find('@{OW}');
// Whoever owns it: the user parameter is named only so that its type is known.
const FIND_LIVE = find('($5::text IS NULL OR TRUE)');
const FIND_LIVE_UNARCHIVED = find(
  '($5::text IS NULL OR TRUE) AND NOT s.is_archived',
);
const FIND_AGENT_WRITE = find(AGENT_WRITE);
const FIND_OWNED_BY_INITIATOR = find(
  's.user_id = $5::text AND s.initiator = $5::text',
);
const FIND_OWNED = find('s.user_id = $5::text');
const FIND_FOR_SHARE = find('s.user_id = $5::text AND s.initiator = $5::text');
const FIND_FOR_UNSHARE = find('s.initiator = $5::text');
const FIND_DELETABLE = find(INITIATOR_OR_WRITER);
/** No check of who asks (the guard made it); `$5` is still typed, as every `FIND` passes it. */
const FIND_GRANTED = find('$5::text IS NOT NULL');
const LOCK_SESSION = `/* pipeshub:conversation.lock_session */ SELECT 1 FROM conversation.chat_sessions s
  WHERE s.org_id = $1 AND s.id = $2::text FOR UPDATE`;
const FIND_FOR_FEEDBACK_CHAT = find(
  '(s.initiator = $5::text OR (s.is_shared AND @{MEM}))',
);
const FIND_AGENT_READ = find(AGENT_READ);

const PG_INTERNAL_SESSION_FIELDS: ReadonlySet<string> = new Set([
  'sessionType',
  'nextSeq',
]);

const LEAN_SHAPE = { doc: false, version: false } as const;
const DOC_SHAPE = { doc: true, version: true } as const;

const scopeArgs = (scope: SessionScope): [string, string | null] => [
  scope.kind,
  scope.kind === 'agent' ? (scope.agentKey ?? null) : null,
];

const SORT_COLUMNS: Record<string, string> = {
  isPinned: 'is_pinned',
  lastActivityAt: 'last_activity_at',
  createdAt: 'created_at',
  updatedAt: 'updated_at',
  title: 'title',
  _id: 'id',
};

/** Whether a title is a Slack thread's words, and the title as it is shown (`shownTitle`), which a list goes by. */
const isThreadTitle = (alias: string): string =>
  `COALESCE(${alias}title ~ '${THREAD_TITLE}', false)`;
/** Whether a title holds the words `like` matches, as it is shown: a stored one is read through its index. */
const titleLikeSql = (alias: string, like: string): string =>
  `((${alias}title ILIKE ${like} AND NOT ${isThreadTitle(alias)}) OR ('${UNTITLED_CHAT}' ILIKE ${like} AND ${isThreadTitle(alias)}))`;
const shownTitleSql = (alias: string): string =>
  `CASE WHEN ${isThreadTitle(alias)} THEN '${UNTITLED_CHAT}' ELSE ${alias}title END`;

/** Ties follow the first sort key's direction (descending when there is none): equal timestamps keep creation order. */
const tieDirection = (sort: Record<string, 1 | -1>): 'ASC' | 'DESC' =>
  Object.values(sort)[0] === 1 ? 'ASC' : 'DESC';

/** The document store's order: missing values first when ascending, last when descending; the id breaks ties. */
function orderBy(sort: Record<string, 1 | -1>, alias: string): string {
  const parts = Object.entries(sort)
    .filter(([key]) => Object.hasOwn(SORT_COLUMNS, key))
    .map(
      ([key, dir]) =>
        `${key === 'title' ? shownTitleSql(alias) : `${alias}${SORT_COLUMNS[key]}`} ${dir === 1 ? 'ASC NULLS FIRST' : 'DESC NULLS LAST'}`,
    );
  if (!('_id' in sort)) parts.push(`${alias}id ${tieDirection(sort)}`);
  return parts.join(', ');
}

const likeOf = (escapedRegex: string): string =>
  `%${likeEscape(unescapeRegex(escapedRegex))}%`;

/**
 * Each way's own archive rule, whatever archive state the list asks for (as `accessPaths` reads it): the owner archiving
 * an agent chat takes it away from the people it was shared with, and archiving any chat takes it from the project.
 */
const MEMBER_ARCH = "AND NOT (s.is_archived AND s.session_type = 'agent')";
const PROJECT_ARCH = 'AND NOT s.is_archived';

/** The ways a viewer can see sessions in a typed query, and the conditions every row meets (`s.org_id = $1` first). */
interface Plan {
  common: string;
  /** the caller's placeholder, allocated only when the owned or member way reads it (an unread one has no type) */
  user?: string;
  owned: boolean;
  /** what the owned way adds to `common`: in a shared section, only the caller's shared or project-readable chats */
  ownedOnly: string;
  member?: { writeOnly: boolean };
  /** the placeholder holding the accessible project ids */
  project?: string;
  /** the member way's archive rule for the kinds this query reaches (`MEMBER_ARCH`) */
  memberArch: string;
  /** the same three ways as one condition, for a lookup by id */
  access: string;
}

/** A typed list query as this store plans it, with what a list part adds to the typed session query. */
type PlanQuery = SessionListQuery & {
  /** With `shared`: the member branch too (false: shared means the project branch only). */
  memberRows?: boolean;
  /** Plain and agent chats alike. */
  anyKind?: boolean;
  status?: string;
  agentKeysExcluded?: readonly string[];
  excludedProjectIds?: readonly string[];
  /** `archived` means what it says for a chat list too (`any`: no archive condition). */
  archivedAsGiven?: boolean;
  /** Plain chats only, in a list of agent chats: no row. */
  matchesNothing?: boolean;
  /** One section of the list for its caller (`ConversationListFilter.section`). */
  section?: ConversationListSection;
};

export function planOf(q: PlanQuery, p: Params): Plan {
  p.add(q.orgId); // $1
  const chat = q.scope.kind === 'chat';
  const ownedWay = chat ? q.owned : q.owned !== false;
  // The caller's own section holds only their private chats, which no membership and no shared project reaches: a
  // branch for either would read every chat of theirs in the project and keep none.
  const ownSection = q.section === 'own';
  const memberWay =
    !ownSection &&
    Boolean(chat ? q.shared : q.sharedAccess) &&
    q.memberRows !== false;
  const user = ownedWay || memberWay ? p.add(q.userId) : undefined;
  const bothKinds =
    q.anyKind || (chat && q.shared && !q.owned && q.sharedIncludesAgentChats);
  const common = [
    's.org_id = $1',
    'NOT s.is_deleted',
    bothKinds
      ? "s.session_type IN ('chat', 'agent')"
      : `s.session_type = ${p.add(q.scope.kind)}`,
  ];
  if (q.scope.kind === 'agent' && q.scope.agentKey)
    common.push(`s.agent_key = ${p.add(q.scope.agentKey)}`);
  if (q.matchesNothing) common.push('FALSE');
  // a chat list defaults to unarchived unless its query says otherwise (`archivedAsGiven`)
  if (
    chat &&
    q.archived !== 'only' &&
    !(q.archivedAsGiven && q.archived !== 'no')
  )
    common.push('NOT s.is_archived');
  if (q.id) common.push(`s.id = ${p.add(oidOf(q.id) ?? '')}::text`);
  if (q.projectFilter?.kind === 'unassigned')
    common.push('s.project_id IS NULL');
  else if (q.projectFilter)
    common.push(
      `s.project_id = ${p.add(oidOf(q.projectFilter.id) ?? '')}::text`,
    );
  if (q.search !== undefined) {
    const title = titleLikeSql('s.', p.add(likeOf(q.search)));
    const ids = oidsOf(q.contentMatchIds ?? []);
    common.push(
      ids.length ? `(${title} OR s.id = ANY(${p.add(ids)}::text[]))` : title,
    );
  }
  if (q.startDate) common.push(`s.created_at >= ${p.add(q.startDate)}`);
  if (q.endDate) common.push(`s.created_at <= ${p.add(q.endDate)}`);
  if (q.isSharedFilter !== undefined)
    common.push(`s.is_shared = ${p.add(q.isSharedFilter)}`);
  if (q.section) {
    const own = `s.user_id = ${p.add(q.userId)}::text AND NOT s.is_shared AND s.project_visibility IS DISTINCT FROM 'project'`;
    common.push(q.section === 'own' ? `(${own})` : `NOT (${own})`);
  }
  if (q.status !== undefined) common.push(`s.status = ${p.add(q.status)}`);
  if (q.agentKeysExcluded?.length)
    common.push(
      `(s.agent_key IS NULL OR NOT s.agent_key = ANY(${p.add([...q.agentKeysExcluded])}::text[]))`,
    );
  const leftOut = oidsOf(q.excludedProjectIds ?? []);
  if (leftOut.length)
    common.push(
      `(s.project_id IS NULL OR NOT s.project_id = ANY(${p.add(leftOut)}::text[]))`,
    );
  // `no` on an agent list too (a chat list took it above)
  if (q.archived === 'notTrue' || (q.archived === 'no' && !chat))
    common.push('NOT s.is_archived');
  else if (q.archived === 'only')
    common.push(
      `s.is_archived AND (s.archived_by IS NOT NULL OR 'archived_by' = ANY(s.nulls))`,
    );
  if (!(q.id && q.includeTemporary)) common.push('NOT s.is_temporary');
  const projects = oidsOf(q.accessibleProjectIds ?? []);
  const plan: Plan = {
    common: common.join(' AND '),
    user,
    owned: false,
    // Implied by the shared section's condition for the caller's own chats; said here so that the way reads the index of
    // those alone (`chat_sessions_owner_project_shared`), not every private chat of theirs in the project.
    ownedOnly:
      q.section === 'shared'
        ? "AND (s.is_shared OR s.project_visibility = 'project')"
        : '',
    access: '',
    memberArch: bothKinds ? MEMBER_ARCH : chat ? '' : 'AND NOT s.is_archived',
  };
  const access: string[] = [];
  const memberSql = (writeOnly: boolean): string =>
    `(s.is_shared ${plan.memberArch} AND EXISTS (SELECT 1 FROM conversation.chat_session_members w WHERE w.org_id = $1 AND w.session_id = s.id AND w.user_id = ${user ?? ''}::text${writeOnly ? " AND w.access_level = 'write'" : ''}))`;
  const writeOnly = !chat && q.sharedAccess === 'write';
  if (ownedWay) {
    plan.owned = true;
    access.push(`s.user_id = ${user ?? ''}::text`);
  }
  if (memberWay) {
    plan.member = { writeOnly };
    access.push(memberSql(writeOnly));
  }
  if (!ownSection && projects.length && (chat ? q.shared : true)) {
    plan.project = p.add(projects);
    access.push(
      `(s.project_id = ANY(${plan.project}::text[]) AND s.project_visibility = 'project' ${PROJECT_ARCH})`,
    );
  }
  plan.access = access.length ? `(${access.join(' OR ')})` : 'FALSE';
  return plan;
}

/** The ways to a session, each a static statement fragment (the org is `$1`); @{LEVEL} narrows a membership to write access. */
const WAY = {
  owned: {
    page: '(SELECT @{COLS} FROM conversation.chat_sessions s WHERE @{COMMON} AND s.user_id = @{USER}::text @{OWNED} ORDER BY @{ORDER_S} LIMIT @{TAKE})',
    count:
      '/* pipeshub:conversation.count_sessions */ SELECT s.id FROM conversation.chat_sessions s WHERE @{COMMON} AND s.user_id = @{USER}::text @{OWNED}',
  },
  member: {
    page: `(SELECT @{COLS} FROM conversation.chat_session_members w JOIN conversation.chat_sessions s ON s.org_id = $1 AND s.id = w.session_id
       WHERE w.org_id = $1 AND w.user_id = @{USER}::text @{LEVEL} AND s.is_shared @{MARCH} AND @{COMMON} ORDER BY @{ORDER_S} LIMIT @{TAKE})`,
    count: `/* pipeshub:conversation.count_sessions */ SELECT s.id FROM conversation.chat_session_members w JOIN conversation.chat_sessions s ON s.org_id = $1 AND s.id = w.session_id
       WHERE w.org_id = $1 AND w.user_id = @{USER}::text @{LEVEL} AND s.is_shared @{MARCH} AND @{COMMON}`,
  },
  project: {
    page: `(SELECT x.* FROM unnest(@{PROJECTS}::text[]) AS pr(pid), LATERAL (SELECT @{COLS} FROM conversation.chat_sessions s
       WHERE @{COMMON} AND s.project_id = pr.pid AND s.project_visibility = 'project' @{PARCH} ORDER BY @{ORDER_S} LIMIT @{TAKE}) x)`,
    count: `/* pipeshub:conversation.count_sessions */ SELECT s.id FROM unnest(@{PROJECTS}::text[]) AS pr(pid) JOIN conversation.chat_sessions s ON s.org_id = $1
       AND s.project_id = pr.pid AND s.project_visibility = 'project' @{PARCH} WHERE @{COMMON}`,
  },
};
const LIST = `/* pipeshub:conversation.list_sessions */ SELECT * FROM (SELECT DISTINCT ON (c.id) c.* FROM (@{BRANCHES}) c ORDER BY c.id) d
  ORDER BY @{ORDER} OFFSET @{OFF} LIMIT @{LIM}`;
const COUNT =
  '/* pipeshub:conversation.count_sessions */ SELECT count(*)::int AS n FROM (@{WAYS}) u';
/** The same count, stopped after `cap` sessions: a capped total never reads past it. */
const COUNT_CAPPED =
  '/* pipeshub:conversation.count_sessions */ SELECT count(*)::int AS n FROM (SELECT 1 FROM (@{WAYS}) w LIMIT @{CAP}) u';

/**
 * One index-ordered branch per way of seeing a session (own, member of, in a shared project), each stopping at
 * `skip + limit` rows, then one merge. Not one `OR` across the ways, which would scan the whole org.
 */
export function pageStatement(
  q: PlanQuery,
  withMembers: boolean,
): { text: string; values: unknown[] } | undefined {
  const p = new Params();
  const plan = planOf(q, p);
  if (!plan.owned && !plan.member && !plan.project) return undefined;
  const m = {
    COLS: withMembers ? MACROS.S : SESSION_COLS,
    COMMON: plan.common,
    USER: plan.user ?? '',
    OWNED: plan.ownedOnly,
    LEVEL: plan.member?.writeOnly ? "AND w.access_level = 'write'" : '',
    MARCH: plan.memberArch,
    PARCH: PROJECT_ARCH,
    TAKE: p.add(q.skip + q.limit),
    ORDER_S: orderBy(q.sort, 's.'),
    PROJECTS: plan.project ?? '',
  };
  const branches = [
    ...(plan.owned ? [fill(WAY.owned.page, m)] : []),
    ...(plan.member ? [fill(WAY.member.page, m)] : []),
    ...(plan.project ? [fill(WAY.project.page, m)] : []),
  ];
  const text = fill(LIST, {
    BRANCHES: branches.join(' UNION ALL '),
    ORDER: orderBy(q.sort, 'd.'),
    OFF: p.add(q.skip),
    LIM: p.add(q.limit),
  });
  return { text, values: p.values };
}

/** The exact number of sessions the query reaches, without the page: the same ways, deduplicated by `UNION`. */
export function countStatement(
  q: PlanQuery,
  cap?: number,
): {
  text: string;
  values: unknown[];
} {
  const p = new Params();
  const plan = planOf(q, p);
  const m = {
    COMMON: plan.common,
    USER: plan.user ?? '',
    OWNED: plan.ownedOnly,
    LEVEL: plan.member?.writeOnly ? "AND w.access_level = 'write'" : '',
    MARCH: plan.memberArch,
    PARCH: PROJECT_ARCH,
    PROJECTS: plan.project ?? '',
  };
  const ways = [
    ...(plan.owned ? [fill(WAY.owned.count, m)] : []),
    ...(plan.member ? [fill(WAY.member.count, m)] : []),
    ...(plan.project ? [fill(WAY.project.count, m)] : []),
  ];
  return {
    text: cap
      ? fill(COUNT_CAPPED, { WAYS: ways.join(' UNION '), CAP: p.add(cap) })
      : fill(COUNT, { WAYS: ways.join(' UNION ') }),
    values: p.values,
  };
}

async function citationDocs(
  k: PgKernelTx,
  ids: string[],
): Promise<Map<string, CitationDto | undefined>> {
  const out = new Map<string, CitationDto | undefined>();
  const want = oidsOf(ids);
  if (!want.length) return out;
  const { rows } = await k.query<CitationSqlRow>(
    SQL(`/* pipeshub:conversation.citations_for_messages */ SELECT @{C} FROM conversation.citations c
      WHERE c.org_id = $1 AND c.id = ANY($2::text[])`),
    [k.orgId, want],
  );
  for (const r of rows) out.set(r.id, citationDto(r, false));
  return out;
}

/** A record id as the document schema casts it to text (a number or a flag as its text); none when it cannot. */
const citationRecordIdOf = (v: unknown): string | undefined => {
  if (typeof v === 'string') return v === '' ? undefined : v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  return undefined;
};

/**
 * Citation rows, in one statement, in the org the unit runs as (the `orgId` inside their metadata is data from the answering
 * service and is kept as given). A citation without a record id, or with a named id that is not a valid id, is refused, as the
 * MongoDB schema refuses it: the answer that names the id could not find a row stored under another one.
 */
export async function insertCitations(
  k: PgKernelTx,
  raws: readonly NewCitation[],
): Promise<CitationDto[]> {
  if (!raws.length) return [];
  const cs = raws.map((raw) => {
    const c = stripNul(raw, 'conversation', 'citation');
    const metadata = storedCitationMetadata(c);
    const { content, dropped } = cleanCitation(c.content, c.metadata);
    logDroppedCitationFields(dropped, 'postgres');
    const named = c.id !== undefined ? oidOf(c.id) : undefined;
    if (c.id !== undefined && named === undefined) {
      throw new BadRequestError('Invalid citation id');
    }
    const recordId = citationRecordIdOf(metadata.recordId);
    if (recordId === undefined) {
      throw new BadRequestError('A citation needs a record id');
    }
    return { ...c, content, id: named ?? newObjectId(), recordId, metadata };
  });
  const { rows } = await k.query<CitationSqlRow>(
    SQL(`/* pipeshub:conversation.create_citations */ INSERT INTO conversation.citations AS c
      (org_id, id, content, chunk_index, citation_type, record_id, record_name, metadata, created_at, updated_at)
      SELECT $1::text, n.id, n.content, n.chunk_index, n.citation_type, n.record_id, n.record_name, n.metadata::jsonb, $9::timestamptz, $9::timestamptz
      FROM unnest($2::text[], $3::text[], $4::int[], $5::text[], $6::text[], $7::text[], $8::text[])
        AS n(id, content, chunk_index, citation_type, record_id, record_name, metadata)
      RETURNING @{C}`),
    [
      k.orgId,
      cs.map((c) => c.id),
      cs.map((c) => c.content),
      cs.map((c) => c.chunkIndex),
      cs.map((c) => c.citationType),
      cs.map((c) => c.recordId),
      cs.map(({ metadata: m }) =>
        typeof m.recordName === 'string' ? m.recordName : null,
      ),
      cs.map((c) => JSON.stringify(c.metadata)),
      new Date(),
    ],
  );
  const stored = new Map(rows.map((r) => [r.id, r]));
  return cs.map((c) => citationDto(stored.get(c.id) as CitationSqlRow, true));
}

/** One citation row, as {@link insertCitations} stores it. */
export async function insertCitation(
  k: PgKernelTx,
  raw: NewCitation,
): Promise<CitationDto> {
  return (await insertCitations(k, [raw]))[0] as CitationDto;
}

/** A ledger as stored: its three fields only. */
const plainLedger = (l: HarnessLedgerDto): HarnessLedgerDto => ({
  seq: l.seq,
  digest: l.digest,
  ...(l.diverged === true ? { diverged: true } : {}),
});

/** The sender, label and harness columns of a message row, in that order. */
/** `author_user_id`, `requested_by`, `in_reply_to` of a row, in that order. */
const authorshipParams = (
  m: NewMessage,
): [string | null, string | null, string | null] =>
  [m.authorUserId, m.requestedBy, m.inReplyTo].map((v) =>
    v != null ? (oidOf(String(v)) ?? null) : null,
  ) as [string | null, string | null, string | null];

/** Takes `n` change stamps from the session's `rev` under its row lock; the first of them. */
async function takeChangeRevs(
  k: PgKernelTx,
  sessionId: string,
  n: number,
): Promise<number> {
  const { rows } = await k.query<{ rev: number }>(
    '/* pipeshub:conversation.reserve_change_revs */ UPDATE conversation.chat_sessions SET rev = rev + $3 WHERE org_id = $1 AND id = $2::text RETURNING rev',
    [k.orgId, sessionId, n],
  );
  if (!rows[0]) throw new NotFoundError('Chat session not found');
  return rows[0].rev - n + 1;
}

/** An access policy's session conditions are document-store terms: this store refuses them rather than widen a read. */
function refuseEditionFilter(filter: EditionSessionFilter | undefined): void {
  if (filter && Object.keys(filter).length > 0) {
    throw new Error(
      'Access policy conditions on sessions are not supported on PostgreSQL',
    );
  }
}

/** A list part as this store plans it; an access policy's own conditions are refused. */
function planQueryOf(
  orgId: string,
  userId: string,
  part: ConversationListPart,
  page: { sort: Record<string, 1 | -1>; skip: number; limit: number } | null,
): PlanQuery {
  refuseEditionFilter(part.scope.editionFilter);
  refuseEditionFilter(part.editionState);
  refuseEditionFilter(part.editionClause);
  const a = part.scope.access as ListAccess;
  const chat = a.kind !== 'agent';
  return {
    orgId,
    userId,
    scope: chat ? { kind: 'chat' } : { kind: 'agent', agentKey: a.agentKey },
    anyKind: a.kind === 'any' && part.chatsOnly !== true,
    matchesNothing: a.kind === 'agent' && part.chatsOnly === true,
    owned: a.owned,
    ...(chat
      ? { shared: a.shareRows || a.projectIds.length > 0 }
      : a.shareRows
        ? { sharedAccess: 'read' as const }
        : {}),
    memberRows: a.shareRows,
    accessibleProjectIds: [...a.projectIds],
    ...(part.id !== undefined && { id: part.id }),
    ...(part.search && {
      search: part.search.escaped,
      contentMatchIds: [...part.search.contentMatchIds],
    }),
    ...(part.startDate && { startDate: part.startDate }),
    ...(part.endDate && { endDate: part.endDate }),
    ...(part.isSharedFilter !== undefined && {
      isSharedFilter: part.isSharedFilter,
    }),
    ...(part.section && { section: part.section }),
    ...(part.projectFilter && { projectFilter: part.projectFilter }),
    ...(a.excludedProjectIds && { excludedProjectIds: a.excludedProjectIds }),
    ...(part.status !== undefined && { status: part.status }),
    ...(part.agentKeysExcluded && {
      agentKeysExcluded: part.agentKeysExcluded,
    }),
    archived: part.archived,
    archivedAsGiven: true,
    sort: page?.sort ?? { lastActivityAt: -1 },
    skip: page?.skip ?? 0,
    limit: page?.limit ?? 0,
  };
}

/** Only the named fields of a row, when a list names them (an access policy's row fields). */
const pickFields = <T extends object>(
  row: T,
  fields: readonly string[] | undefined,
): T =>
  fields
    ? (Object.fromEntries(
        Object.entries(row).filter(
          ([key]) => key === '_id' || fields.includes(key),
        ),
      ) as T)
    : row;

/** What a conversation's detail reads of its session besides `rev` and the failure fields. */
const DETAIL_FIELDS = [
  '_id',
  'orgId',
  'title',
  'initiator',
  'createdAt',
  'isShared',
  'sharedWith',
  'status',
  'failReason',
  'modelInfo',
  'projectId',
  'projectVisibility',
  'metadata',
  'agentKey',
  'isTemporary',
] as const;

/** An edition's row conditions are document-store terms: this store refuses them rather than show rows they would hide. */
function refuseRowFilter(rowFilter: EditionRowFilter | undefined): void {
  if (rowFilter && Object.keys(rowFilter).length > 0) {
    throw new Error(
      'Edition row conditions on chat messages are not supported on PostgreSQL',
    );
  }
}

const harnessParams = (
  s: StoredMessage,
): [string | null, string | null, string | null] => [
  s.senderId !== null ? (oidOf(s.senderId) ?? s.senderId) : null,
  s.label !== null ? JSON.stringify(s.label) : null,
  s.harness !== null ? JSON.stringify(s.harness) : null,
];

/**
 * Deployment-wide sweeps (erasure requests, the backfill's scan of every org) as the jobs role, whose row policy admits
 * every org; every statement names `org_id` where it means one org. Only for reads that must see every organisation:
 * a read for one organisation opens that organisation's unit.
 */
function jobsReadAcrossOrgs<T>(
  reason: string,
  fn: (k: PgKernelTx) => Promise<T>,
  write = false,
): Promise<T> {
  const run = (): Promise<T> => withJobsUow({ write }, fn);
  return orgContextStorage.getStore() ? run() : system(reason, run);
}

interface HarnessSqlRow extends SessionRow {
  harness_version: HarnessVersionDto | null;
  harness_ledger: HarnessLedgerDto | null;
  erasure_requested_at: string | null;
  memory_on: boolean | null;
}

interface DeletionSqlRow {
  org_id: string;
  id: string;
  is_deleted: boolean;
  deleted_by: string | null;
  erasure_requested_at: string | null;
  updated_at: Date;
  messages: number;
  citations: number;
}

/** A session's deletion fields with its message and citation-link counts; `@{WHERE}` and `@{TAIL}` complete it. */
const DELETION_STATES = `/* pipeshub:conversation.deletion_states */ SELECT s.org_id, s.id, s.is_deleted, s.deleted_by, s.erasure_requested_at, s.updated_at,
    COALESCE(c.messages, 0)::int AS messages, COALESCE(c.citations, 0)::int AS citations
  FROM conversation.chat_sessions s
  LEFT JOIN LATERAL (SELECT count(*) AS messages, COALESCE(sum(jsonb_array_length(m.citations)), 0) AS citations
    FROM conversation.chat_messages m WHERE m.org_id = s.org_id AND m.session_id = s.id) c ON true
  WHERE @{WHERE} ORDER BY s.id @{TAIL}`;

const deletionDto = (r: DeletionSqlRow): SessionDeletionDto => ({
  orgId: r.org_id,
  sessionId: r.id,
  isDeleted: r.is_deleted,
  ...(r.deleted_by !== null ? { deletedBy: r.deleted_by } : {}),
  ...(r.erasure_requested_at !== null
    ? { erasureRequestedAt: Number(r.erasure_requested_at) }
    : {}),
  updatedAt: r.updated_at,
  messages: r.messages,
  citations: r.citations,
});

const citationIdsOf = (
  rows: Array<Pick<MessageSqlRow, 'citations'>>,
): string[] =>
  rows.flatMap((r) =>
    r.citations.map((c) =>
      typeof c.citationId === 'string' ? c.citationId : '',
    ),
  );

/** Which of `ids` a message of the unit's org names, the messages of `exceptSession` aside (`chat_messages_citation_refs`). */
async function namedCitations(
  k: PgKernelTx,
  ids: string[],
  exceptSession?: string,
): Promise<string[]> {
  const want = oidsOf([...new Set(ids)]);
  if (!want.length) return [];
  const { rows } = await k.query<{ id: string }>(
    `/* pipeshub:conversation.citations_in_use */ SELECT x.id FROM unnest($2::text[]) AS x(id)
      WHERE EXISTS (SELECT 1 FROM conversation.chat_messages m
                     WHERE m.org_id = $1 AND m.citations <> '[]'::jsonb
                       AND m.citations @> jsonb_build_array(jsonb_build_object('citationId', x.id))
                       AND ($3::text IS NULL OR m.session_id <> $3::text))`,
    [
      k.orgId,
      want,
      exceptSession ? (oidOf(exceptSession) ?? exceptSession) : null,
    ],
  );
  return rows.map((r) => r.id);
}

/**
 * A live agent chat in a project, for the start-up move-out. The partial index `chat_sessions_agent_in_project` holds
 * exactly these, by id, so a page reads only them (none, once every agent chat is out of its project).
 */
const AGENT_IN_PROJECT_SQL = {
  AGENT_IN_PROJECT: `s.session_type = 'agent' AND s.project_id IS NOT NULL AND NOT s.is_deleted`,
  COLUMNS:
    's.org_id, s.id, s.user_id, s.agent_key, s.project_id, s.project_visibility',
};
interface AgentInProjectRow {
  org_id: string;
  id: string;
  user_id: string;
  agent_key: string | null;
  project_id: string;
  project_visibility: 'private' | 'project' | null;
}

/** The rows as the move-out reads them, with whether anyone is named on each (its share rows). */
async function agentsInProjectOf(
  k: PgKernelTx,
  rows: readonly AgentInProjectRow[],
): Promise<AgentSessionInProject[]> {
  const idsByOrg = new Map<string, string[]>();
  for (const r of rows)
    idsByOrg.set(r.org_id, [...(idsByOrg.get(r.org_id) ?? []), r.id]);
  // Share rows are read through SHARED_WITH, which names the org as $1 and reads where this build keeps them.
  const named = new Set<string>();
  for (const [orgId, ids] of idsByOrg) {
    const shared = await k.query<{
      id: string;
      shared_with: unknown[] | null;
    }>(
      SQL(
        `/* pipeshub:conversation.agent_sessions_in_projects_shared */ SELECT s.id, @{SHARED}
          FROM conversation.chat_sessions s WHERE s.org_id = $1 AND s.id = ANY($2::text[])`,
        { SHARED: SHARED_WITH },
      ),
      [orgId, ids],
    );
    for (const r of shared.rows)
      if ((r.shared_with?.length ?? 0) > 0) named.add(r.id);
  }
  return rows.map((r) => ({
    orgId: r.org_id,
    id: r.id,
    userId: r.user_id,
    ...(r.agent_key !== null ? { agentKey: r.agent_key } : {}),
    projectId: r.project_id,
    ...(r.project_visibility !== null
      ? { projectVisibility: r.project_visibility }
      : {}),
    hasMembers: named.has(r.id),
  }));
}

/** Why `rowsNamingRecords` opens its unit (`orgOrJobsUnit`): it runs inside a record delete, for the org or a job. */
const ROWS_NAMING_REASON = 'run history redaction';

/** ``list`` in pages of `REDACT_PAGE`, for the `ANY($2)` reads a redaction runs. */
const redactPages = <T>(list: readonly T[]): T[][] => {
  const out: T[][] = [];
  for (let i = 0; i < list.length; i += REDACT_PAGE)
    out.push(list.slice(i, i + REDACT_PAGE));
  return out;
};
/** A conversation's state columns, as the two batched reads select them. */
interface ConversationStateRow {
  is_deleted: boolean;
  is_temporary: boolean;
  memory_on: boolean | null;
  user_id: string;
  agent_key: string | null;
  project_id: string | null;
  project_visibility: string | null;
  share_users: string[];
  is_shared: boolean;
  is_archived: boolean;
  session_type: string | null;
  share_teams: string[];
}

const conversationStateOf = (
  r: ConversationStateRow,
): ConversationStateDto => ({
  live: !r.is_deleted,
  temporary: r.is_temporary,
  memoryOn: r.memory_on !== false,
  ownerId: r.user_id,
  agentKey: r.agent_key,
  projectId: r.project_id,
  audience: audienceOf({
    isShared: r.is_shared,
    isArchived: r.is_archived,
    agentChat: r.session_type === 'agent' || r.agent_key !== null,
    ownerId: r.user_id,
    shareUserIds: r.share_users,
    shareTeamIds: r.share_teams,
    projectId: r.project_id,
    projectVisibility: r.project_visibility,
  }),
});

export class PgConversationRepository
  implements ConversationRepository, Importable
{
  /** The migration copy (see ./pg-import). */
  importBatch(
    collection: string,
    docs: NeutralDoc[],
    tx: Tx,
  ): Promise<ImportStats> {
    return importConversationDocs(kernelTx(tx), collection, docs);
  }
  /** Only a freshly created row carries these (`sessionDto` with its internals). */
  internalSessionFields(): ReadonlySet<string> {
    return PG_INTERNAL_SESSION_FIELDS;
  }

  /** Appends the change rows of a write in its unit. */
  private async changed(
    k: PgKernelTx,
    changes: readonly ConversationChange[],
  ): Promise<void> {
    await appendPgChanges(k, changes);
  }

  private sessionsChanged(
    k: PgKernelTx,
    kind: ConversationChangeKind,
    ids: readonly string[],
  ): Promise<void> {
    return this.changed(k, sessionChanges(k.orgId, kind, ids));
  }

  isConnected(): boolean {
    try {
      pgRuntime();
      return true;
    } catch {
      return false;
    }
  }

  private async one(
    k: PgKernelTx,
    text: string,
    values: unknown[],
    shape: Parameters<typeof sessionDto>[2],
  ): Promise<ChatSessionDto | null> {
    const { rows } = await k.query<SessionRow>(text, values);
    return rows[0] ? sessionDto(rows[0], k.orgId, shape) : null;
  }

  async findById(id: string): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(undefined, { write: false }, (k) =>
      this.one(k, BY_ID, [k.orgId, oid], DOC_SHAPE),
    );
  }

  // ---- sessions: create and read
  async openSession(
    fields: NewSession,
    firstMessage: NewMessage,
    tx?: Tx,
  ): Promise<ChatSessionDto> {
    return inUnit(tx, { write: true }, async (k) => {
      const saved = await this.insertSession(k, fields);
      // The session was just given its activity: its first message leaves it as given.
      const written = await this.insertMessages(
        k,
        saved._id,
        [firstMessage],
        false,
        false,
      );
      await this.added(k, saved._id, written);
      return saved;
    });
  }

  createSession(fields: NewSession, tx?: Tx): Promise<ChatSessionDto> {
    return inUnit(tx, { write: true }, (k) => this.insertSession(k, fields));
  }

  /**
   * Whether the org's conversation `copyOf` has its memory switch off: what a copy of it takes, read and held (FOR SHARE)
   * in the unit that writes the copy, so a switch turned off meanwhile waits for it. A source that cannot be read (not
   * the org's, gone or deleted, a malformed id) refuses the copy.
   */
  private async copiesMemoryOff(
    k: PgKernelTx,
    copyOf: string,
  ): Promise<boolean> {
    const source = oidOf(copyOf);
    const { rows } = source
      ? await k.query<{ memory_on: boolean | null }>(
          `/* pipeshub:conversation.copy_source_memory */ SELECT s.memory_on FROM conversation.chat_sessions s
            WHERE s.org_id = $1 AND s.id = $2::text AND NOT s.is_deleted FOR SHARE`,
          [k.orgId, source],
        )
      : { rows: [] };
    if (!rows[0])
      throw new NotFoundError('The conversation to copy was not found');
    return rows[0].memory_on === false;
  }

  private async insertSession(
    k: PgKernelTx,
    fields: NewSession,
  ): Promise<ChatSessionDto> {
    assertOrg(k, fields.orgId);
    const id = fields.id ? oidOf(fields.id) : newObjectId();
    if (!id) throw new BadRequestError('Invalid conversation id');
    // The source first: a copy of a source that cannot be read is refused whatever the copy's own switch.
    const sourceOff =
      fields.copyOf !== undefined &&
      (await this.copiesMemoryOff(k, fields.copyOf));
    const off = fields.memoryOn === false || sourceOff;
    const now = new Date();
    const { rows } = await k.query<SessionRow>(
      SQL(`/* pipeshub:conversation.open_session */ INSERT INTO conversation.chat_sessions AS s
        (org_id, id, session_type, user_id, initiator, title, last_activity_at, status, model_info, agent_key, conversation_source,
         project_id, project_visibility, metadata, is_temporary, expires_at, created_at, updated_at, harness_version, harness_ledger, memory_on)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10, $11, $12, $13, $14::jsonb, $15, $16, $17, $17, $18, $19::jsonb, $20)
        ON CONFLICT (org_id, id) DO NOTHING
        RETURNING @{S}`),
      [
        k.orgId,
        id,
        fields.sessionType,
        fields.userId,
        fields.initiator,
        stripNul(fields.title ?? null, 'conversation', 'title'),
        new Date(fields.lastActivityAt),
        fields.status,
        JSON.stringify(storedModelInfo(fields.modelInfo)),
        fields.agentKey ?? null,
        fields.conversationSource ?? null,
        fields.projectId ?? null,
        fields.projectVisibility ?? null,
        fields.metadata ? JSON.stringify(fields.metadata) : null,
        fields.isTemporary === true,
        fields.expiresAt ?? null,
        now,
        fields.harnessVersion ?? null,
        fields.harnessLedger
          ? JSON.stringify(plainLedger(fields.harnessLedger))
          : null,
        // Stored only when off: NULL means on. A copy takes its source's switch (`copyOf`).
        off ? false : null,
      ],
    );
    // A caller's id some session already holds (a new id never collides): nothing is written, the caller is told.
    if (rows[0] === undefined) throw new SessionExistsError(id);
    return sessionDto(rows[0], k.orgId, {
      ...DOC_SHAPE,
      withInternals: true,
    });
  }

  private lookup(
    text: string,
    scope: SessionScope | undefined,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return Promise.resolve(null);
    const [kind, key] = scope ? scopeArgs(scope) : [null, null];
    return inUnit(tx, { write: false }, (k) => {
      assertOrg(k, actor.orgId);
      return this.one(
        k,
        text,
        [k.orgId, oid, kind, key, actor.userId],
        DOC_SHAPE,
      );
    });
  }

  findLive(
    scope: SessionScope,
    id: string,
    orgId: string,
    tx?: Tx,
    lookup: SessionLookup = {},
  ): Promise<ChatSessionDto | null> {
    refuseEditionFilter(lookup.editionFilter);
    return this.lookup(
      lookup.liveOnly ? FIND_LIVE_UNARCHIVED : FIND_LIVE,
      scope,
      id,
      { orgId, userId: '' },
      tx,
    );
  }

  async findDetail(
    scope: SessionScope,
    id: string,
    orgId: string,
    lookup: SessionLookup = {},
  ): Promise<SessionDetailDto | null> {
    refuseEditionFilter(lookup.editionFilter);
    const oid = oidOf(id);
    if (!oid) return null;
    const [kind, key] = scopeArgs(scope);
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<
        SessionRow & { failed_run_by: string | null; rev: number }
      >(
        SQL(`/* pipeshub:conversation.session_detail */ SELECT @{S}, s.failed_run_by, s.rev FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = $3 AND ($4::text IS NULL OR s.agent_key = $4)
            AND NOT s.is_deleted AND (NOT $5::boolean OR NOT s.is_archived)`),
        [k.orgId, oid, kind, key, lookup.liveOnly === true],
      );
      const row = rows[0];
      if (!row) return null;
      // Only the newest stored failure, whose run `failReason` is from: cut before the read leaves out another person's.
      const newest = {
        ...row,
        conversation_errors: row.conversation_errors.slice(-1),
      };
      const d = sessionDto(newest, k.orgId, LEAN_SHAPE);
      const out: Record<string, unknown> = { rev: row.rev };
      for (const f of DETAIL_FIELDS) {
        const v = (d as unknown as Record<string, unknown>)[f];
        if (v !== undefined) out[f] = v;
      }
      if (d.conversationErrors?.length)
        out.conversationErrors = d.conversationErrors;
      if (row.failed_run_by !== null) out.failedRunBy = row.failed_run_by;
      return keepEarlierOwners(d, out) as unknown as SessionDetailDto;
    });
  }

  async renameSession(
    scope: SessionScope,
    id: string,
    orgId: string,
    title: string,
    tx?: Tx,
    lookup: SessionLookup = {},
  ): Promise<ChatSessionDto | null> {
    refuseEditionFilter(lookup.editionFilter);
    const oid = oidOf(id);
    if (!oid) return null;
    const [kind, key] = scopeArgs(scope);
    return inUnit(tx, { write: true }, (k) => {
      assertOrg(k, orgId);
      return this.one(
        k,
        SQL(`/* pipeshub:conversation.rename_session */ UPDATE conversation.chat_sessions s SET title = $5, rev = s.rev + 1
          WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = $3 AND ($4::text IS NULL OR s.agent_key = $4)
            AND NOT s.is_deleted AND (NOT $6::boolean OR NOT s.is_archived) RETURNING @{S}`),
        [
          k.orgId,
          oid,
          kind,
          key,
          stripNul(title, 'conversation', 'title'),
          lookup.liveOnly === true,
        ],
        DOC_SHAPE,
      );
    });
  }

  async softDeleteGranted(
    id: string,
    orgId: string,
    by: string,
    opts: { bumpAcl?: boolean },
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    if (opts.bumpAcl) {
      throw new Error('Access versions are not kept on this document store');
    }
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const now = new Date();
      const updated = await this.one(
        k,
        SQL(`/* pipeshub:conversation.soft_delete_granted */ UPDATE conversation.chat_sessions s SET is_deleted = true, deleted_by = $3,
            last_activity_at = $4, updated_at = $4, deleted_at = $5
          WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = 'chat' AND NOT s.is_deleted RETURNING @{S}`),
        [k.orgId, oid, oidOf(by) ?? by, now, now.getTime()],
        DOC_SHAPE,
      );
      if (!updated) return null;
      await this.sessionsChanged(k, 'session.deleted', [oid]);
      const { rows } = await k.query<{
        citations: Array<{ citationId?: string }>;
      }>(
        `/* pipeshub:conversation.granted_deleted_citations */ SELECT m.citations FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text ORDER BY m.seq`,
        [k.orgId, oid],
      );
      const citationIds = rows
        .flatMap((r) => r.citations.map((c) => c.citationId))
        .filter((x): x is string => !!x);
      return { session: updated, citationIds };
    });
  }

  applyEditionUpdate(): Promise<ChatSessionDto | null> {
    return Promise.reject(
      new Error(
        'Access policy updates on sessions are not supported on PostgreSQL',
      ),
    );
  }

  findForTurn(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    return this.lookup(FIND_FOR_TURN, scope, id, actor, tx);
  }

  findAgentWithAccess(
    id: string,
    agentKey: string,
    actor: SessionActor,
    level: 'read' | 'write',
  ): Promise<ChatSessionDto | null> {
    return this.lookup(
      level === 'write' ? FIND_AGENT_WRITE : FIND_AGENT_READ,
      { kind: 'agent', agentKey },
      id,
      actor,
    );
  }

  findOwnedByInitiator(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
  ): Promise<ChatSessionDto | null> {
    return this.lookup(FIND_OWNED_BY_INITIATOR, scope, id, actor);
  }

  findOwned(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    return this.lookup(FIND_OWNED, scope, id, actor, tx);
  }

  async listForksOf(
    scope: SessionScope,
    sourceId: string,
    actor: SessionActor,
  ): Promise<ChatSessionDto[]> {
    const [kind, key] = scopeArgs(scope);
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, actor.orgId);
      const { rows } = await k.query<SessionRow>(
        SQL(
          `/* pipeshub:conversation.list_forks_of */ SELECT @{S} FROM conversation.chat_sessions s
           WHERE s.org_id = $1 AND s.session_type = $2 AND ($3::text IS NULL OR s.agent_key = $3)
             AND s.user_id = $4::text AND NOT s.is_deleted AND NOT s.is_archived
             AND s.metadata->>'forkedFromConversationId' = $5
           ORDER BY s.created_at, s.id LIMIT 50`,
        ),
        [k.orgId, kind, key, actor.userId, sourceId],
      );
      return rows.map((r) => sessionDto(r, k.orgId, LEAN_SHAPE));
    });
  }

  findForShare(
    id: string,
    actor: SessionActor,
    scope: SessionScope = { kind: 'chat' },
  ): Promise<ChatSessionDto | null> {
    return this.lookup(FIND_FOR_SHARE, scope, id, actor);
  }

  findForUnshare(
    id: string,
    actor: SessionActor,
    scope: SessionScope = { kind: 'chat' },
  ): Promise<ChatSessionDto | null> {
    return this.lookup(FIND_FOR_UNSHARE, scope, id, actor);
  }

  async findGranted(
    scope: SessionScope,
    id: string,
    orgId: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const actor = { orgId, userId: '' };
    const oid = oidOf(id);
    if (!tx || !oid) return this.lookup(FIND_GRANTED, scope, id, actor);
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // Lock, then read in a new statement: a read that waited on the lock would see the member rows as they were before.
      await k.query(LOCK_SESSION, [k.orgId, oid]);
      return this.lookup(FIND_GRANTED, scope, id, actor, tx);
    });
  }

  findDeletable(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    return this.lookup(FIND_DELETABLE, { kind: 'chat' }, id, actor, tx);
  }

  findArchivable(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    return this.lookup(
      scope.kind === 'chat' ? FIND_DELETABLE : FIND_OWNED,
      scope,
      id,
      actor,
      tx,
    );
  }

  findForFeedback(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    return this.lookup(
      scope.kind === 'chat' ? FIND_FOR_FEEDBACK_CHAT : FIND_OWNED,
      scope,
      id,
      actor,
      tx,
    );
  }

  async findVisibleSummary(
    q: SessionListQuery,
  ): Promise<SessionSummary | null> {
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      const p = new Params();
      const plan = planOf(q, p);
      if (plan.access === 'FALSE') return null;
      const { rows } = await k.query<SessionRow>(
        SQL(
          '/* pipeshub:conversation.visible_summary */ SELECT @{S} FROM conversation.chat_sessions s WHERE @{COMMON} AND @{ACCESS} LIMIT 1',
          { COMMON: plan.common, ACCESS: plan.access },
        ),
        p.values,
      );
      if (!rows[0]) return null;
      const d = sessionDto(rows[0], k.orgId, LEAN_SHAPE) as unknown as Record<
        string,
        unknown
      >;
      const out: Record<string, unknown> = {};
      for (const f of [
        '_id',
        'orgId',
        'title',
        'initiator',
        'createdAt',
        'isShared',
        'sharedWith',
        'status',
        'failReason',
        'modelInfo',
        'projectId',
        'projectVisibility',
        'metadata',
        'agentKey',
      ])
        if (d[f] !== undefined) out[f] = d[f];
      return out as unknown as SessionSummary;
    });
  }

  async listSessions(q: SessionListQuery): Promise<SessionPage> {
    const page = pageStatement(q, !q.omitSharedWith);
    if (!page) return { rows: [], total: 0 };
    const count = countStatement(q);
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      const [rows, total] = await Promise.all([
        k.query<SessionRow>(page.text, page.values),
        k.query<{ n: number }>(count.text, count.values),
      ]);
      return {
        rows: rows.rows.map((r) =>
          sessionDto(r, k.orgId, {
            ...LEAN_SHAPE,
            omitSharedWith: q.omitSharedWith,
          }),
        ),
        total: total.rows[0]?.n ?? 0,
      };
    });
  }

  async listAgentSharedWithMe(q: {
    orgId: string;
    userId: string;
    agentKey: string;
    status?: string;
    sort: Record<string, 1 | -1>;
    skip: number;
    limit: number;
  }): Promise<ChatSessionDto[]> {
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      const { rows } = await k.query<SessionRow>(
        SQL(
          `/* pipeshub:conversation.agent_shared_with_me */ SELECT @{SC} FROM conversation.chat_sessions s
            WHERE s.org_id = $1 AND s.session_type = 'agent' AND s.agent_key = $3 AND NOT s.is_deleted AND s.is_shared AND NOT s.is_archived AND NOT s.is_temporary
              AND ($4::text IS NULL OR s.status = $4)
              AND EXISTS (SELECT 1 FROM conversation.chat_session_members w WHERE w.org_id = $1 AND w.session_id = s.id AND w.user_id = $2::text)
            ORDER BY @{ORDER} OFFSET $5 LIMIT $6`,
          { ORDER: orderBy(q.sort, 's.') },
        ),
        [k.orgId, q.userId, q.agentKey, q.status ?? null, q.skip, q.limit],
      );
      return rows.map((r) =>
        sessionDto(r, k.orgId, { ...LEAN_SHAPE, omitSharedWith: true }),
      );
    });
  }

  async searchArchived(q: {
    orgId: string;
    userId: string;
    escapedSearch: string;
    contentMatchIds: string[];
    deletedAgentKeys: string[] | null;
    skip: number;
    limit: number;
  }): Promise<ArchivedSearchResult> {
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      const m = {
        BASE: `s.org_id = $1 AND NOT s.is_deleted AND s.is_archived AND NOT s.is_temporary AND (s.archived_by IS NOT NULL OR 'archived_by' = ANY(s.nulls))
          AND (${titleLikeSql('s.', '$3')} OR s.id = ANY($4::text[]))`,
        CHATS: `(s.session_type = 'chat' AND (s.user_id = $2::text OR (s.is_shared AND EXISTS (SELECT 1 FROM conversation.chat_session_members w
          WHERE w.org_id = $1 AND w.session_id = s.id AND w.user_id = $2::text))))`,
        AGENTS: `(s.session_type = 'agent' AND s.user_id = $2::text AND ($5::text[] IS NULL OR NOT COALESCE(s.agent_key = ANY($5::text[]), false)))`,
      };
      const args = [
        k.orgId,
        q.userId,
        likeOf(q.escapedSearch),
        oidsOf(q.contentMatchIds),
        q.deletedAgentKeys,
      ];
      const [rows, chats, agents] = await Promise.all([
        k.query<SessionRow>(
          SQL(
            `/* pipeshub:conversation.search_archived */ SELECT @{S} FROM conversation.chat_sessions s WHERE @{BASE} AND (@{CHATS} OR @{AGENTS})
              ORDER BY s.last_activity_at DESC NULLS LAST, s.id DESC OFFSET $6 LIMIT $7`,
            m,
          ),
          [...args, q.skip, q.limit],
        ),
        k.query<{ n: number }>(
          SQL(
            '/* pipeshub:conversation.search_archived_chats */ SELECT count(*)::int AS n FROM conversation.chat_sessions s WHERE @{BASE} AND @{CHATS}',
            m,
          ),
          args.slice(0, 4),
        ),
        k.query<{ n: number }>(
          SQL(
            '/* pipeshub:conversation.search_archived_agents */ SELECT count(*)::int AS n FROM conversation.chat_sessions s WHERE @{BASE} AND @{AGENTS}',
            m,
          ),
          args,
        ),
      ]);
      return {
        rows: rows.rows.map((r) => ({
          ...sessionDto(r, k.orgId, LEAN_SHAPE),
          source:
            r.session_type === 'agent'
              ? ('agent' as const)
              : ('assistant' as const),
        })),
        assistantCount: chats.rows[0]?.n ?? 0,
        agentCount: agents.rows[0]?.n ?? 0,
      };
    });
  }

  async listConversations(
    q: ConversationListQuery,
  ): Promise<{ rows: ChatSessionDto[]; total: number }> {
    return this.listPartRows(q, LEAN_SHAPE);
  }

  private async listPartRows(
    q: ConversationListQuery,
    shape: Parameters<typeof sessionDto>[2],
  ): Promise<{ rows: ChatSessionDto[]; total: number }> {
    if (q.ownPinIds?.length) {
      throw new Error('Pins of shared chats are not supported on PostgreSQL');
    }
    const plan = planQueryOf(q.orgId, q.userId, q, q);
    const page = pageStatement(plan, true);
    if (!page) return { rows: [], total: 0 };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      // A positive cap stops the count there instead of counting every match; 0 counts them all.
      const count =
        q.countCap === undefined
          ? undefined
          : countStatement(plan, q.countCap > 0 ? q.countCap : undefined);
      const [rows, total] = await Promise.all([
        k.query<SessionRow>(page.text, page.values),
        count ? k.query<{ n: number }>(count.text, count.values) : undefined,
      ]);
      const n = total?.rows[0]?.n ?? 0;
      return {
        rows: rows.rows.map((r) => sessionDto(r, k.orgId, shape)),
        total: q.countCap ? Math.min(n, q.countCap) : n,
      };
    });
  }

  async listConversationUnion(
    q: Parameters<ConversationRepository['listConversationUnion']>[0],
  ): ReturnType<ConversationRepository['listConversationUnion']> {
    // Each part's first `skip + limit` rows, merged newest first: the page of the union lies within them.
    const pages = await Promise.all(
      q.parts.map((part) =>
        this.listPartRows(
          {
            ...part,
            orgId: q.orgId,
            userId: q.userId,
            sort: { lastActivityAt: -1, _id: -1 },
            skip: 0,
            limit: q.skip + q.limit,
            countCap: 0,
          },
          { ...LEAN_SHAPE, withInternals: true },
        ),
      ),
    );
    // A chat two parts reach is one row; the merge orders full rows, and only the page is cut to the row fields.
    const merged = new Map<string, ChatSessionDto>();
    for (const row of pages.flatMap((page) => page.rows))
      if (!merged.has(row._id)) merged.set(row._id, row);
    const ordered = [...merged.values()].sort(
      (a, b) =>
        (b.lastActivityAt ?? 0) - (a.lastActivityAt ?? 0) ||
        (a._id < b._id ? 1 : -1),
    );
    return {
      rows: ordered.slice(q.skip, q.skip + q.limit).map((row) => {
        const { sessionType, nextSeq: _nextSeq, ...shown } = row;
        return {
          ...pickFields(shown as ChatSessionDto, q.rowFields),
          // the stored kind: a part reaching both kinds still tags each row by its own
          source:
            sessionType === 'agent'
              ? ('agent' as const)
              : ('assistant' as const),
        };
      }),
      counts: pages.map((page) => page.total),
    };
  }

  async findContentCandidates(
    q: Parameters<ConversationRepository['findContentCandidates']>[0],
    escapedSearch: string,
    limits: ContentSearchLimits,
  ): Promise<ContentCandidates> {
    const none: ContentCandidates = {
      sessionIds: [],
      truncated: false,
      answers: [],
    };
    const term = unescapeRegex(escapedSearch);
    const owner = oidOf(q.userId);
    if (term === '' || owner === undefined || q.parts.length === 0) return none;
    const like = `%${likeEscape(stripNul(term, 'conversation', 'search'))}%`;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      // The caller's own sessions within each part, newest first.
      const own = new Map<string, number>();
      for (const part of q.parts) {
        const p = new Params();
        // The part's own search is left out: a chat whose title does not match can still hold the words.
        const plan = planOf(
          planQueryOf(q.orgId, q.userId, { ...part, search: undefined }, null),
          p,
        );
        if (plan.access === 'FALSE') continue;
        const { rows } = await k.query<{ id: string; at: Date | null }>(
          fill(
            `/* pipeshub:conversation.content_candidate_sessions */ SELECT s.id, s.last_activity_at AS at FROM conversation.chat_sessions s
              WHERE @{COMMON} AND @{ACCESS} AND s.user_id = @{USER}::text ORDER BY s.last_activity_at DESC NULLS LAST, s.id DESC LIMIT @{N}`,
            {
              COMMON: plan.common,
              ACCESS: plan.access,
              USER: plan.user ?? p.add(q.userId),
              // one more than the cap, to tell whether the scan was cut short
              N: p.add(limits.sessions + 1),
            },
          ),
          p.values,
        );
        for (const r of rows) own.set(r.id, r.at?.getTime() ?? 0);
      }
      if (own.size === 0) return none;
      const scanCut = own.size > limits.sessions;
      const ids = [...own.entries()]
        .sort((a, b) => b[1] - a[1] || (a[0] < b[0] ? 1 : -1))
        .slice(0, limits.sessions)
        .map(([id]) => id);
      // A row with no author is the owner's of its time (`NAMED_OR_OWNERS`). A participant's
      // harness turn names them by `sender_id` alone: theirs, never the owner's words (NB-16).
      const words = await k.query<{ session_id: string }>(
        SQL(`/* pipeshub:conversation.content_candidate_words */ SELECT DISTINCT m.session_id FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = ANY($2::text[]) AND m.removed_at IS NULL
            AND (m.author_user_id IS NULL OR m.author_user_id = $3::text) AND (m.requested_by IS NULL OR m.requested_by = $3::text)
            AND (m.sender_id IS NULL OR m.sender_id = $3::text)
            AND m.message_type NOT IN ('tool_call', 'bot_response', 'error') AND m.content ILIKE $4 AND @{TYPED} ILIKE $4
            AND @{NAMED}
          LIMIT $5`),
        [k.orgId, ids, owner, like, limits.sessions + 1],
      );
      const sessionIds = words.rows
        .slice(0, limits.sessions)
        .map((r) => r.session_id);
      // A chat its question already matched needs no answer: the answer cap is spent on the other chats only.
      const matched = new Set(sessionIds);
      const answers = await k.query<{
        id: string;
        session_id: string;
        seq: number;
      }>(
        SQL(`/* pipeshub:conversation.content_candidate_answers */ SELECT a.id, a.session_id, a.seq FROM (
            SELECT m.id, m.session_id, m.seq, row_number() OVER (PARTITION BY m.session_id ORDER BY m.id DESC) AS nth
            FROM conversation.chat_messages m
            WHERE m.org_id = $1 AND m.session_id = ANY($2::text[]) AND m.removed_at IS NULL
              AND (m.author_user_id IS NULL OR m.author_user_id = $3::text) AND (m.requested_by IS NULL OR m.requested_by = $3::text)
              AND (m.sender_id IS NULL OR m.sender_id = $3::text)
              AND m.message_type IN ('bot_response', 'error') AND m.content ILIKE $4 AND @{TYPED} ILIKE $4
              AND @{NAMED} AND @{NOT_OTHERS_TURN}
          ) a WHERE a.nth <= $6 ORDER BY a.id DESC LIMIT $5`),
        [
          k.orgId,
          ids.filter((id) => !matched.has(id)),
          owner,
          like,
          limits.answers,
          limits.answersPerSession,
        ],
      );
      return {
        sessionIds,
        truncated: scanCut || words.rows.length > limits.sessions,
        answers: answers.rows.map((r) => ({
          _id: r.id,
          sessionId: r.session_id,
          seq: r.seq,
        })),
      };
    });
  }

  async listArchivedAgentGroups(
    q: Parameters<ConversationRepository['listArchivedAgentGroups']>[0],
  ): Promise<{ groups: AgentArchiveGroup[]; totalAgents: number }> {
    refuseEditionFilter(q.editionState);
    refuseEditionFilter(q.editionClause);
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      const m = {
        WHERE: `s.org_id = $1 AND s.user_id = $2::text AND s.is_archived AND (s.archived_by IS NOT NULL OR 'archived_by' = ANY(s.nulls))
          AND NOT s.is_deleted AND NOT s.is_temporary AND s.session_type = 'agent' AND ($3::text[] IS NULL OR NOT COALESCE(s.agent_key = ANY($3::text[]), false))`,
      };
      const [total, groups] = await Promise.all([
        k.query<{ n: number }>(
          SQL(
            '/* pipeshub:conversation.archived_agent_count */ SELECT count(*)::int AS n FROM (SELECT 1 FROM conversation.chat_sessions s WHERE @{WHERE} GROUP BY s.agent_key) g',
            m,
          ),
          [k.orgId, q.userId, q.deletedAgentKeys],
        ),
        k.query<{ agent_key: string | null; total: number }>(
          SQL(
            `/* pipeshub:conversation.archived_agent_groups */ SELECT s.agent_key, count(*)::int AS total
               FROM conversation.chat_sessions s WHERE @{WHERE} GROUP BY s.agent_key
               ORDER BY max(s.last_activity_at) DESC NULLS LAST, s.agent_key OFFSET $4 LIMIT $5`,
            m,
          ),
          [k.orgId, q.userId, q.deletedAgentKeys, q.agentSkip, q.agentLimit],
        ),
      ]);
      const totalAgents = total.rows[0]?.n ?? 0;
      if (!groups.rows.length) return { groups: [], totalAgents };
      const keys = groups.rows.map((g) => g.agent_key);
      const { rows } = await k.query<SessionRow>(
        SQL(
          `/* pipeshub:conversation.archived_agent_chats */ SELECT * FROM (
              SELECT @{SC}, row_number() OVER (PARTITION BY s.agent_key ORDER BY s.last_activity_at DESC NULLS LAST, s.id DESC) AS rn,
                     COALESCE((SELECT jsonb_agg(jsonb_build_object('userId', mm.user_id, 'accessLevel', mm.access_level, '_id', mm.entry_id) ORDER BY mm.pos)
                       FROM conversation.chat_session_members mm WHERE mm.org_id = $1 AND mm.session_id = s.id), '[]'::jsonb) AS shared_with
                FROM conversation.chat_sessions s WHERE @{WHERE} AND (s.agent_key = ANY($4::text[]) OR ($5::boolean AND s.agent_key IS NULL))) t
            WHERE t.rn <= $6 ORDER BY t.last_activity_at DESC NULLS LAST, t.id DESC`,
          m,
        ),
        [
          k.orgId,
          q.userId,
          q.deletedAgentKeys,
          keys.filter((x) => x !== null),
          keys.includes(null),
          q.chatsPerAgent,
        ],
      );
      const byKey = new Map<string | null, ChatSessionDto[]>();
      for (const r of rows) {
        const list = byKey.get(r.agent_key) ?? [];
        list.push(pickFields(sessionDto(r, k.orgId, LEAN_SHAPE), q.rowFields));
        byKey.set(r.agent_key, list);
      }
      return {
        groups: groups.rows.map((g) => ({
          _id: g.agent_key,
          agentKey: g.agent_key,
          conversations: byKey.get(g.agent_key) ?? [],
          totalCount: g.total,
        })) as unknown as AgentArchiveGroup[],
        totalAgents,
      };
    });
  }

  async findIdsByContent(
    orgId: string,
    userId: string,
    escapedSearch: string,
    limit = 10000,
  ): Promise<ContentMatches> {
    const term = unescapeRegex(escapedSearch);
    const owner = oidOf(userId);
    if (term === '' || owner === undefined)
      return { ids: [], truncated: false };
    const text = stripNul(term, 'conversation', 'search');
    const cap = Math.min(Math.max(limit, 1), 10000);
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      // The owner's own rows alone: a row names whoever else wrote it, or is its owner's of that time (`NAMED_OR_OWNERS`).
      const { rows } = await k.query<{ session_id: string }>(
        SQL(`/* pipeshub:conversation.search_content */ SELECT m.session_id FROM conversation.chat_messages m
          JOIN conversation.chat_sessions s ON s.org_id = m.org_id AND s.id = m.session_id
          WHERE m.org_id = $1 AND s.user_id = $2::text AND m.message_type <> 'tool_call' AND m.content ILIKE $3 AND @{TYPED} ILIKE $3
            AND (m.author_user_id IS NULL OR m.author_user_id = $2::text) AND (m.requested_by IS NULL OR m.requested_by = $2::text)
            AND (m.sender_id IS NULL OR m.sender_id = $2::text) AND m.removed_at IS NULL
            AND @{NAMED} AND @{NOT_OTHERS_TURN}
          GROUP BY m.session_id ORDER BY max(m.created_at) DESC, m.session_id DESC LIMIT $4`),
        [k.orgId, owner, `%${likeEscape(text)}%`, cap + 1],
      );
      return {
        ids: rows.slice(0, cap).map((r) => r.session_id),
        truncated: rows.length > cap,
      };
    });
  }

  async listArtifactMarkerContents(
    sessionId: string,
    orgId: string,
    lastSeq: number,
    rowFilter?: EditionRowFilter,
  ): Promise<string[]> {
    refuseRowFilter(rowFilter);
    const sid = oidOf(sessionId);
    if (!sid) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ content: string }>(
        SQL(`/* pipeshub:conversation.artifact_marker_contents */ SELECT m.content FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.seq <= $3 AND m.removed_at IS NULL
            AND strpos(m.content, '::artifact[') > 0
            AND CASE WHEN @{WRITER} IS NULL THEN @{OWNERS_TIME} ELSE @{WRITER} =
              (SELECT s.user_id FROM conversation.chat_sessions s WHERE s.org_id = m.org_id AND s.id = m.session_id) END
          ORDER BY m.seq`),
        [k.orgId, sid, lastSeq],
      );
      return rows.map((r) => r.content);
    });
  }

  async listVisibleSummaries(
    orgId: string,
    userId: string,
    ids: string[],
    accessibleProjectIds: string[],
    scope?: ListScope,
  ): Promise<VisibleSummaryRow[]> {
    refuseEditionFilter(scope?.editionFilter);
    // The list's rule, as the list planner applies it; without one, the default: own chats, chats shared with the
    // user, and those shared to the projects they can view.
    const access = scope?.access ?? {
      kind: 'any' as const,
      owned: true,
      shareRows: true,
      projectIds: accessibleProjectIds,
    };
    const want = oidsOf(ids);
    if (!want.length) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        id: string;
        title: string | null;
        session_type: 'chat' | 'agent';
        agent_key: string | null;
        project_id: string | null;
        is_archived: boolean;
      }>(
        `/* pipeshub:conversation.visible_summaries */ SELECT s.id, s.title, s.session_type, s.agent_key, s.project_id, s.is_archived FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.id = ANY($2::text[]) AND NOT s.is_deleted AND NOT s.is_temporary
            AND ($7::text IS NULL OR s.session_type = $7) AND ($8::text IS NULL OR s.agent_key = $8)
            AND (($5::boolean AND s.user_id = $3::text)
              OR ($6::boolean AND s.is_shared
                  AND EXISTS (SELECT 1 FROM conversation.chat_session_members w WHERE w.org_id = $1 AND w.session_id = s.id AND w.user_id = $3::text))
              OR (s.project_id = ANY($4::text[]) AND s.project_visibility = 'project'))
            -- An archived chat is listed only where the archive can open it: for its owner, and for the people an assistant
            -- chat is shared with, however the list reached it.
            AND (NOT s.is_archived OR s.user_id = $3::text
              OR (s.session_type <> 'agent' AND s.is_shared
                  AND EXISTS (SELECT 1 FROM conversation.chat_session_members w WHERE w.org_id = $1 AND w.session_id = s.id AND w.user_id = $3::text)))
          ORDER BY s.id`,
        [
          k.orgId,
          want,
          userId,
          oidsOf([...access.projectIds]),
          access.owned,
          access.shareRows,
          access.kind === 'any' ? null : access.kind,
          access.kind === 'agent' ? (access.agentKey ?? null) : null,
        ],
      );
      return rows.map((r) => ({
        _id: r.id,
        ...(r.title === null ? {} : { title: r.title }),
        sessionType: r.session_type,
        ...(r.agent_key === null ? {} : { agentKey: r.agent_key }),
        ...(r.project_id === null ? {} : { projectId: r.project_id }),
        isArchived: r.is_archived,
      }));
    });
  }

  async listByProject(q: {
    orgId: string;
    projectId: string;
    userId: string;
    skip: number;
    limit: number;
  }): Promise<SessionPage> {
    const project = oidOf(q.projectId);
    if (!project) return { rows: [], total: 0 };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      const m = {
        WHERE: `s.org_id = $1 AND s.project_id = $2::text AND NOT s.is_deleted AND NOT s.is_temporary AND (s.user_id = $3::text OR s.project_visibility = 'project')`,
      };
      const [rows, total] = await Promise.all([
        k.query<SessionRow>(
          SQL(
            `/* pipeshub:conversation.list_by_project */ SELECT @{S} FROM conversation.chat_sessions s WHERE @{WHERE}
              ORDER BY s.last_activity_at DESC NULLS LAST, s.id DESC OFFSET $4 LIMIT $5`,
            m,
          ),
          [k.orgId, project, q.userId, q.skip, q.limit],
        ),
        k.query<{ n: number }>(
          SQL(
            '/* pipeshub:conversation.count_by_project */ SELECT count(*)::int AS n FROM conversation.chat_sessions s WHERE @{WHERE}',
            m,
          ),
          [k.orgId, project, q.userId],
        ),
      ]);
      return {
        rows: rows.rows.map((r) => sessionDto(r, k.orgId, LEAN_SHAPE)),
        total: total.rows[0]?.n ?? 0,
      };
    });
  }

  async countByProject(
    orgId: string,
    userId: string,
    projectIds: string[],
    scope?: ListScope,
  ): Promise<Map<string, number>> {
    refuseEditionFilter(scope?.editionFilter);
    const want = oidsOf(projectIds);
    const viewer = oidOf(userId);
    if (!want.length || !viewer) return new Map();
    // Without a list's rule, the default one: their own chats, and the ones shared to these projects.
    const access = scope?.access ?? {
      kind: 'any' as const,
      owned: true,
      shareRows: false,
      projectIds: want,
    };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ project_id: string; n: number }>(
        `/* pipeshub:conversation.count_by_projects */ SELECT s.project_id, count(*)::int AS n FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.project_id = ANY($2::text[]) AND NOT s.is_deleted AND NOT s.is_temporary AND NOT s.is_archived
            AND ($6::text IS NULL OR s.session_type = $6) AND ($7::text IS NULL OR s.agent_key = $7)
            AND (($4::boolean AND s.user_id = $3)
              OR ($5::boolean AND s.is_shared AND NOT (s.is_archived AND s.session_type = 'agent') AND EXISTS (SELECT 1 FROM conversation.chat_session_members w
                WHERE w.org_id = $1 AND w.session_id = s.id AND w.user_id = $3::text))
              OR (s.project_visibility = 'project' AND s.project_id = ANY($8::text[]) AND NOT s.is_archived))
          GROUP BY s.project_id`,
        [
          k.orgId,
          want,
          viewer,
          access.owned,
          access.shareRows,
          access.kind === 'any' ? null : access.kind,
          access.agentKey ?? null,
          oidsOf([...access.projectIds]),
        ],
      );
      return new Map(rows.map((r) => [r.project_id, r.n]));
    });
  }

  // Compare models is off on this store (ChatCompareFeature), so no session ever has a branch.
  listBranches(): Promise<ChatSessionDto[]> {
    return Promise.resolve([]);
  }

  listStaleBranches(): Promise<ChatSessionDto[]> {
    return Promise.resolve([]);
  }

  discardBranches(): Promise<void> {
    return Promise.resolve();
  }

  async unlinkProject(projectId: string, tx?: Tx): Promise<string[]> {
    const project = oidOf(projectId);
    if (!project) return [];
    return inUnit(tx, { write: true }, async (k) => {
      const { rows } = await k.query<{ id: string }>(
        `/* pipeshub:conversation.unlink_project */ UPDATE conversation.chat_sessions SET project_id = NULL, project_visibility = NULL, updated_at = $3
          WHERE org_id = $1 AND project_id = $2::text RETURNING id`,
        [k.orgId, project, new Date()],
      );
      const ids = rows.map((r) => r.id);
      await this.sessionsChanged(k, 'session.project', ids);
      return ids;
    });
  }

  // This store keeps no access versions (only an extended access policy keeps them, and it runs on MongoDB). Refused,
  // so a cached decision is never left keyed on a version that did not move.
  bumpAclVersion(): Promise<void> {
    return Promise.reject(
      new Error('Access versions are not kept on this document store'),
    );
  }

  async unlinkFromProject(
    orgId: string,
    sessionId: string,
    projectId: string,
  ): Promise<void> {
    const session = oidOf(sessionId);
    const project = oidOf(projectId);
    if (!session || !project) return;
    await inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        `/* pipeshub:conversation.unlink_from_project */ UPDATE conversation.chat_sessions SET project_id = NULL, project_visibility = NULL, updated_at = $4
          WHERE org_id = $1 AND id = $2::text AND project_id = $3::text`,
        [k.orgId, session, project, new Date()],
      );
      if (rowCount === 1)
        await this.sessionsChanged(k, 'session.project', [session]);
    });
  }

  // ---- sessions: change
  async recordRunState(
    id: string,
    change: RunStateChange,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    return this.writeRunState(id, change, tx);
  }

  /**
   * `recordRunState`, and for a durable run its asker (`failedRunBy`, an error's `requestedBy`) and the error cap the
   * document store's `$slice` keeps (`keepErrors`); without them, as `recordRunState` always wrote.
   */
  private async writeRunState(
    id: string,
    change: RunStateChange & {
      failedRunBy?: string;
      appendError?: NewSessionError & { requestedBy?: string };
    },
    tx?: Tx,
    keepErrors?: number,
  ): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    const modelPatch: Record<string, unknown> = {};
    for (const field of MODEL_FIELDS) {
      const value: unknown = change.modelInfo?.[field];
      if (value !== undefined && value !== null) modelPatch[field] = value;
    }
    const err = change.appendError;
    return inUnit(tx, { write: true }, (k) => {
      const now = new Date();
      return this.one(
        k,
        SQL(`/* pipeshub:conversation.record_run_state */ UPDATE conversation.chat_sessions s SET
            status = CASE WHEN $3::boolean THEN $4 ELSE s.status END,
            fail_reason = CASE WHEN $5::boolean THEN $6 ELSE s.fail_reason END,
            last_activity_at = CASE WHEN $7::boolean THEN $8::timestamptz ELSE s.last_activity_at END,
            model_info = s.model_info || $9::jsonb,
            conversation_errors = CASE WHEN $10::jsonb IS NULL THEN s.conversation_errors
              WHEN $12::int IS NULL THEN s.conversation_errors || jsonb_build_array($10::jsonb)
              ELSE (SELECT COALESCE(jsonb_agg(e ORDER BY i), '[]'::jsonb) FROM jsonb_array_elements(s.conversation_errors || jsonb_build_array($10::jsonb))
                WITH ORDINALITY AS x(e, i) WHERE i > jsonb_array_length(s.conversation_errors) + 1 - $12) END,
            failed_run_by = COALESCE($13, s.failed_run_by),
            version = s.version + CASE WHEN $10::jsonb IS NULL THEN 0 ELSE 1 END,
            updated_at = $11
          WHERE s.org_id = $1 AND s.id = $2::text RETURNING @{S}`),
        [
          k.orgId,
          oid,
          change.status !== undefined,
          change.status ?? null,
          change.failReason !== undefined,
          change.failReason ?? null,
          change.lastActivityAt !== undefined,
          change.lastActivityAt !== undefined
            ? new Date(change.lastActivityAt)
            : null,
          JSON.stringify(modelPatch),
          err
            ? JSON.stringify(
                stripNul(
                  {
                    _id: newObjectId(),
                    message: err.message,
                    ...(err.errorType !== undefined
                      ? { errorType: err.errorType }
                      : {}),
                    timestamp: now.toISOString(),
                    ...(err.messageId !== undefined
                      ? { messageId: err.messageId }
                      : {}),
                    ...(err.stack !== undefined ? { stack: err.stack } : {}),
                    ...(err.metadata
                      ? { metadata: Object.fromEntries(err.metadata) }
                      : {}),
                    ...(err.requestedBy !== undefined
                      ? { requestedBy: err.requestedBy }
                      : {}),
                  },
                  'conversation',
                  'conversation_errors',
                ),
              )
            : null,
          now,
          keepErrors ?? null,
          change.failedRunBy !== undefined
            ? (oidOf(change.failedRunBy) ?? null)
            : null,
        ],
        DOC_SHAPE,
      );
    });
  }

  async patchTurnSession(
    id: string,
    orgId: string,
    patch: TurnSessionPatch,
    tx?: Tx,
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (!oid) return false;
    const modelPatch: Record<string, unknown> = {};
    for (const field of MODEL_FIELDS) {
      const value: unknown = patch.modelInfo?.[field];
      if (value !== undefined && value !== null) modelPatch[field] = value;
    }
    const err = patch.appendError;
    const now = new Date();
    const entry = err && {
      _id: newObjectId(),
      message: err.message,
      ...(err.errorType !== undefined && { errorType: err.errorType }),
      timestamp: now.toISOString(),
      ...(err.messageId !== undefined && { messageId: err.messageId }),
      ...(err.metadata && { metadata: Object.fromEntries(err.metadata) }),
      ...(err.requestedBy !== undefined && { requestedBy: err.requestedBy }),
    };
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // The newest MAX_CONVERSATION_ERRORS errors are kept, as the document store's `$slice` keeps them. A `leaseRunId`
      // matches the run the chat holds in `ext`, read through the row since not every database has that column; a chat
      // that holds no run matches nothing.
      const r = await k.query(
        `/* pipeshub:conversation.patch_turn_session */ UPDATE conversation.chat_sessions s SET
            last_activity_at = COALESCE($3::timestamptz, s.last_activity_at),
            title = COALESCE($4, s.title),
            status = COALESCE($5, s.status),
            fail_reason = CASE WHEN $6::boolean THEN NULL ELSE COALESCE($7, s.fail_reason) END,
            failed_run_by = COALESCE($8, s.failed_run_by),
            model_info = s.model_info || $9::jsonb,
            conversation_errors = CASE WHEN $10::jsonb IS NULL THEN s.conversation_errors ELSE (
              SELECT COALESCE(jsonb_agg(e ORDER BY i), '[]'::jsonb) FROM jsonb_array_elements(s.conversation_errors || jsonb_build_array($10::jsonb))
                WITH ORDINALITY AS x(e, i)
              WHERE i > jsonb_array_length(s.conversation_errors) + 1 - $11) END,
            updated_at = $12
          WHERE s.org_id = $1 AND s.id = $2::text AND NOT s.is_deleted
            AND ($13::text IS NULL OR to_jsonb(s) -> 'ext' -> 'activeRun' ->> 'runId' = $13)
            AND ($14::timestamptz IS NULL OR (s.status = $15 AND s.last_activity_at < $14))`,
        [
          k.orgId,
          oid,
          patch.lastActivityAt === undefined
            ? null
            : new Date(patch.lastActivityAt),
          patch.title ?? null,
          patch.status ?? null,
          patch.clearFailReason === true,
          patch.failReason ?? null,
          patch.failedRunBy ? (oidOf(patch.failedRunBy) ?? null) : null,
          JSON.stringify(modelPatch),
          entry
            ? JSON.stringify(
                stripNul(entry, 'conversation', 'conversation_errors'),
              )
            : null,
          MAX_CONVERSATION_ERRORS,
          now,
          patch.leaseRunId ?? null,
          // The column keeps microseconds, the time read from it only milliseconds.
          patch.onlyIfIdleSince !== undefined
            ? new Date(patch.onlyIfIdleSince + 1)
            : null,
          LIVE,
        ],
      );
      return (r.rowCount ?? 0) > 0;
    });
  }

  async setTitle(
    id: string,
    title: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(tx, { write: true }, (k) =>
      this.one(
        k,
        SQL(`/* pipeshub:conversation.set_title */ UPDATE conversation.chat_sessions s SET title = $3, updated_at = $4
          WHERE s.org_id = $1 AND s.id = $2::text RETURNING @{S}`),
        [k.orgId, oid, stripNul(title, 'conversation', 'title'), new Date()],
        DOC_SHAPE,
      ),
    );
  }

  async replaceTitle(
    sessionId: string,
    orgId: string,
    expected: string,
    title: string,
    tx?: Tx,
  ): Promise<boolean> {
    const oid = oidOf(sessionId);
    if (!oid) return false;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // No `updated_at`: this rewrite is not an edit of the chat.
      const r = await k.query(
        SQL(`/* pipeshub:conversation.replace_title */ UPDATE conversation.chat_sessions s SET title = $4
          WHERE s.org_id = $1 AND s.id = $2::text AND s.title = $3`),
        [k.orgId, oid, expected, stripNul(title, 'conversation', 'title')],
      );
      return (r.rowCount ?? 0) > 0;
    });
  }

  async setSharing(
    scope: SessionScope,
    id: string,
    patch: {
      isShared?: boolean;
      sharedWith: SessionShareDto[];
      clearShareLink?: boolean;
      aclBump?: Record<string, unknown>;
      orgId?: string;
      expectedRev?: number;
    },
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    if (Object.keys(patch.aclBump ?? {}).length > 0) {
      throw new Error('Access versions are not kept on this document store');
    }
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(tx, { write: true }, async (k) => {
      if (patch.orgId !== undefined) assertOrg(k, patch.orgId);
      // Held first: a share committed between this read and the update would otherwise go unseen in the comparison.
      await k.query(LOCK_SESSION, [k.orgId, oid]);
      const before = await this.one(k, BY_ID, [k.orgId, oid], DOC_SHAPE);
      // With the counter read, only while the chat is still at it, and moving it.
      const done = await k.query(
        `/* pipeshub:conversation.set_sharing */ UPDATE conversation.chat_sessions s SET
            is_shared = CASE WHEN $4::boolean THEN $5::boolean ELSE s.is_shared END,
            share_link = CASE WHEN $6::boolean THEN NULL ELSE s.share_link END, updated_at = $7,
            rev = CASE WHEN $8::int IS NULL THEN s.rev ELSE s.rev + 1 END
          WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = $3 AND NOT s.is_deleted
            AND ($8::int IS NULL OR s.rev = $8)`,
        [
          k.orgId,
          oid,
          scope.kind,
          patch.isShared !== undefined,
          patch.isShared ?? false,
          !!patch.clearShareLink,
          new Date(),
          patch.expectedRev ?? null,
        ],
      );
      if (done.rowCount !== 1) return null;
      await replaceMembers(k, 'chat', oid, patch.sharedWith);
      const saved = await this.one(k, BY_ID, [k.orgId, oid], DOC_SHAPE);
      // Shared as it already was: nobody can read it who could not before, so there is no change to tell.
      if (saved && sharingOf(before ?? {}) !== sharingOf(saved))
        await this.sessionsChanged(k, 'session.sharing', [oid]);
      return saved;
    });
  }

  async setArchived(
    scope: SessionScope,
    id: string,
    orgId: string,
    archived: { by: string } | null,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const updated = await this.one(
        k,
        SQL(`/* pipeshub:conversation.set_archived */ UPDATE conversation.chat_sessions s SET
            is_archived = $4::boolean, archived_by = $5::text, is_pinned = s.is_pinned AND NOT $4::boolean,
            nulls = CASE WHEN $5::text IS NULL THEN array_append(array_remove(s.nulls, 'archived_by'), 'archived_by') ELSE array_remove(s.nulls, 'archived_by') END,
            last_activity_at = $6, updated_at = $6
          WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = $3 AND NOT s.is_deleted
            AND s.is_archived = NOT $4::boolean RETURNING @{S}`),
        [
          k.orgId,
          oid,
          scope.kind,
          archived !== null,
          archived?.by ?? null,
          new Date(),
        ],
        DOC_SHAPE,
      );
      // Archiving takes a chat from its project, and an agent chat from the people it is shared with: who can read it changes.
      if (updated) await this.sessionsChanged(k, 'session.visibility', [oid]);
      return updated;
    });
  }

  async discardSession(
    id: string,
    orgId: string,
    tx?: Tx,
    opts: { onlyDeleted?: boolean } = {},
  ): Promise<{ sessions: number; messages: number }> {
    const oid = oidOf(id);
    if (!oid) return { sessions: 0, messages: 0 };
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // The session first, then its messages: a write that takes the chat's stamp locks the session before it writes a
      // message, so taking them in the other order could deadlock with it. A purge (`onlyDeleted`) takes only a deleted one.
      const held = await k.query(
        opts.onlyDeleted
          ? '/* pipeshub:conversation.discard_session_deleted */ SELECT 1 FROM conversation.chat_sessions WHERE org_id = $1 AND id = $2::text AND is_deleted FOR UPDATE'
          : '/* pipeshub:conversation.discard_session_lock */ SELECT 1 FROM conversation.chat_sessions WHERE org_id = $1 AND id = $2::text FOR UPDATE',
        [k.orgId, oid],
      );
      if (opts.onlyDeleted && !held.rows.length) {
        return { sessions: 0, messages: 0 };
      }
      const messages = await k.query<Pick<MessageSqlRow, 'citations'>>(
        '/* pipeshub:conversation.discard_session_messages */ DELETE FROM conversation.chat_messages WHERE org_id = $1 AND session_id = $2::text RETURNING citations',
        [k.orgId, oid],
      );
      await this.dropCitations(k, citationIdsOf(messages.rows));
      // Members follow the session (the foreign key cascades).
      const sessions = await k.query(
        '/* pipeshub:conversation.discard_session */ DELETE FROM conversation.chat_sessions WHERE org_id = $1 AND id = $2::text',
        [k.orgId, oid],
      );
      if ((sessions.rowCount ?? 0) + (messages.rowCount ?? 0) > 0)
        await this.sessionsChanged(k, 'session.deleted', [oid]);
      return {
        sessions: sessions.rowCount ?? 0,
        messages: messages.rowCount ?? 0,
      };
    });
  }

  async hardDeleteTemporary(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, actor.orgId);
      const session = await this.one(
        k,
        SQL(
          `/* pipeshub:conversation.find_temporary */ SELECT @{S} FROM conversation.chat_sessions s
            WHERE s.org_id = $1 AND s.id = $2::text AND s.user_id = $3::text AND s.is_temporary AND NOT s.is_deleted`,
        ),
        [k.orgId, oid, actor.userId],
        DOC_SHAPE,
      );
      if (!session) return null;
      const { rows } = await k.query<{
        citations: Array<{ citationId?: string }>;
      }>(
        `/* pipeshub:conversation.temporary_citations */ SELECT m.citations FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text`,
        [k.orgId, oid],
      );
      const citationIds = rows
        .flatMap((r) => r.citations.map((c) => c.citationId))
        .filter((x): x is string => !!x);
      // Only the citations no other chat names, as every other path drops them (`dropCitations`).
      const gone = oidsOf(
        await unusedCitationIds(citationIds, (wanted) =>
          namedCitations(k, wanted, oid),
        ),
      );
      if (gone.length) {
        await k.query(
          '/* pipeshub:conversation.delete_temporary_citations */ DELETE FROM conversation.citations WHERE org_id = $1 AND id = ANY($2::text[])',
          [k.orgId, gone],
        );
        await dropVerificationsOf(k, gone);
      }
      await k.query(
        '/* pipeshub:conversation.hard_delete_temporary */ DELETE FROM conversation.chat_sessions WHERE org_id = $1 AND id = $2::text',
        [k.orgId, oid],
      );
      await this.sessionsChanged(k, 'session.deleted', [oid]);
      return { session, citationIds };
    });
  }

  async listExpiredTemporary(
    now: Date,
    after: ExpiredTemporaryCursor | null,
    limit: number,
  ): Promise<ExpiredTemporaryDto[]> {
    const afterId = after !== null ? oidOf(after.id) : null;
    if (limit <= 0 || afterId === undefined) return [];
    // Jobs role, every org: the sweeper has no request org, and a normal
    // unit would throw MissingOrgContext or see only one tenant.
    return jobsReadAcrossOrgs('ttl-sweeper', async (k) => {
      const { rows } = await k.query<{
        id: string;
        org_id: string;
        user_id: string;
        expires_at: Date;
      }>(
        `/* pipeshub:conversation.expired_temporary */ SELECT s.id, s.org_id, s.user_id, s.expires_at FROM conversation.chat_sessions s
            WHERE s.is_temporary AND NOT s.is_deleted AND s.expires_at IS NOT NULL AND s.expires_at <= $1
              AND ($3::timestamptz IS NULL OR (s.expires_at, s.id) > ($3::timestamptz, $4::text))
            ORDER BY s.expires_at, s.id LIMIT $2`,
        [
          now,
          limit,
          after !== null ? new Date(after.expiresAt) : null,
          afterId,
        ],
      );
      return rows.map((r) => ({
        id: r.id,
        expiresAt: new Date(r.expires_at).getTime(),
        orgId: r.org_id,
        userId: r.user_id,
      }));
    });
  }

  async setPinned(
    id: string,
    actor: SessionActor,
    pinned: boolean,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(tx, { write: true }, (k) => {
      assertOrg(k, actor.orgId);
      // No `updated_at`: pinning is not an edit of the chat.
      return this.one(
        k,
        SQL(`/* pipeshub:conversation.set_pinned */ UPDATE conversation.chat_sessions s SET is_pinned = $3::boolean
          WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = 'chat' AND s.user_id = $4::text AND s.initiator = $4::text
            AND NOT s.is_deleted AND (NOT $3::boolean OR NOT s.is_archived) RETURNING @{S}`),
        [k.orgId, oid, pinned, actor.userId],
        DOC_SHAPE,
      );
    });
  }

  async softDelete(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    return inUnit(tx, { write: true }, async (k) => {
      const conversation = await this.findDeletable(id, actor, tx);
      if (!conversation) throw new NotFoundError('Conversation not found');
      const now = new Date();
      const updated = await this.one(
        k,
        SQL(`/* pipeshub:conversation.soft_delete */ UPDATE conversation.chat_sessions s SET is_deleted = true, deleted_by = $3,
            last_activity_at = $4, updated_at = $4, deleted_at = $5 WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = 'chat' RETURNING @{S}`),
        [k.orgId, conversation._id, actor.userId, now, now.getTime()],
        DOC_SHAPE,
      );
      if (!updated)
        throw new InternalServerError('Failed to delete conversation');
      await this.sessionsChanged(k, 'session.deleted', [conversation._id]);
      const { rows } = await k.query<{
        citations: Array<{ citationId?: string }>;
      }>(
        `/* pipeshub:conversation.deleted_citations */ SELECT m.citations FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text ORDER BY m.seq`,
        [k.orgId, conversation._id],
      );
      const citationIds = rows
        .flatMap((r) => r.citations.map((c) => c.citationId))
        .filter((x): x is string => !!x);
      return { session: updated, citationIds };
    });
  }

  async softDeleteAgent(
    id: string,
    orgId: string,
    userId: string,
    agentKey: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    const now = new Date();
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // One conditional write: a retried or concurrent delete matches nothing once the first has written.
      const deleted = await this.one(
        k,
        SQL(`/* pipeshub:conversation.soft_delete_agent */ UPDATE conversation.chat_sessions s SET is_deleted = true, deleted_by = $3,
            last_activity_at = $4, updated_at = $4, deleted_at = $6
          WHERE s.org_id = $1 AND s.id = $2::text AND NOT s.is_deleted AND s.session_type = 'agent'
            AND s.agent_key IS NOT DISTINCT FROM $5 RETURNING @{S}`),
        [k.orgId, oid, userId, now, agentKey, now.getTime()],
        DOC_SHAPE,
      );
      if (deleted) await this.sessionsChanged(k, 'session.deleted', [oid]);
      return deleted;
    });
  }

  async softDeleteByAgent(
    orgId: string,
    agentKey: string,
    deletedBy: string | null,
    tx?: Tx,
    keep: readonly string[] = [],
  ): Promise<number> {
    if (!agentKey) return 0;
    return this.softDeleteWhere(
      orgId,
      'agent',
      agentKey,
      deletedBy,
      tx,
      undefined,
      keep,
    );
  }

  async softDeleteProjectSessions(
    orgId: string,
    projectId: string,
    deletedBy: string,
    tx?: Tx,
  ): Promise<string[]> {
    const project = oidOf(projectId);
    const by = oidOf(deletedBy);
    if (!project) return [];
    // Not "none taken": the caller would mark the project deleted and leave its chats live.
    if (!by) {
      throw new InternalServerError('A project delete needs the deleting user');
    }
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const now = new Date();
      const { rows } = await k.query<{ id: string }>(
        `/* pipeshub:conversation.soft_delete_project_sessions */ UPDATE conversation.chat_sessions SET is_deleted = true,
          deleted_by = $3, last_activity_at = $4, updated_at = $4, deleted_at = $5
          WHERE org_id = $1 AND project_id = $2::text AND NOT is_deleted RETURNING id`,
        [k.orgId, project, by, now, now.getTime()],
      );
      const ids = rows.map((r) => r.id);
      await this.sessionsChanged(k, 'session.deleted', ids);
      return ids;
    });
  }

  async softDeleteByProject(
    orgId: string,
    projectId: string,
    deletedBy: string | null,
    tx?: Tx,
  ): Promise<number> {
    const project = oidOf(projectId);
    if (!project) return 0;
    return this.softDeleteWhere(orgId, 'project', project, deletedBy, tx);
  }

  async softDeleteByOwner(
    orgId: string,
    userId: string,
    deletedAt: number,
    keep: readonly string[] = [],
  ): Promise<number> {
    const owner = oidOf(userId);
    if (!owner) return 0;
    return this.softDeleteWhere(
      orgId,
      'owner',
      owner,
      null,
      undefined,
      deletedAt,
      keep,
    );
  }

  async softDeleteInactiveBefore(
    orgId: string,
    cutoff: number,
    limit: number,
    dryRun = false,
  ): Promise<number> {
    // A janitor run binds no org of its own: bind this one, in a fresh unit, as the other cross-org purges do.
    return asOrg(orgId, () =>
      inUnit(undefined, { write: !dryRun, fresh: true }, async (k) => {
        assertOrg(k, orgId);
        // shortcut: no (org_id, last_activity_at) index, so each org's run scans its chats; add one if orgs grow large.
        if (dryRun) {
          const { rows } = await k.query<{ n: string }>(
            `/* pipeshub:conversation.inactive_sessions */ SELECT count(*)::text AS n FROM (SELECT id
              FROM conversation.chat_sessions WHERE org_id = $1 AND NOT is_deleted AND NOT is_pinned
              AND NOT is_temporary AND NOT is_archived AND last_activity_at < $2 ORDER BY last_activity_at LIMIT $3) picked`,
            [k.orgId, new Date(cutoff), limit],
          );
          return Number(rows[0]?.n ?? 0);
        }
        const now = new Date();
        const { rows } = await k.query<{ id: string }>(
          `/* pipeshub:conversation.soft_delete_inactive */ UPDATE conversation.chat_sessions s SET is_deleted = true,
            last_activity_at = $4, updated_at = $4, deleted_at = $5
            FROM (SELECT id FROM conversation.chat_sessions WHERE org_id = $1 AND NOT is_deleted AND NOT is_pinned
              AND NOT is_temporary AND NOT is_archived AND last_activity_at < $2 ORDER BY last_activity_at LIMIT $3 FOR UPDATE SKIP LOCKED) picked
            WHERE s.org_id = $1 AND s.id = picked.id RETURNING s.id`,
          [k.orgId, new Date(cutoff), limit, now, now.getTime()],
        );
        await this.sessionsChanged(
          k,
          'session.deleted',
          rows.map((r) => r.id),
        );
        return rows.length;
      }),
    );
  }

  private async softDeleteWhere(
    orgId: string,
    by: 'agent' | 'project' | 'owner',
    value: string,
    deletedBy: string | null,
    tx?: Tx,
    deletedAt?: number,
    keep: readonly string[] = [],
  ): Promise<number> {
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const now = new Date();
      const kept = keep.flatMap((id) => oidOf(id) ?? []);
      const { rows } = await k.query<{ id: string }>(
        by === 'agent'
          ? `/* pipeshub:conversation.soft_delete_by_agent */ UPDATE conversation.chat_sessions SET is_deleted = true,
              deleted_by = COALESCE($3, deleted_by), last_activity_at = $4, updated_at = $4, deleted_at = $5
              WHERE org_id = $1 AND agent_key = $2 AND NOT is_deleted AND id <> ALL($6::text[]) RETURNING id`
          : by === 'project'
            ? `/* pipeshub:conversation.soft_delete_by_project */ UPDATE conversation.chat_sessions SET is_deleted = true,
              deleted_by = COALESCE($3, deleted_by), last_activity_at = $4, updated_at = $4, deleted_at = $5
              WHERE org_id = $1 AND project_id = $2::text AND NOT is_deleted RETURNING id`
            : `/* pipeshub:conversation.soft_delete_by_owner */ UPDATE conversation.chat_sessions SET is_deleted = true,
              deleted_by = COALESCE($3, deleted_by), last_activity_at = $4, updated_at = $4, deleted_at = $5
              WHERE org_id = $1 AND user_id = $2::text AND NOT is_deleted AND id <> ALL($6::text[]) RETURNING id`,
        [
          k.orgId,
          value,
          (deletedBy && oidOf(deletedBy)) || null,
          now,
          deletedAt ?? now.getTime(),
          ...(by === 'project' ? [] : [kept]),
        ],
      );
      await this.sessionsChanged(
        k,
        'session.deleted',
        rows.map((r) => r.id),
      );
      return rows.length;
    });
  }

  async setProjectLink(
    scope: SessionScope,
    id: string,
    link: {
      projectId: string;
      projectVisibility: 'private' | 'project';
    } | null,
  ): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(undefined, { write: true }, async (k) => {
      const linked = await this.one(
        k,
        SQL(`/* pipeshub:conversation.set_project_link */ UPDATE conversation.chat_sessions s SET project_id = $5, project_visibility = $6, updated_at = $7
          WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = $3 AND ($4::text IS NULL OR s.agent_key = $4) RETURNING @{S}`),
        [
          k.orgId,
          oid,
          ...scopeArgs(scope),
          link?.projectId ?? null,
          link?.projectVisibility ?? null,
          new Date(),
        ],
        DOC_SHAPE,
      );
      if (linked) await this.sessionsChanged(k, 'session.project', [oid]);
      return linked;
    });
  }

  async setProjectVisibility(
    scope: SessionScope,
    id: string,
    visibility: 'private' | 'project',
  ): Promise<ChatSessionDto | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(undefined, { write: true }, async (k) => {
      const changed = await this.one(
        k,
        SQL(`/* pipeshub:conversation.set_project_visibility */ UPDATE conversation.chat_sessions s SET project_visibility = $5, updated_at = $6
          WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = $3 AND ($4::text IS NULL OR s.agent_key = $4) RETURNING @{S}`),
        [k.orgId, oid, ...scopeArgs(scope), visibility, new Date()],
        DOC_SHAPE,
      );
      if (changed) await this.sessionsChanged(k, 'session.visibility', [oid]);
      return changed;
    });
  }

  // ---- run lease
  /**
   * Claims the thread for a new run. Each attempt is its own short unit (the claim and its row lock end with it), so a
   * request waiting for the running turn to settle never holds a lock.
   */
  async reserveRun(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    settleMs: number = ACTIVE_RUN_SETTLE_MS,
    lookup: Pick<SessionLookup, 'editionFilter'> = {},
  ): Promise<RunReservation | null> {
    refuseEditionFilter(lookup.editionFilter);
    const oid = oidOf(id);
    if (!oid) return null;
    const deadline = Date.now() + settleMs;
    const runId = randomUUID();
    for (;;) {
      const now = Date.now();
      const outcome = await inUnit(
        undefined,
        { write: true, fresh: true },
        async (k) => {
          assertOrg(k, actor.orgId);
          const [kind, key] = scopeArgs(scope);
          const { rows } = await k.query<{ previous: string | null }>(
            SQL(`/* pipeshub:conversation.reserve_run */ WITH prev AS (
              SELECT s.status FROM conversation.chat_sessions s
               WHERE s.org_id = $1 AND s.id = $2::text AND NOT s.is_deleted AND s.session_type = $3 AND ($4::text IS NULL OR s.agent_key = $4)
                 AND @{OW} FOR UPDATE OF s)
            UPDATE conversation.chat_sessions s SET status = $6, last_activity_at = $7, active_run_id = $8, updated_at = $7
              FROM prev
             WHERE s.org_id = $1 AND s.id = $2::text
               AND (prev.status IS DISTINCT FROM $6 OR s.last_activity_at IS NULL OR s.last_activity_at <= $9)
            RETURNING prev.status AS previous`),
            [
              k.orgId,
              oid,
              kind,
              key,
              actor.userId,
              LIVE,
              new Date(now),
              runId,
              new Date(now - ACTIVE_RUN_WINDOW_MS),
            ],
          );
          if (rows[0]) {
            const was = rows[0].previous ?? CONVERSATION_STATUS.COMPLETE;
            return {
              sessionId: oid,
              runId,
              previousStatus: was === LIVE ? CONVERSATION_STATUS.FAILED : was,
            };
          }
          const seen = await k.query(
            SQL(`/* pipeshub:conversation.run_visible */ SELECT 1 FROM conversation.chat_sessions s
            WHERE s.org_id = $1 AND s.id = $2::text AND NOT s.is_deleted AND s.session_type = $3 AND ($4::text IS NULL OR s.agent_key = $4)
              AND @{OW}`),
            [k.orgId, oid, kind, key, actor.userId],
          );
          return seen.rowCount ? ('busy' as const) : null;
        },
      );
      if (outcome === null) return null;
      if (outcome !== 'busy') return outcome;
      if (Date.now() >= deadline) {
        throw new ConflictError(
          'A response is still being generated for this conversation. Wait for it to finish, or stop it, then send your message again.',
        );
      }
      await new Promise((resolve) => setTimeout(resolve, ACTIVE_RUN_POLL_MS));
    }
  }

  async releaseRun(r: RunReservation): Promise<void> {
    await inUnit(undefined, { write: true, fresh: true }, (k) =>
      k.query(
        `/* pipeshub:conversation.release_run */ UPDATE conversation.chat_sessions SET status = $3, updated_at = $5
          WHERE org_id = $1 AND id = $2::text AND status = $6 AND active_run_id = $4`,
        [k.orgId, r.sessionId, r.previousStatus, r.runId, new Date(), LIVE],
      ),
    );
  }

  async holdRun(
    r: Pick<RunReservation, 'sessionId' | 'runId'>,
    tx?: Tx,
  ): Promise<boolean> {
    return inUnit(tx, { write: true }, async (k) => {
      const held = await k.query(
        `/* pipeshub:conversation.hold_run */ UPDATE conversation.chat_sessions SET last_activity_at = $4
          WHERE org_id = $1 AND id = $2::text AND active_run_id = $3`,
        [k.orgId, r.sessionId, r.runId, new Date()],
      );
      return (held.rowCount ?? 0) === 1;
    });
  }

  async touchRun(id: string, runId?: string): Promise<void> {
    const oid = oidOf(id);
    if (!oid) return;
    await inUnit(undefined, { write: true, fresh: true }, (k) =>
      k.query(
        `/* pipeshub:conversation.touch_run */ UPDATE conversation.chat_sessions SET last_activity_at = $3
          WHERE org_id = $1 AND id = $2::text AND status = $5 AND ($4::text IS NULL OR active_run_id = $4)`,
        [k.orgId, oid, new Date(), runId ?? null, LIVE],
      ),
    );
  }

  async listIdleRuns(
    since: number,
    until: number,
    limit: number,
  ): Promise<IdleRunSession[]> {
    return jobsReadAcrossOrgs('conversation-idle-runs', async (k) => {
      const { rows } = await k.query<{
        org_id: string;
        id: string;
        user_id: string;
        last_activity_at: Date;
      }>(
        // shortcut: reads the whole table once a minute, add a partial index on the status if it holds millions of chats
        `/* pipeshub:conversation.idle_runs */ SELECT s.org_id, s.id, s.user_id, s.last_activity_at FROM conversation.chat_sessions s
          WHERE s.status = $1 AND s.last_activity_at BETWEEN $2 AND $3 AND NOT s.is_deleted AND s.harness_version IS NULL
            AND to_jsonb(s) -> 'ext' -> 'activeRun' ->> 'runId' IS NULL
          ORDER BY s.last_activity_at LIMIT $4`,
        [LIVE, new Date(since), new Date(until), Math.max(1, limit)],
      );
      return rows.map((r) => ({
        orgId: r.org_id,
        id: r.id,
        userId: r.user_id,
        lastActivityAt: r.last_activity_at.getTime(),
      }));
    });
  }

  // ---- messages
  /**
   * Allocates the block of `seq` numbers under the session's row lock, then inserts the rows in order. A deleted
   * session takes no new rows: one landing during its purge would be left for no purge to find.
   */
  private async insertMessages(
    k: PgKernelTx,
    sessionId: string,
    messages: NewMessage[],
    sealed = false,
    touch = true,
  ): Promise<MessageDto[]> {
    if (!messages.length) return [];
    // The seq block and the change stamps are taken in one write that also moves the session's activity forward. A
    // deleted session takes no new rows: one landing during its purge would be left for no purge to find.
    const alloc = await k.query<{ next_seq: number; rev: number }>(
      `/* pipeshub:conversation.allocate_rows */ UPDATE conversation.chat_sessions SET next_seq = next_seq + $3, rev = rev + $3,
          last_activity_at = CASE WHEN $4::timestamptz IS NULL THEN last_activity_at ELSE GREATEST(last_activity_at, $4) END
        WHERE org_id = $1 AND id = $2::text AND NOT is_deleted RETURNING next_seq, rev`,
      [k.orgId, sessionId, messages.length, touch ? new Date() : null],
    );
    if (!alloc.rows[0])
      throw new NotFoundError(
        'Chat session not found while allocating message sequence',
      );
    const start = alloc.rows[0].next_seq - messages.length + 1;
    const startRev = alloc.rows[0].rev - messages.length + 1;
    const out: MessageDto[] = [];
    for (const [i, message] of messages.entries()) {
      out.push(
        await this.insertOne(
          k,
          sessionId,
          start + i,
          message,
          startRev + i,
          sealed,
        ),
      );
    }
    return out;
  }

  private async insertOne(
    k: PgKernelTx,
    sessionId: string,
    seq: number,
    message: NewMessage,
    changeRev: number,
    sealed: boolean,
  ): Promise<MessageDto> {
    const clean = stripNul(message, 'conversation', 'message');
    const m = sealed ? clean : sealAnswerForStorage(clean);
    const s = storedMessage(m);
    const now = new Date();
    const { rows } = await k.query<MessageSqlRow>(
      SQL(`/* pipeshub:conversation.insert_message */ INSERT INTO conversation.chat_messages AS m
        (org_id, session_id, seq, id, message_type, content, content_format, status, confidence, citations,
         follow_up_questions, feedback, metadata, model_info, applied_filters, attachments, reference_data, tools, reasoning, parts,
         created_at, updated_at, sender_id, label, harness, label_ver, provenance, label_history, unavailable_tools, change_rev,
         author_user_id, requested_by, in_reply_to)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11::jsonb, $12::jsonb, $13::jsonb, $14::jsonb, $15::jsonb, $16::jsonb,
                $17::jsonb, $18::jsonb, $19::jsonb, $20::jsonb, $21, $22, $23, $24::jsonb, $25::jsonb, $26, $27::jsonb, $28::jsonb, $29::jsonb,
                $30, $31, $32, $33)
        RETURNING @{M}`),
      [
        k.orgId,
        sessionId,
        seq,
        newObjectId(),
        m.messageType,
        // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- callers can omit the text; the document schema defaulted it to ''
        m.content ?? '',
        m.contentFormat ?? 'MARKDOWN',
        m.status ?? null,
        m.confidence ?? null,
        JSON.stringify(s.citations),
        JSON.stringify(s.followUpQuestions),
        JSON.stringify(s.feedback),
        s.metadata ? JSON.stringify(s.metadata) : null,
        JSON.stringify(s.modelInfo),
        s.appliedFilters ? JSON.stringify(s.appliedFilters) : null,
        JSON.stringify(s.attachments),
        JSON.stringify(s.referenceData),
        JSON.stringify(s.tools),
        JSON.stringify(s.reasoning),
        JSON.stringify(s.parts),
        m.createdAt ?? now,
        m.updatedAt ?? now,
        ...harnessParams(s),
        m.labelVer ?? null,
        m.provenance ? JSON.stringify(m.provenance) : null,
        JSON.stringify(m.labelHistory ?? []),
        JSON.stringify(s.unavailableTools),
        changeRev,
        ...authorshipParams(m),
      ],
    );
    return messageDto(rows[0] as MessageSqlRow, k.orgId).dto;
  }

  async appendMessages(
    sessionId: string,
    orgId: string,
    msgs: NewMessage[],
    tx?: Tx,
    opts?: RowWriteOptions,
  ): Promise<MessageDto[]> {
    if (!msgs.length) return [];
    const oid = oidOf(sessionId);
    if (!oid)
      throw new NotFoundError(
        'Chat session not found while allocating message sequence',
      );
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const written = await this.insertMessages(
        k,
        oid,
        msgs,
        opts?.sealed,
        opts?.keepActivity !== true,
      );
      await this.added(k, oid, written);
      return written;
    });
  }

  /** The change row of rows just appended to `sessionId`. */
  private added(
    k: PgKernelTx,
    sessionId: string,
    written: readonly MessageDto[],
  ): Promise<void> {
    return this.changed(k, [
      {
        orgId: k.orgId,
        sessionId,
        kind: 'messages.added',
        messageIds: written.map((m) => m._id),
      },
    ]);
  }

  private rewritten(
    k: PgKernelTx,
    rows: ReadonlyArray<{ sessionId: string; messageId: string }>,
  ): Promise<void> {
    return this.changed(k, changesOfRows(k.orgId, 'messages.rewritten', rows));
  }

  async replaceMessage(
    messageId: string,
    orgId: string,
    msg: NewMessage,
    tx?: Tx,
    opts?: RowWriteOptions,
  ): Promise<MessageDto | null> {
    const oid = oidOf(messageId);
    if (!oid) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // The chat first, then the row (lockChatForRowWrite).
      const chat = await k.query<{ session_id: string }>(
        '/* pipeshub:conversation.message_chat */ SELECT m.session_id FROM conversation.chat_messages m WHERE m.org_id = $1 AND m.id = $2::text',
        [k.orgId, oid],
      );
      const chatId = chat.rows[0]?.session_id;
      if (
        chatId === undefined ||
        !(await answerShares.lockChatForRowWrite(k, chatId))
      )
        return null;
      // Locked and read with its label: the label of the version being replaced is archived, with its run and share, in the
      // same statement. The new version is shared with no one and has no asks.
      const found = await k.query<{
        id: string;
        session_id: string;
        message_type: string;
        label_ver: string | null;
        provenance: unknown;
        label_history: unknown;
        run_id: string | null;
        sources_read: unknown;
        parts: unknown;
        consent: unknown;
        consent_to: unknown;
        citations: MessageSqlRow['citations'];
        content_rev: number | null;
        created_at: Date | string | null;
      }>(
        `/* pipeshub:conversation.message_position */ SELECT m.id, m.session_id, m.message_type, m.label_ver, m.provenance, m.label_history,
            m.harness->>'runId' AS run_id, m.harness->'sourcesRead' AS sources_read, m.parts, m.consent, m.consent_to, m.citations, m.content_rev, m.created_at
          FROM conversation.chat_messages m WHERE m.org_id = $1 AND m.id = $2::text AND m.removed_at IS NULL FOR UPDATE`,
        [k.orgId, oid],
      );
      // A row retired before the chat lock was taken stays retired: it is never written over.
      const current = found.rows[0];
      if (!current) return null;
      const archive = replacedLabelHistory({
        messageType: current.message_type,
        labelVer: current.label_ver ?? undefined,
        provenance: current.provenance ?? undefined,
        labelHistory: current.label_history,
        ...(current.run_id !== null && { runId: current.run_id }),
        // A row saved without a lease names its run only in its steps: the archive keeps that run, as the Mongo store's does.
        parts: current.parts,
        sourcesRead: current.sources_read ?? undefined,
        consent: current.consent ?? undefined,
        consentTo: current.consent_to,
      });
      const clean = stripNul(msg, 'conversation', 'message');
      const stamped = opts?.sealed ? clean : sealAnswerForStorage(clean);
      const s = storedMessage(stamped);
      const changeRev = await takeChangeRevs(k, current.session_id, 1);
      const now = new Date();
      const { rows } = await k.query<
        MessageSqlRow & { content_rev_after: number | null }
      >(
        SQL(`/* pipeshub:conversation.replace_message */ UPDATE conversation.chat_messages m SET
            message_type = $3, content = $4, content_format = $5, status = $6, confidence = $7, citations = $8::jsonb,
            follow_up_questions = $9::jsonb, feedback = $10::jsonb, metadata = $11::jsonb, model_info = $12::jsonb, applied_filters = $13::jsonb,
            attachments = $14::jsonb, reference_data = $15::jsonb, tools = $16::jsonb, reasoning = $17::jsonb, parts = $18::jsonb,
            created_at = $19, updated_at = $20, sender_id = $21, label = $22::jsonb, harness = $23::jsonb,
            label_ver = $24, provenance = $25::jsonb, label_history = $26::jsonb, unavailable_tools = $27::jsonb, change_rev = $28,
            content_rev = CASE WHEN m.content IS DISTINCT FROM $4 OR m.parts IS DISTINCT FROM $18::jsonb
              THEN COALESCE(m.content_rev, 0) + 1 ELSE m.content_rev END,
            author_user_id = $29, requested_by = $30, in_reply_to = $31,
            consent = NULL, consent_to = '[]', share_requests = '[]'
          WHERE m.org_id = $1 AND m.id = $2::text RETURNING @{M}, m.content_rev AS content_rev_after`),
        [
          k.orgId,
          oid,
          stamped.messageType,
          // eslint-disable-next-line @typescript-eslint/no-unnecessary-condition -- callers can omit the text; the document schema defaulted it to ''
          stamped.content ?? '',
          stamped.contentFormat ?? 'MARKDOWN',
          stamped.status ?? null,
          stamped.confidence ?? null,
          JSON.stringify(s.citations),
          JSON.stringify(s.followUpQuestions),
          JSON.stringify(s.feedback),
          s.metadata ? JSON.stringify(s.metadata) : null,
          JSON.stringify(s.modelInfo),
          s.appliedFilters ? JSON.stringify(s.appliedFilters) : null,
          JSON.stringify(s.attachments),
          JSON.stringify(s.referenceData),
          JSON.stringify(s.tools),
          JSON.stringify(s.reasoning),
          JSON.stringify(s.parts),
          stamped.createdAt ?? now,
          stamped.updatedAt ?? now,
          ...harnessParams(s),
          stamped.labelVer ?? null,
          stamped.provenance ? JSON.stringify(stamped.provenance) : null,
          JSON.stringify(archive ?? []),
          JSON.stringify(s.unavailableTools),
          changeRev,
          ...authorshipParams(stamped),
        ],
      );
      // Readers are told of new text, and of a moved time said (a regenerated answer, keyed by it), never of the same
      // row written again; only new text moves the revision.
      const saidAt = (at: Date | string | null | undefined): number | null =>
        at == null ? null : new Date(at).getTime();
      if (
        rows[0] &&
        (rows[0].content_rev_after !== current.content_rev ||
          saidAt(rows[0].created_at) !== saidAt(current.created_at))
      )
        await this.rewritten(k, [
          { sessionId: current.session_id, messageId: current.id },
        ]);
      const keep = new Set(citationIdsOf(rows));
      await this.dropCitations(
        k,
        citationIdsOf(found.rows).filter((id) => !keep.has(id)),
      );
      return rows[0] ? messageDto(rows[0], k.orgId).dto : null;
    });
  }

  async retireMessages(
    sessionId: string,
    orgId: string,
    messageIds: readonly string[],
    removedBy?: string,
    tx?: Tx,
  ): Promise<number> {
    const sid = oidOf(sessionId);
    const ids = oidsOf([...new Set(messageIds)]);
    if (!sid || !ids.length) return 0;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // The chat first, then the rows (lockChatForRowWrite).
      if (!(await answerShares.lockChatForRowWrite(k, sid))) return 0;
      // Locked and read with their labels: each answer's label is archived, with the time it was retired, in its write.
      const found = await k.query<{
        id: string;
        message_type: string;
        label_ver: string | null;
        provenance: unknown;
        label_history: unknown;
        run_id: string | null;
        sources_read: unknown;
        parts: unknown;
        consent: unknown;
        consent_to: unknown;
        citations: MessageSqlRow['citations'];
        content: string | null;
      }>(
        `/* pipeshub:conversation.retire_rows_read */ SELECT m.id, m.message_type, m.label_ver, m.provenance, m.label_history,
            m.harness->>'runId' AS run_id, m.harness->'sourcesRead' AS sources_read, m.parts, m.consent, m.consent_to, m.citations, m.content
          FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.id = ANY($3::text[]) AND m.removed_at IS NULL
          ORDER BY m.seq FOR UPDATE`,
        [k.orgId, sid, ids],
      );
      if (!found.rows.length) return 0;
      const first = await takeChangeRevs(k, sid, found.rows.length);
      const removedAt = new Date();
      for (const [i, row] of found.rows.entries()) {
        const history = archivedLabelHistory(
          {
            messageType: row.message_type,
            labelVer: row.label_ver ?? undefined,
            provenance: row.provenance ?? undefined,
            labelHistory: row.label_history,
            ...(row.run_id !== null && { runId: row.run_id }),
            parts: row.parts,
            sourcesRead: row.sources_read ?? undefined,
            consent: row.consent ?? undefined,
            consentTo: row.consent_to,
          },
          removedAt,
        );
        await k.query(
          `/* pipeshub:conversation.retire_row */ UPDATE conversation.chat_messages SET removed_at = $3, removed_by = $4,
              content = '', tools = '[]', parts = '[]', citations = '[]', change_rev = $5, updated_at = $3,
              content_rev = CASE WHEN COALESCE(content, '') <> '' OR COALESCE(parts, '[]'::jsonb) <> '[]'::jsonb
                THEN COALESCE(content_rev, 0) + 1 ELSE content_rev END,
              label_ver = CASE WHEN $6::jsonb IS NULL THEN label_ver ELSE $7 END,
              provenance = CASE WHEN $6::jsonb IS NULL THEN provenance ELSE NULL END,
              label_history = COALESCE($6::jsonb, label_history),
              harness = CASE WHEN $8::boolean THEN COALESCE(harness, '{}'::jsonb) || '{"carriedThread": true}'::jsonb ELSE harness END
            WHERE org_id = $1 AND id = $2::text`,
          [
            k.orgId,
            row.id,
            removedAt,
            removedBy ? (oidOf(removedBy) ?? null) : null,
            first + i,
            history ? JSON.stringify(history) : null,
            newObjectId(),
            // What it came with is told by its text alone in a row from before the mark, and the text goes.
            cameWithThreadText({
              messageType: row.message_type,
              content: row.content,
              parts: row.parts,
            }),
          ],
        );
      }
      await this.changed(
        k,
        changesOfRows(
          k.orgId,
          'messages.removed',
          found.rows.map((row) => ({ sessionId: sid, messageId: row.id })),
        ),
      );
      // A retired row names no citation any more: those no other message names go, as a deleted row's do.
      await this.dropCitations(k, citationIdsOf(found.rows));
      return found.rows.length;
    });
  }

  async reserveChangeRevs(
    sessionId: string,
    orgId: string,
    k: number,
    tx?: Tx,
  ): Promise<number> {
    const sid = oidOf(sessionId);
    if (!sid) throw new NotFoundError('Chat session not found');
    return inUnit(tx, { write: true }, (u) => {
      assertOrg(u, orgId);
      return takeChangeRevs(u, sid, k);
    });
  }

  /** Deletes the citations of removed or replaced rows that no message names any more (`unusedCitationIds`). */
  private async dropCitations(k: PgKernelTx, ids: string[]): Promise<void> {
    const gone = oidsOf(
      await unusedCitationIds(ids, (wanted) => namedCitations(k, wanted)),
    );
    if (!gone.length) return;
    await k.query(
      '/* pipeshub:conversation.drop_citations */ DELETE FROM conversation.citations WHERE org_id = $1 AND id = ANY($2::text[])',
      [k.orgId, gone],
    );
    await dropVerificationsOf(k, gone);
  }

  async deleteMessages(
    messageIds: string[],
    orgId: string,
    tx?: Tx,
    sessionId?: string,
  ): Promise<number> {
    const ids = oidsOf(messageIds);
    if (!ids.length) return 0;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const r = await k.query<
        Pick<MessageSqlRow, 'citations'> & { id: string; session_id: string }
      >(
        '/* pipeshub:conversation.delete_messages */ DELETE FROM conversation.chat_messages WHERE org_id = $1 AND id = ANY($2::text[]) AND ($3::text IS NULL OR session_id = $3) RETURNING id, session_id, citations',
        [k.orgId, ids, sessionId ? (oidOf(sessionId) ?? sessionId) : null],
      );
      await this.changed(
        k,
        changesOfRows(
          k.orgId,
          'messages.removed',
          r.rows.map((row) => ({
            sessionId: row.session_id,
            messageId: row.id,
          })),
        ),
      );
      await this.dropCitations(k, citationIdsOf(r.rows));
      return r.rowCount ?? 0;
    });
  }

  async updateUserQueryContent(
    messageId: string,
    orgId: string,
    sessionId: string,
    content: string | null,
    files?: QuestionFiles,
    tx?: Tx,
    writer?: QuestionWriter,
  ): Promise<MessageDto | null> {
    const mid = oidOf(messageId);
    const sid = oidOf(sessionId);
    if (!mid || !sid) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // Only a session of the org takes the stamp (the row policy hides any other): an id from elsewhere changes nothing.
      const changeRev = await takeChangeRevs(k, sid, 1).catch((e: unknown) => {
        if (e instanceof NotFoundError) return null;
        throw e;
      });
      if (changeRev === null) return null;
      // Read and held first, so the revision the write leaves says whether this write changed the text.
      const held = await k.query<{
        content_rev: number | null;
        seq: number;
        attachments: unknown;
        files_put_by: unknown;
        sender_id: string | null;
        author_user_id: string | null;
        requested_by: string | null;
        copied: boolean;
        content: string | null;
        owner_id: string;
        handed_over: unknown;
      }>(
        SQL(`/* pipeshub:conversation.update_user_query_read */ SELECT m.content, m.content_rev, m.seq, m.attachments, m.harness->'filesPutBy' AS files_put_by,
            m.sender_id, m.author_user_id, m.requested_by, COALESCE(m.harness->>'copied' = 'true', false) AS copied,
            s.user_id AS owner_id, s.metadata->'@{HANDED}' AS handed_over
          FROM conversation.chat_messages m JOIN conversation.chat_sessions s ON s.org_id = m.org_id AND s.id = m.session_id
          WHERE m.org_id = $1 AND m.id = $2::text AND m.session_id = $3::text FOR UPDATE OF m`),
        [k.orgId, mid, sid],
      );
      const before = held.rows[0];
      if (!before) return null;
      const { becomes, filesPutBy } = questionAfterEdit(
        {
          seq: before.seq,
          attachments: before.attachments,
          filesPutBy: before.files_put_by,
          senderId: before.sender_id,
          authorUserId: before.author_user_id,
          requestedBy: before.requested_by,
          copied: before.copied,
        },
        { ownerId: before.owner_id, handedOver: before.handed_over },
        files,
        writer?.userId,
      );
      const kept = {
        ...(filesPutBy && { filesPutBy }),
        // As at a retirement: its text alone may tell what it came with, and the text goes.
        ...(content !== null &&
          cameWithThreadText({
            messageType: 'user_query',
            content: before.content,
          }) && { carriedThread: true }),
      };
      const asks =
        becomes && writer
          ? storedMessage(
              stripNul(
                {
                  messageType: 'user_query',
                  appliedFilters: writer.appliedFilters,
                  referenceData: writer.referenceData,
                } satisfies Partial<NewMessage>,
                'conversation',
                'message',
              ) as NewMessage,
            )
          : null;
      const { rows } = await k.query<
        MessageSqlRow & { content_rev_after: number | null }
      >(
        SQL(`/* pipeshub:conversation.update_user_query */ UPDATE conversation.chat_messages m SET content = COALESCE($4::text, m.content),
            attachments = COALESCE($5::jsonb, m.attachments), updated_at = $6, change_rev = $7,
            harness = CASE WHEN $8::jsonb IS NULL THEN m.harness ELSE COALESCE(m.harness, '{}'::jsonb) || $8::jsonb END,
            content_rev = CASE WHEN m.content IS DISTINCT FROM COALESCE($4::text, m.content) THEN COALESCE(m.content_rev, 0) + 1 ELSE m.content_rev END,
            author_user_id = COALESCE($9::text, m.author_user_id),
            requested_by = CASE WHEN $9::text IS NULL THEN m.requested_by END,
            sender_id = CASE WHEN $9::text IS NULL THEN m.sender_id END,
            applied_filters = CASE WHEN $9::text IS NULL THEN m.applied_filters ELSE $10::jsonb END,
            metadata = CASE WHEN $9::text IS NULL AND (NOT $13::boolean OR m.content IS NOT DISTINCT FROM COALESCE($4::text, m.content)) THEN m.metadata
              WHEN $14::text IS NULL THEN m.metadata - $12::text
              ELSE COALESCE(m.metadata, '{}'::jsonb) || jsonb_build_object($12::text, $14::text) END,
            reference_data = CASE WHEN $9::text IS NULL THEN m.reference_data ELSE $11::jsonb END
          WHERE m.org_id = $1 AND m.id = $2::text AND m.session_id = $3::text AND m.message_type = 'user_query'
            AND @{LIVE} RETURNING @{M}, m.content_rev AS content_rev_after`),
        [
          k.orgId,
          mid,
          sid,
          content === null
            ? null
            : stripNul(content, 'conversation', 'message'),
          files
            ? JSON.stringify(
                stripNul(
                  storedAttachments(files.attachments),
                  'conversation',
                  'message',
                ),
              )
            : null,
          new Date(),
          changeRev,
          Object.keys(kept).length > 0
            ? JSON.stringify(stripNul(kept, 'conversation', 'message'))
            : null,
          asks && writer ? writer.userId : null,
          asks?.appliedFilters ? JSON.stringify(asks.appliedFilters) : null,
          asks ? JSON.stringify(asks.referenceData) : null,
          PART_AUTHOR_FIELD,
          writer?.saidBy !== undefined,
          writer?.saidBy ?? null,
        ],
      );
      if (!rows[0]) return null;
      // A question that is somebody else's now is told as new words are: its readers keep whose it is.
      if (rows[0].content_rev_after !== before.content_rev || asks !== null)
        await this.rewritten(k, [{ sessionId: sid, messageId: mid }]);
      return messageDto(rows[0], k.orgId).dto;
    });
  }

  async whoPutQuestionFiles(
    orgId: string,
    sessionId: string,
    messageId: string,
    tx?: Tx,
  ): Promise<FilePutBy[]> {
    const [mid, sid] = [oidOf(messageId), oidOf(sessionId)];
    if (!oidOf(orgId) || !mid || !sid) return [];
    return inUnit(tx, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        seq: number;
        attachments: unknown;
        files_put_by: unknown;
        sender_id: string | null;
        author_user_id: string | null;
        requested_by: string | null;
        copied: boolean;
        owner_id: string;
        handed_over: unknown;
      }>(
        SQL(`/* pipeshub:conversation.who_put_question_files */ SELECT m.seq, m.attachments, m.harness->'filesPutBy' AS files_put_by,
            m.sender_id, m.author_user_id, m.requested_by, COALESCE(m.harness->>'copied' = 'true', false) AS copied,
            s.user_id AS owner_id, s.metadata->'@{HANDED}' AS handed_over
          FROM conversation.chat_messages m JOIN conversation.chat_sessions s ON s.org_id = m.org_id AND s.id = m.session_id
          WHERE m.org_id = $1 AND m.id = $2::text AND m.session_id = $3::text AND m.message_type = 'user_query' AND @{LIVE}`),
        [k.orgId, mid, sid],
      );
      const row = rows[0];
      return row
        ? whoPutFiles(
            {
              seq: row.seq,
              attachments: row.attachments,
              filesPutBy: row.files_put_by,
              senderId: row.sender_id,
              authorUserId: row.author_user_id,
              requestedBy: row.requested_by,
              copied: row.copied,
            },
            { ownerId: row.owner_id, handedOver: row.handed_over },
          )
        : [];
    });
  }

  async appendFeedback(
    messageId: string,
    orgId: string,
    feedback: unknown,
    tx?: Tx,
  ): Promise<MessageDto | null> {
    const oid = oidOf(messageId);
    if (!oid) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const entry = storedFeedback(
        stripNul(feedback, 'conversation', 'feedback') as Record<
          string,
          unknown
        >,
      );
      const { rows } = await k.query<MessageSqlRow>(
        // The entry the same person gave before is replaced.
        SQL(`/* pipeshub:conversation.append_feedback */ UPDATE conversation.chat_messages m SET feedback = COALESCE((
              SELECT jsonb_agg(e ORDER BY i) FROM jsonb_array_elements(m.feedback) WITH ORDINALITY AS f(e, i)
              WHERE (e->>'feedbackProvider') IS DISTINCT FROM ($3::jsonb->>'feedbackProvider')), '[]'::jsonb) || jsonb_build_array($3::jsonb),
            updated_at = $4
          WHERE m.org_id = $1 AND m.id = $2::text AND m.removed_at IS NULL RETURNING @{M}`),
        [k.orgId, oid, JSON.stringify(entry), new Date()],
      );
      return rows[0] ? messageDto(rows[0], k.orgId).dto : null;
    });
  }

  async markAnswerActed(
    messageId: string,
    orgId: string,
    tx?: Tx,
  ): Promise<void> {
    const oid = oidOf(messageId);
    if (!oid) return;
    await inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        `/* pipeshub:conversation.mark_answer_acted */ UPDATE conversation.chat_messages m
            SET metadata = COALESCE(m.metadata, '{}'::jsonb) || '{"ranAction": "yes"}'::jsonb, updated_at = $3
          WHERE m.org_id = $1 AND m.id = $2::text AND m.removed_at IS NULL`,
        [k.orgId, oid, new Date()],
      );
    });
  }

  async listAnswerClosures(
    orgId: string,
    keys: string[],
  ): Promise<Map<string, AnswerClosureDoc>> {
    const out = new Map<string, AnswerClosureDoc>();
    const wanted = [...new Set(keys)].filter(
      (key) => typeof key === 'string' && key !== '',
    );
    if (!wanted.length) return out;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        id: string;
        session_id: string;
        row_id: string;
        ver: string;
        rev: number;
        payload: Record<string, unknown>;
        size: number;
        digest: string;
        at: Date;
      }>(
        `/* pipeshub:conversation.list_answer_closures */ SELECT c.id, c.session_id, c.row_id, c.ver, c.rev, c.payload, c.size, c.digest, c.at
          FROM conversation.answer_closures c WHERE c.org_id = $1 AND c.id = ANY($2::text[])`,
        [k.orgId, wanted],
      );
      for (const r of rows) {
        const { self, add, chain, folded, spans, pub, shares } = r.payload;
        out.set(r.id, {
          _id: r.id,
          orgId: k.orgId,
          sessionId: r.session_id,
          rowId: r.row_id,
          ver: r.ver,
          rev: r.rev,
          self,
          add,
          chain,
          folded,
          size: r.size,
          spans,
          pub,
          shares,
          digest: r.digest,
          at: r.at,
        });
      }
      return out;
    });
  }

  async saveAnswerClosures(
    orgId: string,
    closures: AnswerClosureDoc[],
  ): Promise<void> {
    // Only a closure of one of the org's chats is kept: it goes with its chat. One without is made again when read.
    // One entry per key (the last): a batch that names a key twice would otherwise fail the whole upsert, as one
    // statement may not update the same row twice.
    const kept = [
      ...new Map(
        closures
          .filter((c) => c.orgId === orgId && c.sessionId && oidOf(c.sessionId))
          .map((c) => [c._id, c] as const),
      ).values(),
    ];
    if (!kept.length) return;
    // A cache: written in a unit of its own, so a failed write never fails the read that made it. A chat that is not
    // there (yet, or any more) keeps none.
    await inUnit(undefined, { write: true, fresh: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        `/* pipeshub:conversation.save_answer_closures */ INSERT INTO conversation.answer_closures
            (org_id, id, session_id, row_id, ver, rev, payload, size, digest, at)
          SELECT $1, c.id, c.session_id, c.row_id, c.ver, c.rev, c.payload, c.size, c.digest, c.at
          FROM jsonb_to_recordset($2::jsonb) AS c(id text, session_id text, row_id text, ver text, rev int, payload jsonb,
            size int, digest text, at timestamptz)
          WHERE EXISTS (SELECT 1 FROM conversation.chat_sessions s WHERE s.org_id = $1 AND s.id = c.session_id)
          ON CONFLICT (org_id, id) DO UPDATE SET session_id = EXCLUDED.session_id, row_id = EXCLUDED.row_id, ver = EXCLUDED.ver,
            rev = EXCLUDED.rev, payload = EXCLUDED.payload, size = EXCLUDED.size, digest = EXCLUDED.digest, at = EXCLUDED.at`,
        [
          k.orgId,
          JSON.stringify(
            kept.map((c) => ({
              id: c._id,
              session_id: oidOf(c.sessionId as string),
              row_id: c.rowId,
              ver: c.ver,
              rev: c.rev,
              payload: {
                self: c.self,
                add: c.add,
                chain: c.chain,
                folded: c.folded,
                spans: c.spans,
                pub: c.pub,
                shares: c.shares,
              },
              size: c.size,
              digest: c.digest,
              at: c.at,
            })),
          ),
        ],
      );
    });
  }

  async listShareMarks(
    orgId: string,
    sessionIds: string[],
  ): Promise<ShareMarkRow[]> {
    const sessions = oidsOf([...new Set(sessionIds)]);
    if (!sessions.length) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      // The predicate is the partial index's (chat_messages_share_marks); removed rows included, as on the other store.
      const { rows } = await k.query<{
        id: string;
        session_id: string;
        label_ver: string | null;
        consent: unknown;
        label_history: Array<{ ver?: unknown; consent?: unknown }>;
      }>(
        `/* pipeshub:conversation.list_share_marks */ SELECT m.id, m.session_id, m.label_ver, m.consent,
            COALESCE((SELECT jsonb_agg(
                (CASE WHEN e ? 'ver' THEN jsonb_build_object('ver', e->'ver') ELSE '{}'::jsonb END)
                || (CASE WHEN e ? 'consent' THEN jsonb_build_object('consent', e->'consent') ELSE '{}'::jsonb END) ORDER BY i)
              FROM jsonb_array_elements(m.label_history) WITH ORDINALITY AS h(e, i)), '[]'::jsonb) AS label_history
          FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = ANY($2::text[])
            AND (jsonb_typeof(m.consent) = 'object' OR m.label_history @? '$[*].consent ? (@.type() == "object")')
          ORDER BY m.session_id, m.seq`,
        [k.orgId, sessions],
      );
      return rows.map((r) => ({
        _id: r.id,
        sessionId: r.session_id,
        ...(r.label_ver !== null && { labelVer: r.label_ver }),
        ...(r.consent !== null && { consent: r.consent }),
        labelHistory: r.label_history,
      }));
    });
  }

  async listMessageLabels(
    orgId: string,
    messageIds: string[],
  ): Promise<Map<string, MessageLabelRow>> {
    const out = new Map<string, MessageLabelRow>();
    const ids = oidsOf([...new Set(messageIds)]);
    if (!ids.length) return out;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<LabelSqlRow>(
        SQL(`/* pipeshub:conversation.list_message_labels */ SELECT @{L}
          FROM conversation.chat_messages m WHERE m.org_id = $1 AND m.id = ANY($2::text[])`),
        [k.orgId, ids],
      );
      for (const r of rows) out.set(r.id, labelRow(r, k.orgId));
      return out;
    });
  }

  async listMessagesOfRuns(
    orgId: string,
    sessionIds: string[],
    runIds: string[],
  ): Promise<MessageLabelRow[]> {
    const sessions = oidsOf([...new Set(sessionIds)]);
    const runs = [...new Set(runIds)].filter(
      (id) => typeof id === 'string' && id !== '',
    );
    if (!sessions.length || !runs.length) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      // The run of a version is in the harness fields of the row (its current one) or in its archived label.
      const { rows } = await k.query<LabelSqlRow>(
        SQL(`/* pipeshub:conversation.list_messages_of_runs */ SELECT @{L}
          FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = ANY($2::text[]) AND m.message_type IN ('bot_response', 'error')
            AND (m.harness->>'runId' = ANY($3::text[])
              OR EXISTS (SELECT 1 FROM jsonb_array_elements(m.label_history) e WHERE e->>'runId' = ANY($3::text[]))
              OR EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(m.parts) = 'array' THEN m.parts ELSE '[]'::jsonb END) p
                WHERE p->>'runId' = ANY($3::text[])))
          ORDER BY m.session_id, m.seq`),
        [k.orgId, sessions, runs],
      );
      return rows.map((r) => labelRow(r, k.orgId));
    });
  }

  async listStepsOfRuns(
    orgId: string,
    sessionId: string,
    runIds: string[],
  ): Promise<RunStepsRow[]> {
    const session = oidOf(sessionId);
    if (!session || runIds.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        run_id: string;
        removed: boolean;
        parts: unknown[] | null;
        sources_read: unknown;
      }>(
        SQL(
          `/* pipeshub:conversation.list_steps_of_runs */ SELECT m.harness->>'runId' AS run_id, m.removed_at IS NOT NULL AS removed,
            @{STEPS} AS parts, m.harness->'sourcesRead' AS sources_read
          FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.message_type IN ('bot_response', 'error')
            AND m.harness->>'runId' = ANY($3::text[])`,
          { STEPS: STEPS_OF_ROW },
        ),
        [k.orgId, session, runIds],
      );
      return rows.map((r) => ({
        runId: r.run_id,
        removed: r.removed,
        ...(r.parts !== null && { parts: r.parts }),
        ...(r.sources_read !== null && { sourcesRead: r.sources_read }),
      }));
    });
  }

  async listLabelledAnswers(
    orgId: string,
    sessionId: string,
    maxSeq: number,
  ): Promise<LabelledAnswerRow[]> {
    const session = oidOf(sessionId);
    if (!session) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        seq: number | string;
        label_ver: string | null;
        label: unknown;
        sources_read: unknown;
        sources_given: unknown;
      }>(
        `/* pipeshub:conversation.list_labelled_answers */ SELECT m.seq, m.label_ver, m.label,
            CASE WHEN m.label IS NOT NULL THEN m.harness->'sourcesRead' END AS sources_read,
            CASE WHEN m.label IS NOT NULL THEN m.harness->'sourcesGiven' END AS sources_given
          FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.message_type IN ('bot_response', 'error')
            AND m.seq <= $3::bigint
          ORDER BY m.seq`,
        [k.orgId, session, maxSeq],
      );
      return rows.map((r) => ({
        seq: Number(r.seq),
        ...(r.label_ver !== null && { labelVer: r.label_ver }),
        ...(r.label !== null && { label: r.label }),
        ...(r.sources_read !== null && { sourcesRead: r.sources_read }),
        ...(r.sources_given !== null && { sourcesGiven: r.sources_given }),
      }));
    });
  }

  async findOpeningMessage(
    sessionId: string,
    orgId: string,
    tx?: Tx,
  ): Promise<OpeningMessageDto | null> {
    const sid = oidOf(sessionId);
    if (!sid) return null;
    return inUnit(tx, { write: false }, async (k) => {
      assertOrg(k, orgId);
      // No message here is a note (the type is not allowed), so the first question is the opening message.
      const { rows } = await k.query<MessageSqlRow>(
        SQL(`/* pipeshub:conversation.find_opening_message */ SELECT @{M} FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.message_type = 'user_query' ORDER BY m.seq LIMIT 1`),
        [k.orgId, sid],
      );
      if (!rows[0]) return null;
      const { content, appliedFilters } = messageDto(rows[0], k.orgId).dto;
      return { content, ...(appliedFilters && { appliedFilters }) };
    });
  }

  async findMessage(
    sessionId: string,
    orgId: string,
    messageId: string,
    tx?: Tx,
    rowFilter?: EditionRowFilter,
  ): Promise<MessageDto | null> {
    refuseRowFilter(rowFilter);
    const sid = oidOf(sessionId);
    const mid = oidOf(messageId);
    if (!sid || !mid) return null;
    return inUnit(tx, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<MessageSqlRow>(
        SQL(`/* pipeshub:conversation.find_message */ SELECT @{M} FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.id = $3::text AND @{LIVE}`),
        [k.orgId, sid, mid],
      );
      return rows[0] ? messageDto(rows[0], k.orgId).dto : null;
    });
  }

  async listMessages(
    sessionId: string,
    q: {
      orgId: string;
      skip?: number;
      limit?: number;
      withCitations?: boolean;
      order?: 'asc' | 'desc';
      withLabels?: boolean;
      withSenders?: boolean;
      afterSeq?: number;
      maxSeq?: number;
      messageTypes?: readonly string[];
      rowFilter?: EditionRowFilter;
    },
    tx?: Tx,
  ): Promise<MessageRow[]> {
    refuseRowFilter(q.rowFilter);
    const {
      skip = 0,
      limit,
      withCitations = false,
      order = 'asc',
      withLabels = false,
      withSenders = false,
      afterSeq,
      maxSeq,
    } = q;
    if (limit !== undefined && limit <= 0) return [];
    const sid = oidOf(sessionId);
    if (!sid) return [];
    return inUnit(tx, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      const text =
        order === 'desc'
          ? '/* pipeshub:conversation.list_messages_desc */ SELECT @{M}@{LABEL} FROM conversation.chat_messages m WHERE m.org_id = $1 AND m.session_id = $2::text AND m.removed_at IS NULL AND ($5::int IS NULL OR m.seq > $5) AND ($6::bigint IS NULL OR m.seq <= $6::bigint) AND ($7::text[] IS NULL OR m.message_type = ANY($7::text[])) ORDER BY m.seq DESC OFFSET $3 LIMIT $4'
          : '/* pipeshub:conversation.list_messages */ SELECT @{M}@{LABEL} FROM conversation.chat_messages m WHERE m.org_id = $1 AND m.session_id = $2::text AND m.removed_at IS NULL AND ($5::int IS NULL OR m.seq > $5) AND ($6::bigint IS NULL OR m.seq <= $6::bigint) AND ($7::text[] IS NULL OR m.message_type = ANY($7::text[])) ORDER BY m.seq OFFSET $3 LIMIT $4';
      const { rows } = await k.query<MessageSqlRow>(
        SQL(text, { LABEL: withLabels ? ', m.label' : '' }),
        [
          k.orgId,
          sid,
          skip,
          limit ?? null,
          afterSeq ?? null,
          maxSeq ?? null,
          q.messageTypes ? [...q.messageTypes] : null,
        ],
      );
      const docs = withCitations
        ? await citationDocs(k, citationIdsOf(rows))
        : undefined;
      return rows.map((r) => messageDto(r, k.orgId, docs, withSenders));
    });
  }

  async listMessagesOfSessions(
    sessionIds: string[],
    q: { orgId: string; withCitations?: boolean; places?: SessionPlaces[] },
  ): Promise<Map<string, MessageRow[]>> {
    const out = new Map<string, MessageRow[]>();
    const ids = oidsOf(sessionIds);
    const { places } = q;
    if (!ids.length || places?.length === 0) return out;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, q.orgId);
      const { rows } = await k.query<MessageSqlRow>(
        SQL(`/* pipeshub:conversation.list_messages_of_sessions */ SELECT @{M} FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = ANY($2::text[]) AND @{LIVE}
            AND ($3::text[] IS NULL OR EXISTS (SELECT 1 FROM unnest($3::text[], $4::bigint[], $5::bigint[]) AS p(session_id, from_seq, to_seq)
              WHERE p.session_id = m.session_id AND m.seq BETWEEN p.from_seq AND p.to_seq)) ORDER BY m.seq`),
        [
          k.orgId,
          ids,
          places?.map((p) => p.sessionId) ?? null,
          places?.map((p) => p.fromSeq) ?? null,
          places?.map((p) => p.toSeq) ?? null,
        ],
      );
      const docs = q.withCitations
        ? await citationDocs(k, citationIdsOf(rows))
        : undefined;
      for (const r of rows) {
        const bucket = out.get(r.session_id) ?? [];
        bucket.push(messageDto(r, k.orgId, docs));
        out.set(r.session_id, bucket);
      }
      return out;
    });
  }

  async countMessages(
    sessionId: string,
    orgId: string,
    opts: { rowFilter?: EditionRowFilter; maxSeq?: number } = {},
  ): Promise<number> {
    refuseRowFilter(opts.rowFilter);
    const sid = oidOf(sessionId);
    if (!sid) return 0;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ n: number }>(
        '/* pipeshub:conversation.count_messages */ SELECT count(*)::int AS n FROM conversation.chat_messages WHERE org_id = $1 AND session_id = $2::text AND removed_at IS NULL AND ($3::bigint IS NULL OR seq <= $3::bigint)',
        [k.orgId, sid, opts.maxSeq ?? null],
      );
      return rows[0]?.n ?? 0;
    });
  }

  async findLatestQuestionBefore(
    sessionId: string,
    orgId: string,
    at: Date,
  ): Promise<string | null> {
    const sid = oidOf(sessionId);
    if (!sid) return null;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        `/* pipeshub:conversation.latest_question_before */ SELECT m.id FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.message_type = 'user_query' AND m.created_at <= $3
          ORDER BY m.created_at DESC, m.seq DESC LIMIT 1`,
        [k.orgId, sid, at],
      );
      return rows[0]?.id ?? null;
    });
  }

  async findAnswers(
    sessionId: string,
    orgId: string,
    questionIds: string[],
  ): Promise<Map<string, string>> {
    const out = new Map<string, string>();
    const sid = oidOf(sessionId);
    const ids = oidsOf(questionIds.slice(0, MAX_ANSWER_LOOKUP));
    if (!sid || ids.length === 0) return out;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ question: string; answer: string }>(
        `/* pipeshub:conversation.find_answers */ SELECT q.id AS question, n.id AS answer FROM conversation.chat_messages q
          CROSS JOIN LATERAL (SELECT a.id, a.message_type FROM conversation.chat_messages a
            WHERE a.org_id = q.org_id AND a.session_id = q.session_id AND a.seq > q.seq
              AND a.message_type IN ('user_query', 'bot_response')
            ORDER BY a.seq LIMIT 1) n
          WHERE q.org_id = $1 AND q.session_id = $2::text AND q.id = ANY($3::text[]) AND q.message_type = 'user_query'
            AND n.message_type = 'bot_response'`,
        [k.orgId, sid, ids],
      );
      for (const r of rows) out.set(r.question, r.answer);
      return out;
    });
  }

  async listAttachmentsAndCitedRecords(
    sessionId: string,
  ): Promise<AttachmentsAndCitedRecords[]> {
    const sid = oidOf(sessionId);
    if (!sid) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      const { rows } = await k.query<MessageSqlRow & { files_put_by: unknown }>(
        SQL(`/* pipeshub:conversation.attachments_and_cited */ SELECT m.id, m.message_type, m.sender_id, m.author_user_id, m.requested_by,
            m.harness->'filesPutBy' AS files_put_by, m.attachments, m.citations FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text ORDER BY m.seq`),
        [k.orgId, sid],
      );
      const docs = await citationDocs(k, citationIdsOf(rows));
      return rows.map((r) => ({
        _id: r.id,
        messageType: r.message_type,
        ...(r.sender_id !== null ? { senderId: r.sender_id } : {}),
        ...(r.author_user_id !== null
          ? { authorUserId: r.author_user_id }
          : {}),
        ...(r.requested_by !== null ? { requestedBy: r.requested_by } : {}),
        ...(r.files_put_by !== null ? { filesPutBy: r.files_put_by } : {}),
        attachments: r.attachments,
        citations: r.citations.map((c) => {
          const d = docs.get(String(c.citationId));
          const md = d?.metadata ?? {};
          return {
            ...c,
            citationId: d
              ? {
                  _id: d._id,
                  metadata: {
                    ...(md.recordId !== undefined
                      ? { recordId: md.recordId }
                      : {}),
                    ...(md.connector !== undefined
                      ? { connector: md.connector }
                      : {}),
                  },
                }
              : null,
          };
        }),
      })) as unknown as AttachmentsAndCitedRecords[];
    });
  }

  // ---- answer shares
  addShareRequest(
    row: AnswerRowRef,
    labelVer: string | undefined,
    request: ShareRequestDto,
    share: AnswerConsentDto | null,
    tx?: Tx,
  ): Promise<boolean> {
    return inUnit(tx, { write: true }, (k) => {
      assertOrg(k, row.orgId);
      return answerShares.addShareRequest(k, row, labelVer, request, share);
    });
  }

  closeShareRequests(
    row: AnswerRowRef,
    asks: {
      ver: string;
      state: ClosedShareRequestState;
      by?: readonly string[];
      notSince?: string | null;
      quiet?: boolean;
    },
    tx?: Tx,
  ): Promise<string[]> {
    return inUnit(tx, { write: true }, (k) => {
      assertOrg(k, row.orgId);
      return answerShares.closeShareRequests(k, row, asks);
    });
  }

  setAnswerConsent(
    row: AnswerRowRef,
    share: NewAnswerShare,
    tx?: Tx,
  ): Promise<string[] | null> {
    return inUnit(tx, { write: true }, (k) => {
      assertOrg(k, row.orgId);
      return answerShares.setAnswerConsent(k, row, share);
    });
  }

  changeAnswerConsent(
    row: AnswerRowRef,
    change: AnswerConsentChange,
    tx?: Tx,
  ): Promise<boolean> {
    return inUnit(tx, { write: true }, (k) => {
      assertOrg(k, row.orgId);
      return answerShares.changeAnswerConsent(k, row, change);
    });
  }

  clearAnswerConsent(
    row: AnswerRowRef,
    onlyBy?: string,
    tx?: Tx,
  ): Promise<EndedAnswerShare | null> {
    return inUnit(tx, { write: true }, (k) => {
      assertOrg(k, row.orgId);
      return answerShares.clearAnswerConsent(k, row, onlyBy);
    });
  }

  clearArchivedConsents(
    row: AnswerRowRef,
    only: { by?: string; ver?: string } = {},
    tx?: Tx,
  ): Promise<AnswerConsentDto[]> {
    return inUnit(tx, { write: true }, (k) => {
      assertOrg(k, row.orgId);
      return answerShares.clearArchivedConsents(k, row, only);
    });
  }

  // ---- citations
  async createCitations(cs: NewCitation[], tx?: Tx): Promise<CitationDto[]> {
    if (!cs.length) return [];
    return inUnit(tx, { write: true }, (k) => insertCitations(k, cs));
  }

  async getCitations(ids: string[], orgId: string): Promise<CitationDto[]> {
    const want = oidsOf(ids);
    if (!want.length) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<CitationSqlRow>(
        SQL(`/* pipeshub:conversation.get_citations */ SELECT @{C} FROM conversation.citations c
          WHERE c.org_id = $1 AND c.id = ANY($2::text[]) ORDER BY c.id`),
        [k.orgId, want],
      );
      return rows.map((r) => citationDto(r, false));
    });
  }

  async deleteCitations(
    ids: string[],
    orgId: string,
    tx?: Tx,
  ): Promise<number> {
    const want = oidsOf(ids);
    if (!want.length) return 0;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const r = await k.query(
        '/* pipeshub:conversation.delete_citations */ DELETE FROM conversation.citations WHERE org_id = $1 AND id = ANY($2::text[])',
        [k.orgId, want],
      );
      await dropVerificationsOf(k, want);
      return r.rowCount ?? 0;
    });
  }

  async citationsAfter(
    orgId: string,
    page: { after?: string; limit: number },
  ): Promise<CitationDto[]> {
    const { after, limit } = page;
    const from = after === undefined ? null : oidOf(after);
    if (!oidOf(orgId) || limit <= 0 || from === undefined) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<CitationSqlRow>(
        SQL(`/* pipeshub:conversation.citations_after */ SELECT @{C} FROM conversation.citations c
          WHERE c.org_id = $1 AND ($2::text IS NULL OR c.id > $2::text) ORDER BY c.id LIMIT $3`),
        [k.orgId, from, limit],
      );
      return rows.map((r) => citationDto(r, false));
    });
  }

  async fillCitationBlocks(
    orgId: string,
    fills: readonly CitationBlockFill[],
  ): Promise<number> {
    const rows = fills.flatMap((f) => {
      const clean = cleanBlockFill(f);
      const id = oidOf(f.citationId);
      return clean && id ? [{ id, ...clean }] : [];
    });
    if (!oidOf(orgId) || rows.length === 0) return 0;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // Only a citation without one: the answer path's own references are never overwritten.
      const r = await k.query(
        `/* pipeshub:conversation.fill_citation_blocks */ UPDATE conversation.citations c
          SET metadata = c.metadata || jsonb_strip_nulls(jsonb_build_object('blockId', f.block_id, 'blockHash', f.block_hash)),
            updated_at = now()
          FROM unnest($2::text[], $3::text[], $4::text[]) AS f(id, block_id, block_hash)
          WHERE c.org_id = $1 AND c.id = f.id AND NOT (c.metadata ? 'blockId')
            AND NOT c.metadata @> '{"recordDeleted": true}'::jsonb AND NOT c.metadata @> '{"sourceKind": "chat"}'::jsonb`,
        [
          k.orgId,
          rows.map((f) => f.id),
          rows.map((f) => f.blockId),
          rows.map((f) => f.blockHash ?? null),
        ],
      );
      return r.rowCount ?? 0;
    });
  }

  async citationIdsInUse(
    orgId: string,
    ids: string[],
    { exceptSession }: { exceptSession?: string } = {},
    tx?: Tx,
  ): Promise<string[]> {
    if (!oidsOf(ids).length) return [];
    return inUnit(tx, { write: false }, (k) => {
      assertOrg(k, orgId);
      return namedCitations(k, ids, exceptSession);
    });
  }

  // ---- the agent harness's fields and sweeps
  async findHarnessSession(
    id: string,
    orgId: string,
    opts: { forUpdate?: boolean } = {},
    tx?: Tx,
  ): Promise<HarnessSessionRow | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(tx, { write: opts.forUpdate === true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<HarnessSqlRow>(
        SQL(
          opts.forUpdate
            ? `/* pipeshub:conversation.harness_session_for_update */ SELECT @{S}, s.harness_version, s.harness_ledger, s.erasure_requested_at, s.memory_on
                FROM conversation.chat_sessions s WHERE s.org_id = $1 AND s.id = $2::text FOR UPDATE OF s`
            : `/* pipeshub:conversation.harness_session */ SELECT @{S}, s.harness_version, s.harness_ledger, s.erasure_requested_at, s.memory_on
                FROM conversation.chat_sessions s WHERE s.org_id = $1 AND s.id = $2::text`,
        ),
        [k.orgId, oid],
      );
      const r = rows[0];
      if (!r) return null;
      return {
        session: sessionDto(r, k.orgId, LEAN_SHAPE),
        sessionType: r.session_type,
        nextSeq: r.next_seq ?? 0,
        ...(r.harness_version !== null
          ? { harnessVersion: r.harness_version }
          : {}),
        ...(r.harness_ledger !== null
          ? { harnessLedger: plainLedger(r.harness_ledger) }
          : {}),
        ...(r.erasure_requested_at !== null
          ? { erasureRequestedAt: Number(r.erasure_requested_at) }
          : {}),
        ...(r.memory_on === false ? { memoryOff: true as const } : {}),
      };
    });
  }

  /**
   * The session row is locked first, so the scope's check and the counters hold to the commit; the citations are saved
   * after it and before the rows that name them.
   */
  async appendDurableRows(
    ref: { sessionId: string; orgId: string },
    rows: DurableRows,
    write: DurableRowsWrite,
    tx: Tx,
  ): Promise<MessageDto[] | null> {
    const row = await this.findHarnessSession(
      ref.sessionId,
      ref.orgId,
      { forUpdate: true },
      tx,
    );
    // A deleted conversation takes no rows, whatever the caller holds (as MongoDB).
    if (row === null || row.session.isDeleted === true) return null;
    if (write.accounted === undefined) {
      if (
        write.scope !== undefined &&
        !durableSessionAdmits(row, write.scope)
      ) {
        return null;
      }
    } else if (write.accounted.lastSeq !== row.nextSeq) {
      // MongoDB refuses the same write on its unique (session, seq) index.
      throw new ConflictError(
        'The conversation changed while its run was being saved. Try again.',
      );
    }
    const known: DurableSessionState = write.accounted ?? {
      lastSeq: row.nextSeq,
      ledger: row.harnessLedger ?? null,
    };
    const messages =
      'build' in rows
        ? rows.build(await this.createCitations(rows.citations, tx))
        : rows;
    const stored =
      messages.length > 0
        ? await this.appendMessages(ref.sessionId, ref.orgId, [...messages], tx)
        : [];
    const ledger = known.ledger
      ? write.ledgerAfter(
          known.ledger,
          known.lastSeq,
          stored as unknown as ReadonlyArray<IMessage & { seq: number }>,
        )
      : null;
    if (write.state !== undefined) {
      const saved = await this.writeRunState(
        ref.sessionId,
        write.state,
        tx,
        MAX_CONVERSATION_ERRORS,
      );
      if (saved === null) {
        throw new NotFoundError('Chat session not found while saving the run');
      }
    }
    if (ledger !== null) {
      await this.setHarnessFields(
        ref.sessionId,
        ref.orgId,
        { harnessLedger: ledger },
        tx,
      );
    }
    return stored;
  }

  async currentPartVersions(
    orgId: string,
    messageIds: readonly string[],
  ): Promise<PartVersionDto[]> {
    const ids = oidsOf([...new Set(messageIds)]);
    if (!oidOf(orgId) || ids.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<
        ConversationStateRow & {
          id: string;
          session_id: string;
          content_rev: number | null;
          content: string | null;
          parts: unknown;
          message_type: string;
          created_at: Date | string | null;
          sender_id: string | null;
          author_user_id: string | null;
          requested_by: string | null;
          foreign_turn: boolean | null;
          copied: boolean | null;
          msg_metadata: Record<string, unknown> | null;
          label: unknown;
          memory_servable: unknown;
          removed: boolean;
        }
      >(
        // The audience through the two share seams (conversation_0017), which an edition that keeps share rows of its own
        // replaces: its people and its teams are then read here as well.
        `/* pipeshub:conversation.current_part_versions */ SELECT m.id, m.session_id, m.content_rev, m.content, m.parts, m.message_type, m.created_at, m.sender_id,
            m.author_user_id, m.requested_by, (m.harness->>'foreignTurn')::boolean AS foreign_turn, (m.harness->>'copied')::boolean AS copied, m.metadata AS msg_metadata,
            m.label, m.harness->'memoryServable' AS memory_servable, m.removed_at IS NOT NULL AS removed,
            s.is_deleted, s.is_temporary, s.memory_on, s.user_id, s.agent_key, s.project_id, s.project_visibility,
            s.is_shared, s.is_archived, s.session_type,
            ARRAY(SELECT w.user_id::text FROM conversation.session_members w
               WHERE w.org_id = s.org_id AND w.session_id = s.id) AS share_users,
            ARRAY(SELECT r->>'teamId' FROM jsonb_array_elements(conversation.share_rows(s.org_id, s.id)) r
               WHERE jsonb_typeof(r->'teamId') = 'string') AS share_teams
          FROM conversation.chat_messages m
          JOIN conversation.chat_sessions s ON s.org_id = m.org_id AND s.id = m.session_id
          WHERE m.org_id = $1 AND m.id = ANY($2::text[])`,
        [k.orgId, ids],
      );
      return rows.map((r) => ({
        messageId: r.id,
        sessionId: r.session_id,
        contentRev: r.content_rev ?? 0,
        content: r.content ?? '',
        messageType: r.message_type,
        ...(r.created_at != null
          ? { createdAt: new Date(r.created_at).getTime() }
          : {}),
        ...(r.sender_id != null ? { senderId: r.sender_id } : {}),
        ...(r.author_user_id != null ? { authorUserId: r.author_user_id } : {}),
        ...(r.requested_by != null ? { requestedBy: r.requested_by } : {}),
        ...(r.foreign_turn === true ? { foreignTurn: true } : {}),
        ...(r.copied === true ? { copied: true } : {}),
        ...(r.msg_metadata != null ? { metadata: r.msg_metadata } : {}),
        ...(r.parts !== null && r.parts !== undefined
          ? { parts: r.parts }
          : {}),
        ...(r.label != null ? { label: r.label } : {}),
        ...(r.memory_servable != null
          ? { memoryServable: r.memory_servable }
          : {}),
        removed: r.removed,
        session: conversationStateOf(r),
      }));
    });
  }

  async threadTextReached(orgId: string, sessionId: string): Promise<boolean> {
    const sid = oidOf(sessionId);
    if (!sid || !oidOf(orgId)) return false;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ reached: boolean }>(
        `/* pipeshub:conversation.thread_text_reached */ SELECT EXISTS (
          SELECT 1 FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.session_id = $2::text AND (
            m.harness->>'carriedThread' = 'true'
            OR (m.message_type = 'user_query' AND m.content ~ $3::text)
            OR EXISTS (SELECT 1 FROM jsonb_array_elements(
                CASE WHEN jsonb_typeof(m.parts) = 'array' THEN m.parts ELSE '[]'::jsonb END) p
              WHERE p->>'type' = 'user_input' AND p->>'content' ~ $3::text))) AS reached`,
        [k.orgId, sid, `^${THREAD_OPENING}`],
      );
      return rows[0]?.reached === true;
    });
  }

  async markAnswerServable(
    orgId: string,
    sessionId: string,
    runId: string,
    question: AnswerQuestionRef,
  ): Promise<boolean> {
    const sid = oidOf(sessionId);
    if (!sid || !oidOf(orgId)) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const changeRev = await takeChangeRevs(k, sid, 1);
      // The revision is the row's own in the same statement: the mark never names other words than it holds.
      const r = await k.query(
        SQL(`/* pipeshub:conversation.mark_answer_servable */ UPDATE conversation.chat_messages m SET
            harness = COALESCE(m.harness, '{}'::jsonb) || jsonb_build_object('memoryServable', jsonb_build_object(
              'v', 1, 'contentRev', COALESCE(m.content_rev, 0), 'question', $4::jsonb)),
            change_rev = $5
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.harness->>'runId' = $3::text
            AND m.message_type = 'bot_response' AND @{LIVE}`),
        [
          k.orgId,
          sid,
          runId,
          JSON.stringify({
            messageId: question.messageId,
            contentRev: question.contentRev,
          }),
          changeRev,
        ],
      );
      return (r.rowCount ?? 0) === 1;
    });
  }

  async currentSessionStates(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<SessionStateDto[]> {
    const ids = oidsOf([...new Set(sessionIds)]);
    if (oidOf(orgId) === undefined || ids.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<
        ConversationStateRow & { id: string; rev: string | number | null }
      >(
        // The audience through the same two share seams as `currentPartVersions`.
        `/* pipeshub:conversation.current_session_states */ SELECT s.id, s.rev,
            s.is_deleted, s.is_temporary, s.memory_on, s.user_id, s.agent_key, s.project_id, s.project_visibility,
            s.is_shared, s.is_archived, s.session_type,
            ARRAY(SELECT w.user_id::text FROM conversation.session_members w
               WHERE w.org_id = s.org_id AND w.session_id = s.id) AS share_users,
            ARRAY(SELECT r->>'teamId' FROM jsonb_array_elements(conversation.share_rows(s.org_id, s.id)) r
               WHERE jsonb_typeof(r->'teamId') = 'string') AS share_teams
          FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.id = ANY($2::text[])`,
        [k.orgId, ids],
      );
      return rows.map((r) => ({
        sessionId: r.id,
        ...conversationStateOf(r),
        projectVisibility:
          r.project_id === null
            ? null
            : r.project_visibility === 'project'
              ? 'project'
              : 'private',
        rev: Number(r.rev ?? 0),
        sessionType:
          r.session_type === 'chat' || r.session_type === 'agent'
            ? r.session_type
            : null,
      }));
    });
  }

  async setMemoryOn(
    id: string,
    actor: SessionActor,
    on: boolean,
    tx?: Tx,
  ): Promise<boolean> {
    const [oid, user] = [oidOf(id), oidOf(actor.userId)];
    if (!oid || !user || !oidOf(actor.orgId)) return false;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, actor.orgId);
      const { rows } = await k.query<{ memory_on: boolean | null }>(
        `/* pipeshub:conversation.memory_switch_read */ SELECT s.memory_on FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.id = $2::text AND s.user_id = $3::text AND NOT s.is_deleted FOR UPDATE`,
        [k.orgId, oid, user],
      );
      const row = rows[0];
      if (!row) return false;
      if ((row.memory_on !== false) === on) return true;
      await k.query(
        `/* pipeshub:conversation.memory_switch */ UPDATE conversation.chat_sessions s SET memory_on = $3
          WHERE s.org_id = $1 AND s.id = $2::text`,
        [k.orgId, oid, on ? null : false],
      );
      await this.sessionsChanged(k, 'session.memory', [oid]);
      return true;
    });
  }

  async setHarnessFields(
    id: string,
    orgId: string,
    patch: HarnessSessionPatch,
    tx?: Tx,
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (!oid) return false;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const r = await k.query(
        `/* pipeshub:conversation.set_harness_fields */ UPDATE conversation.chat_sessions s SET
            harness_version = COALESCE($3, s.harness_version),
            harness_ledger = COALESCE($4::jsonb, s.harness_ledger),
            erasure_requested_at = COALESCE($5::bigint, s.erasure_requested_at),
            status = COALESCE($6, s.status),
            last_activity_at = COALESCE($7::timestamptz, s.last_activity_at),
            active_run_id = CASE WHEN $3::text IS NULL THEN s.active_run_id END, -- bound: a harness run takes the chat
            updated_at = $8
          WHERE s.org_id = $1 AND s.id = $2::text`,
        [
          k.orgId,
          oid,
          patch.harnessVersion ?? null,
          patch.harnessLedger
            ? JSON.stringify(plainLedger(patch.harnessLedger))
            : null,
          patch.erasureRequestedAt ?? null,
          patch.status ?? null,
          patch.lastActivityAt !== undefined
            ? new Date(patch.lastActivityAt)
            : null,
          new Date(),
        ],
      );
      return (r.rowCount ?? 0) === 1;
    });
  }

  async markHarnessSeen(
    id: string,
    orgId: string,
    userId: string,
    at: number,
    tx?: Tx,
  ): Promise<number | null> {
    const oid = oidOf(id);
    if (!oid) return null;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // The mark is the person's, not a change to the conversation: `updated_at` (the list's order) stays.
      const { rows } = await k.query<{ seen: number | string | null }>(
        `/* pipeshub:conversation.mark_harness_seen */ UPDATE conversation.chat_sessions s SET
            harness_seen = jsonb_set(
              COALESCE(s.harness_seen, '{}'::jsonb),
              ARRAY[$3::text],
              to_jsonb(GREATEST(COALESCE((s.harness_seen->>$3::text)::double precision, $4::double precision), $4::double precision))
            )
          WHERE s.org_id = $1 AND s.id = $2::text
          RETURNING (s.harness_seen->>$3::text)::double precision AS seen`,
        [k.orgId, oid, userId, at],
      );
      const row = rows[0];
      return row === undefined || row.seen === null ? null : Number(row.seen);
    });
  }

  async harnessSeenMarks(
    orgId: string,
    userId: string,
    ids: readonly string[],
  ): Promise<Map<string, number>> {
    const valid = ids.flatMap((id) => {
      const oid = oidOf(id);
      return oid === undefined ? [] : [oid];
    });
    if (valid.length === 0) return new Map();
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string; seen: number | string }>(
        `/* pipeshub:conversation.harness_seen_marks */ SELECT s.id, (s.harness_seen->>$3::text)::double precision AS seen
          FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.id = ANY($2::text[]) AND s.harness_seen ? $3::text`,
        [k.orgId, valid, userId],
      );
      return new Map(rows.map((row) => [row.id, Number(row.seen)]));
    });
  }

  async listIdleSessions(
    orgId: string,
    before: number,
    limit: number,
  ): Promise<string[]> {
    if (!oidOf(orgId) || limit <= 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        `/* pipeshub:conversation.idle_sessions */ SELECT s.id FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND NOT s.is_deleted AND s.last_activity_at < $2 ORDER BY s.last_activity_at, s.id LIMIT $3`,
        [k.orgId, new Date(before), limit],
      );
      return rows.map((r) => r.id);
    });
  }

  async expireIdleSession(
    orgId: string,
    id: string,
    before: number,
    at: number,
    tx?: Tx,
  ): Promise<boolean> {
    const oid = oidOf(id);
    if (!oid || !oidOf(orgId)) return false;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const r = await k.query(
        `/* pipeshub:conversation.expire_idle_session */ UPDATE conversation.chat_sessions s SET is_deleted = true, erasure_requested_at = $4,
            updated_at = $5
          WHERE s.org_id = $1 AND s.id = $2::text AND NOT s.is_deleted AND s.last_activity_at < $3`,
        [k.orgId, oid, new Date(before), at, new Date()],
      );
      if ((r.rowCount ?? 0) !== 1) return false;
      await this.sessionsChanged(k, 'session.deleted', [oid]);
      return true;
    });
  }

  async listErasureRequests(
    after: { requestedAt: number; sessionId: string } | null,
    limit: number,
  ): Promise<ErasureRequestDto[]> {
    if (limit <= 0) return [];
    const afterId = after !== null ? (oidOf(after.sessionId) ?? null) : null;
    return jobsReadAcrossOrgs('conversation-erasure-requests', async (k) => {
      const { rows } = await k.query<{
        org_id: string;
        id: string;
        erasure_requested_at: string;
        deleted_by: string | null;
      }>(
        `/* pipeshub:conversation.erasure_requests */ SELECT s.org_id, s.id, s.erasure_requested_at, s.deleted_by
          FROM conversation.chat_sessions s
          WHERE s.erasure_requested_at IS NOT NULL AND s.is_deleted
            AND ($1::bigint IS NULL OR (s.erasure_requested_at, s.id) > ($1::bigint, $2::text))
          ORDER BY s.erasure_requested_at, s.id LIMIT $3`,
        [
          afterId !== null ? (after?.requestedAt ?? null) : null,
          afterId,
          limit,
        ],
      );
      return rows.map((r) => ({
        orgId: r.org_id,
        sessionId: r.id,
        requestedAt: Number(r.erasure_requested_at),
        ...(r.deleted_by !== null ? { deletedBy: r.deleted_by } : {}),
      }));
    });
  }

  async listDeletedSessions(
    after: string | null,
    limit: number,
    orgId: string | null,
  ): Promise<SessionDeletionDto[]> {
    if (limit <= 0 || (orgId !== null && !oidOf(orgId))) return [];
    const afterId = after !== null ? (oidOf(after) ?? null) : null;
    return jobsReadAcrossOrgs('conversation-backfill', async (k) => {
      const { rows } = await k.query<DeletionSqlRow>(
        fill(DELETION_STATES, {
          WHERE:
            's.is_deleted AND ($1::text IS NULL OR s.org_id = $1) AND ($2::text IS NULL OR s.id > $2::text)',
          TAIL: 'LIMIT $3',
        }),
        [orgId, afterId, limit],
      );
      return rows.map(deletionDto);
    });
  }

  async sessionDeletionStates(
    orgId: string,
    ids: readonly string[],
  ): Promise<SessionDeletionDto[]> {
    const want = oidsOf(ids);
    if (!oidOf(orgId) || !want.length) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<DeletionSqlRow>(
        fill(DELETION_STATES, {
          WHERE: 's.org_id = $1 AND s.id = ANY($2::text[])',
          TAIL: '',
        }),
        [k.orgId, want],
      );
      return rows.map(deletionDto);
    });
  }

  async listUserSessionsAfter(
    orgId: string,
    userId: string,
    after: string | null,
    limit: number,
  ): Promise<UserSessionDto[]> {
    const user = oidOf(userId);
    const afterId = after !== null ? oidOf(after) : null;
    if (!oidOf(orgId) || !user || afterId === undefined || limit <= 0)
      return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        id: string;
        session_type: 'chat' | 'agent';
        title: string | null;
        agent_key: string | null;
        created_at: Date;
        updated_at: Date;
      }>(
        `/* pipeshub:conversation.user_sessions_after */ SELECT s.id, s.session_type, s.title, s.agent_key, s.created_at, s.updated_at
          FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.user_id = $2::text AND NOT s.is_deleted AND ($3::text IS NULL OR s.id > $3::text)
          ORDER BY s.id LIMIT $4`,
        [k.orgId, user, afterId, limit],
      );
      return rows.map((r) => ({
        _id: r.id,
        sessionType: r.session_type,
        ...(r.title !== null ? { title: r.title } : {}),
        ...(r.agent_key !== null ? { agentKey: r.agent_key } : {}),
        createdAt: r.created_at,
        updatedAt: r.updated_at,
      }));
    });
  }

  async markAttachmentsRemoved(
    orgId: string,
    exceptSessionId: string,
    recordIds: readonly string[],
  ): Promise<number> {
    const except = oidOf(exceptSessionId);
    if (!oidOf(orgId) || !except || recordIds.length === 0) return 0;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const marked = new Set<string>();
      // One statement per record keeps each on the attachments index (a containment test per value).
      for (const recordId of new Set(recordIds)) {
        const { rows } = await k.query<{ id: string }>(
          `/* pipeshub:conversation.mark_attachments_removed */ UPDATE conversation.chat_messages m SET
              attachments = (SELECT jsonb_agg(CASE WHEN a->>'recordId' = $3 THEN a || '{"removed": true}'::jsonb ELSE a END ORDER BY i)
                FROM jsonb_array_elements(m.attachments) WITH ORDINALITY AS e(a, i)),
              updated_at = $4
            WHERE m.org_id = $1 AND m.session_id <> $2::text AND m.attachments <> '[]'::jsonb
              AND m.attachments @> jsonb_build_array(jsonb_build_object('recordId', $3::text))
              AND NOT m.attachments @> jsonb_build_array(jsonb_build_object('recordId', $3::text, 'removed', true))
            RETURNING m.id`,
          [k.orgId, except, recordId, new Date()],
        );
        for (const r of rows) marked.add(r.id);
      }
      return marked.size;
    });
  }

  async requestRedaction(
    orgId: string,
    recordIds: readonly string[],
    request: string,
    opts: { ifAbsent?: boolean } = {},
  ): Promise<void> {
    const ids = redactableRecordIds(recordIds);
    if (!oidOf(orgId) || ids.length === 0) return;
    // A new request makes the record unfinished until the caller's every step ran again (`finishRedaction`);
    // `ifAbsent` records only a record nobody requested, leaving a stored request (maybe a later caller's) alone.
    await inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        `/* pipeshub:conversation.mark_redacted_records */ INSERT INTO conversation.redacted_records (org_id, id, record_id, at, request)
          SELECT $1, $1 || '/' || r, r, now(), $3 FROM unnest($2::text[]) AS r
          ON CONFLICT (org_id, id) DO UPDATE SET version = NULL, done_at = NULL, request = excluded.request
          WHERE NOT $4::boolean`,
        [k.orgId, ids, request, opts.ifAbsent === true],
      );
    });
  }

  async reopenRedactions(
    orgId: string,
    recordIds: readonly string[],
    request: string,
  ): Promise<string[]> {
    const ids = redactableRecordIds(recordIds);
    if (!oidOf(orgId) || ids.length === 0) return [];
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // An update alone: a request taken back before it is not there to update, and one it updated first no longer
      // carries the request `withdrawRedactions` was given.
      const { rows } = await k.query<{ record_id: string }>(
        `/* pipeshub:conversation.reopen_redactions */ UPDATE conversation.redacted_records r
          SET version = NULL, done_at = NULL, request = $3
          WHERE r.org_id = $1 AND r.id = ANY($2::text[]) RETURNING r.record_id`,
        [k.orgId, ids.map((id) => `${k.orgId}/${id}`), request],
      );
      const reopened = new Set(rows.map((r) => r.record_id));
      return ids.filter((id) => reopened.has(id));
    });
  }

  async redactRecordText(
    orgId: string,
    recordIds: readonly string[],
    opts: {
      beforeMarking?: () => Promise<void>;
      request?: string;
      stillRequested?: boolean;
    } = {},
  ): Promise<RecordRedactionDto> {
    const ids = opts.stillRequested
      ? await this.listRedactedRecordIds(orgId, recordIds)
      : redactableRecordIds(recordIds);
    if (!oidOf(orgId) || ids.length === 0) return { citations: 0, messages: 0 };
    // Committed before the rows are read: a sweep of an org whose graph is empty redacts again only these records, and a
    // copy committed after this (a fork or Compare branch) finds them requested (`redactMarkedCitationRows`).
    // A caller's own request was recorded before its other steps: a later request since then stays the one to finish.
    if (!opts.stillRequested)
      await this.requestRedaction(orgId, ids, opts.request ?? randomUUID(), {
        ifAbsent: opts.request !== undefined,
      });
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const done: RecordRedactionDto = { citations: 0, messages: 0 };
      // Every citation of the records, redacted ones too: a call that stopped after them must still find their rows.
      const citations = (
        await k.query<{ id: string; metadata: unknown }>(
          `/* pipeshub:conversation.redact_cited */ SELECT c.id, c.metadata FROM conversation.citations c
            WHERE c.org_id = $1 AND c.record_id = ANY($2::text[]) ORDER BY c.id`,
          [k.orgId, ids],
        )
      ).rows;
      const cited = citations.map((r) => r.id);
      const sessions = new Set<string>();
      const gone = new Set<string>(ids);
      const citing = new Set(cited);
      const goneRecords = goneRecordsOf(
        gone,
        citations.map((c) => ({
          id: c.id,
          metadata: c.metadata,
        })),
      );
      const now = new Date();
      const approvals: SettledApproval[] = [];
      // The rows that cite or read the records, and the rows beside a citing row that cannot say what they read.
      const rowPass = async (): Promise<void> => {
        const rowIds = new Set<string>();
        for (let i = 0; i < cited.length; i += REDACT_PAGE) {
          const { rows } = await k.query<{ id: string; session_id: string }>(
            `/* pipeshub:conversation.redact_citing_rows */ SELECT DISTINCT m.id, m.session_id
              FROM unnest($2::text[]) AS x(id) JOIN conversation.chat_messages m
                ON m.org_id = $1 AND m.citations <> '[]'::jsonb
               AND m.citations @> jsonb_build_array(jsonb_build_object('citationId', x.id))`,
            [k.orgId, cited.slice(i, i + REDACT_PAGE)],
          );
          for (const r of rows) {
            rowIds.add(r.id);
            sessions.add(r.session_id);
          }
        }
        const readers = await k.query<{ id: string }>(
          `/* pipeshub:conversation.redact_reading_rows */ SELECT DISTINCT m.id
            FROM unnest($2::text[]) AS x(id) JOIN conversation.chat_messages m
              ON m.org_id = $1 AND m.harness ? 'sourcesRead'
             AND (m.harness->'sourcesRead'->'recordIds') @> jsonb_build_array(x.id)`,
          [k.orgId, ids],
        );
        for (const r of readers.rows) rowIds.add(r.id);
        const sessionIds = [...sessions];
        for (let i = 0; i < sessionIds.length; i += REDACT_PAGE) {
          // A row from before `sourcesRead` cannot say what its tools read; one beside a row citing the record may hold it.
          const { rows } = await k.query<{ id: string }>(
            `/* pipeshub:conversation.redact_unknown_rows */ SELECT m.id FROM conversation.chat_messages m
              WHERE m.org_id = $1 AND m.session_id = ANY($2::text[])
                AND (m.parts <> '[]'::jsonb OR m.reasoning <> '[]'::jsonb OR m.follow_up_questions <> '[]'::jsonb
                  OR m.reference_data <> '[]'::jsonb)
                AND (m.harness IS NULL OR NOT m.harness ? 'sourcesRead')`,
            [k.orgId, sessionIds.slice(i, i + REDACT_PAGE)],
          );
          for (const r of rows) rowIds.add(r.id);
        }
        const rowList = [...rowIds];
        // The runs and questions of the answers that named the records: their cards showed what those runs read.
        const runs = new Map<
          string,
          { runIds: Set<string>; asks: Set<string> }
        >();
        for (let i = 0; i < rowList.length; i += REDACT_PAGE) {
          const { rows } = await k.query<{
            id: string;
            session_id: string;
            message_type: string;
            content: string | null;
            parts: unknown;
            reasoning: unknown;
            follow_up_questions: unknown;
            reference_data: unknown;
            citations: unknown;
            sources_read: unknown;
            sources_given: unknown;
            has_sources_read: boolean;
            source_removed: unknown;
            not_found: unknown;
            limits: unknown;
            label_ver: string | null;
            provenance: unknown;
            run_id: string | null;
            in_reply_to: string | null;
          }>(
            // Locked to the end of the unit: a regenerate waits, and is never overwritten with the old answer's text.
            `/* pipeshub:conversation.redact_row_parts */ SELECT m.id, m.session_id, m.message_type, m.content, m.parts,
                m.reasoning, m.follow_up_questions, m.reference_data, m.citations,
                m.harness->'sourcesRead' AS sources_read, m.harness->'sourcesGiven' AS sources_given,
                coalesce(m.harness ? 'sourcesRead', false) AS has_sources_read,
                m.harness->'sourceRemoved' AS source_removed, m.harness->'notFound' AS not_found, m.harness->'limits' AS limits, m.label_ver, m.provenance, m.harness->>'runId' AS run_id, m.in_reply_to
              FROM conversation.chat_messages m
              WHERE m.org_id = $1 AND m.id = ANY($2::text[]) ORDER BY m.session_id, m.seq FOR UPDATE`,
            [k.orgId, rowList.slice(i, i + REDACT_PAGE)],
          );
          for (const r of rows) {
            // The rules that found the row, judged again on the locked row: a regenerate that committed before the lock
            // may have replaced its answer with one that reads another record only.
            const reads = readsDeleted(
              { sourcesRead: r.sources_read, sourcesGiven: r.sources_given },
              gone,
            );
            const cites =
              Array.isArray(r.citations) &&
              r.citations.some((c: { citationId?: unknown } | null) =>
                citing.has(String(c?.citationId)),
              );
            const legacySibling =
              !r.has_sources_read && sessions.has(r.session_id);
            if (!reads && !cites && !legacySibling) continue;
            const at = runs.get(r.session_id) ?? {
              runIds: new Set<string>(),
              asks: new Set<string>(),
            };
            if (r.run_id) at.runIds.add(r.run_id);
            if (r.in_reply_to) at.asks.add(r.in_reply_to);
            runs.set(r.session_id, at);
            const change = rowWithoutRecords(
              {
                messageType: r.message_type,
                content: r.content ?? undefined,
                parts: r.parts,
                reasoning: r.reasoning,
                followUpQuestions: r.follow_up_questions,
                referenceData: r.reference_data,
                citations: r.citations,
                ...(r.has_sources_read && {
                  sourcesRead: r.sources_read,
                }),
                sourceRemoved: r.source_removed ?? undefined,
                notFound: r.not_found ?? undefined,
                limits: r.limits ?? undefined,
                labelVer: r.label_ver ?? undefined,
                provenance: r.provenance ?? undefined,
              },
              goneRecords,
              reads,
            );
            // The approvals a redaction expired on it, this one or an earlier one, for the caller to refuse in their
            // own stores.
            approvals.push(
              ...redactionExpiredApprovals(change?.parts ?? r.parts),
            );
            if (change === null) continue;
            const json = (key: keyof typeof change): string | null =>
              key in change ? JSON.stringify(change[key]) : null;
            await k.query(
              `/* pipeshub:conversation.redact_row_write */ UPDATE conversation.chat_messages
                SET content = coalesce($3, content), parts = coalesce($4::jsonb, parts),
                  reasoning = coalesce($5::jsonb, reasoning), follow_up_questions = coalesce($6::jsonb, follow_up_questions),
                  reference_data = coalesce($7::jsonb, reference_data), provenance = coalesce($8::jsonb, provenance),
                  citations = coalesce($11::jsonb, citations),
                  harness = (CASE WHEN $9::jsonb IS NULL THEN harness
                    ELSE coalesce(harness, '{}'::jsonb) || jsonb_build_object('sourceRemoved', $9::jsonb) END) - $12::text[],
                  updated_at = $10,
                  content_rev = CASE WHEN $3::text IS NOT NULL OR $4::jsonb IS NOT NULL
                    THEN COALESCE(content_rev, 0) + 1 ELSE content_rev END
                WHERE org_id = $1 AND id = $2`,
              [
                k.orgId,
                r.id,
                'content' in change ? (change.content as string) : null,
                json('parts'),
                json('reasoning'),
                json('followUpQuestions'),
                json('referenceData'),
                json('provenance'),
                json('sourceRemoved'),
                now,
                json('citations'),
                NOTE_KEYS.filter((key) => change[key] === null),
              ],
            );
            await this.rewritten(k, [
              { sessionId: r.session_id, messageId: r.id },
            ]);
            done.messages += 1;
          }
        }
        // The cards of those runs lose their results; a card that names no run or question, when its result names one of
        // the records.
        const runSessions = [...runs.keys()];
        for (let i = 0; i < runSessions.length; i += REDACT_PAGE) {
          const { rows } = await k.query<{
            id: string;
            session_id: string;
            tools: unknown;
            run_id: string | null;
            in_reply_to: string | null;
          }>(
            `/* pipeshub:conversation.redact_card_rows */ SELECT m.id, m.session_id, m.tools, m.harness->>'runId' AS run_id, m.in_reply_to
              FROM conversation.chat_messages m
              WHERE m.org_id = $1 AND m.session_id = ANY($2::text[]) AND m.message_type = 'tool_call'
                AND jsonb_path_exists(m.tools, '$[*].toolResult')
              FOR UPDATE`,
            [k.orgId, runSessions.slice(i, i + REDACT_PAGE)],
          );
          for (const card of rows) {
            const at = runs.get(card.session_id);
            const linked =
              (card.run_id !== null && at?.runIds.has(card.run_id) === true) ||
              (card.in_reply_to !== null &&
                at?.asks.has(card.in_reply_to) === true);
            if (
              !linked &&
              !(
                card.run_id === null &&
                card.in_reply_to === null &&
                mentionsAny(card.tools, gone)
              )
            )
              continue;
            const tools = toolsWithoutResults(card.tools);
            if (tools === null) continue;
            await k.query(
              `/* pipeshub:conversation.redact_card_write */ UPDATE conversation.chat_messages
                SET tools = $3::jsonb, updated_at = $4 WHERE org_id = $1 AND id = $2`,
              [k.orgId, card.id, JSON.stringify(tools), now],
            );
            await this.rewritten(k, [
              { sessionId: card.session_id, messageId: card.id },
            ]);
            done.messages += 1;
          }
        }
      };
      await rowPass();
      // The caller's other stores of the text (saved searches) before the citations are marked, so a failure there
      // leaves them unredacted for the sweep.
      await opts.beforeMarking?.();
      // Again: a copy that shares the citations (a Compare branch) committed after the pass above, from rows read before
      // it, is found by the citations it links. One committed later finds the records requested and redacts them again
      // (`redactMarkedCitationRows`).
      await rowPass();
      // The citations last: an unredacted one is how a later pass finds what a stopped call left.
      for (let i = 0; i < cited.length; i += REDACT_PAGE) {
        const { rows } = await k.query<{ id: string; metadata: unknown }>(
          `/* pipeshub:conversation.redact_citations_read */ SELECT c.id, c.metadata FROM conversation.citations c
            WHERE c.org_id = $1 AND c.id = ANY($2::text[]) AND NOT c.metadata @> '{"recordDeleted": true}'::jsonb`,
          [k.orgId, cited.slice(i, i + REDACT_PAGE)],
        );
        for (const r of rows) {
          const written = await k.query(
            `/* pipeshub:conversation.redact_citation_write */ UPDATE conversation.citations
              SET content = '', record_name = NULL, metadata = $3::jsonb, updated_at = $4 WHERE org_id = $1 AND id = $2`,
            [
              k.orgId,
              r.id,
              JSON.stringify(redactedCitationMetadata(r.metadata)),
              now,
            ],
          );
          // A citation removed since the read above was not changed.
          done.citations += written.rowCount ?? 0;
        }
      }
      if (approvals.length > 0) done.approvals = uniqueApprovals(approvals);
      return done;
    });
  }

  async listCitedRecordIds(
    orgId: string,
    after: string | null,
    limit: number,
    among?: readonly string[],
  ): Promise<{ recordIds: string[]; next: string | null }> {
    if (!oidOf(orgId) || limit <= 0) return { recordIds: [], next: null };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        record_id: string;
        citation_type: string;
        metadata: unknown;
      }>(
        `/* pipeshub:conversation.cited_records */ SELECT c.record_id, c.citation_type, c.metadata
          FROM conversation.citations c
          WHERE c.org_id = $1 AND ($2::text IS NULL OR c.record_id > $2::text)
            AND NOT c.metadata @> '{"recordDeleted": true}'::jsonb
            AND NOT c.metadata @> '{"sourceKind": "chat"}'::jsonb
            AND ($4::text[] IS NULL OR c.record_id = ANY($4::text[]))
          ORDER BY c.record_id LIMIT $3`,
        [
          k.orgId,
          after,
          limit,
          among === undefined ? null : redactableRecordIds(among),
        ],
      );
      const recordIds = [
        ...new Set(
          rows.flatMap((r) =>
            namesGraphRecord(r.citation_type, r.metadata) ? [r.record_id] : [],
          ),
        ),
      ];
      const last = rows[rows.length - 1]?.record_id;
      return {
        recordIds,
        next: rows.length === limit && last !== undefined ? last : null,
      };
    });
  }

  async listReadRecordIds(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<{ recordIds: string[]; next: string | null }> {
    if (!oidOf(orgId) || limit <= 0) return { recordIds: [], next: null };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string; ids: unknown }>(
        `/* pipeshub:conversation.read_records */ SELECT m.id, m.harness->'sourcesRead'->'recordIds' AS ids
          FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.harness ? 'sourcesRead' AND ($2::text IS NULL OR m.id > $2::text)
          ORDER BY m.id LIMIT $3`,
        [k.orgId, after, limit],
      );
      const last = rows[rows.length - 1];
      return {
        recordIds: readRecordIds(rows.map((r) => r.ids)),
        next: rows.length === limit && last !== undefined ? last.id : null,
      };
    });
  }

  rowsNamingRecords(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ rowIds: string[]; sessionIds: string[] }> {
    if (recordIds.length === 0)
      return Promise.resolve({ rowIds: [], sessionIds: [] });
    return orgOrJobsUnit(
      undefined,
      orgId,
      ROWS_NAMING_REASON,
      { write: false },
      async (k) => {
        // Every citation of the records, redacted ones too, as the redaction finds its rows.
        const cited = (
          await k.query<{ id: string }>(
            `/* pipeshub:conversation.rows_naming_records_cited */ SELECT c.id FROM conversation.citations c
            WHERE c.org_id = $1 AND c.record_id = ANY($2::text[])`,
            [orgId, [...recordIds]],
          )
        ).rows.map((r) => r.id);
        const rows = new Set<string>();
        const citing = new Set<string>();
        for (const page of redactPages(cited)) {
          const { rows: found } = await k.query<{
            id: string;
            session_id: string;
          }>(
            `/* pipeshub:conversation.rows_naming_records_citing */ SELECT DISTINCT m.id, m.session_id
            FROM unnest($2::text[]) AS x(id) JOIN conversation.chat_messages m
              ON m.org_id = $1 AND m.citations <> '[]'::jsonb
             AND m.citations @> jsonb_build_array(jsonb_build_object('citationId', x.id))`,
            [orgId, page],
          );
          for (const r of found) {
            rows.add(r.id);
            citing.add(r.session_id);
          }
        }
        const sessions = new Set(citing);
        // Each row once, however many of the records it names: its lists can be long.
        const { rows: readers } = await k.query<{
          id: string;
          session_id: string;
          sources_read: unknown;
          sources_given: unknown;
        }>(
          `/* pipeshub:conversation.rows_naming_records_reading */ SELECT m.id, m.session_id,
            m.harness->'sourcesRead' AS sources_read, m.harness->'sourcesGiven' AS sources_given
          FROM conversation.chat_messages m
          WHERE m.org_id = $1 AND m.id IN (
            SELECT r.id FROM unnest($2::text[]) AS x(id) JOIN conversation.chat_messages r
              ON r.org_id = $1 AND r.harness ? 'sourcesRead'
             AND (r.harness->'sourcesRead'->'recordIds') @> jsonb_build_array(x.id))`,
          [orgId, [...recordIds]],
        );
        const gone = new Set(recordIds);
        for (const r of readers) {
          if (
            !readsDeleted(
              { sourcesRead: r.sources_read, sourcesGiven: r.sources_given },
              gone,
            )
          )
            continue;
          rows.add(r.id);
          sessions.add(r.session_id);
        }
        // A row from before `sourcesRead` cannot say what its tools read; one beside a row citing the record may hold it.
        // The conversation pass runs first and may have emptied its references, so a row it marked counts too.
        for (const page of redactPages([...citing])) {
          const { rows: unknown } = await k.query<{ id: string }>(
            `/* pipeshub:conversation.rows_naming_records_unknown */ SELECT m.id FROM conversation.chat_messages m
            WHERE m.org_id = $1 AND m.session_id = ANY($2::text[])
              AND (m.parts <> '[]'::jsonb OR m.reference_data <> '[]'::jsonb OR coalesce(m.harness ? 'sourceRemoved', false))
              AND (m.harness IS NULL OR NOT m.harness ? 'sourcesRead')`,
            [orgId, page],
          );
          for (const r of unknown) rows.add(r.id);
        }
        return { rowIds: [...rows], sessionIds: [...sessions] };
      },
    );
  }

  async listRedactedRecordIds(
    orgId: string,
    recordIds: readonly string[],
    opts: { finished?: boolean } = {},
  ): Promise<string[]> {
    const ids = redactableRecordIds(recordIds);
    if (!oidOf(orgId) || ids.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ record_id: string }>(
        `/* pipeshub:conversation.redacted_records */ SELECT r.record_id FROM conversation.redacted_records r
          WHERE r.org_id = $1 AND r.id = ANY($2::text[]) AND (NOT $3::boolean OR r.version >= $4)`,
        [
          k.orgId,
          ids.map((id) => `${k.orgId}/${id}`),
          opts.finished === true,
          CURRENT_REDACTION_VERSION,
        ],
      );
      const redacted = new Set(rows.map((r) => r.record_id));
      return ids.filter((id) => redacted.has(id));
    });
  }

  async listRedactionRequests(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<RedactionRequestRef[]> {
    const ids = redactableRecordIds(recordIds);
    if (!oidOf(orgId) || ids.length === 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        record_id: string;
        request: string | null;
      }>(
        `/* pipeshub:conversation.redaction_requests */ SELECT r.record_id, r.request FROM conversation.redacted_records r
          WHERE r.org_id = $1 AND r.id = ANY($2::text[])`,
        [k.orgId, ids.map((id) => `${k.orgId}/${id}`)],
      );
      const requests = new Map(rows.map((r) => [r.record_id, r.request]));
      return ids.flatMap((recordId) => {
        const request = requests.get(recordId);
        return request === undefined ? [] : [{ recordId, request }];
      });
    });
  }

  async withdrawRedactions(
    orgId: string,
    requests: readonly RedactionRequestRef[],
  ): Promise<number> {
    if (!oidOf(orgId) || requests.length === 0) return 0;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rowCount } = await k.query(
        `/* pipeshub:conversation.withdraw_redactions */ DELETE FROM conversation.redacted_records r
          USING unnest($2::text[], $3::text[]) AS w(id, request)
          WHERE r.org_id = $1 AND r.id = w.id AND r.request IS NOT DISTINCT FROM w.request`,
        [
          k.orgId,
          requests.map((w) => `${k.orgId}/${w.recordId}`),
          requests.map((w) => w.request),
        ],
      );
      return rowCount ?? 0;
    });
  }

  async finishRedaction(
    orgId: string,
    recordIds: readonly string[],
    request?: string,
  ): Promise<void> {
    const ids = redactableRecordIds(recordIds);
    if (!oidOf(orgId) || ids.length === 0) return;
    await inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        `/* pipeshub:conversation.finish_redaction */ UPDATE conversation.redacted_records
          SET version = $3, done_at = now()
          WHERE org_id = $1 AND id = ANY($2::text[]) AND ($4::text IS NULL OR request = $4)`,
        [
          k.orgId,
          ids.map((id) => `${k.orgId}/${id}`),
          CURRENT_REDACTION_VERSION,
          // A later request reached the record: it is that caller's to finish.
          request ?? null,
        ],
      );
    });
  }

  async listUnfinishedRedactions(
    orgId: string,
    after: string | null,
    limit: number,
    opts: { finished?: boolean } = {},
  ): Promise<{ recordIds: string[]; next: string | null }> {
    if (!oidOf(orgId) || limit <= 0) return { recordIds: [], next: null };
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      // shortcut: walks the org's requested records in id order, finished ones too; a partial index on unfinished rows
      // when an org's requested records outgrow one sweep.
      const { rows } = await k.query<{ record_id: string }>(
        `/* pipeshub:conversation.unfinished_redactions */ SELECT r.record_id FROM conversation.redacted_records r
          WHERE r.org_id = $1 AND ($2::text IS NULL OR r.id > $1 || '/' || $2::text)
            AND (coalesce(r.version, 0) >= $4) = $5::boolean
          ORDER BY r.id LIMIT $3`,
        [
          k.orgId,
          after,
          limit,
          CURRENT_REDACTION_VERSION,
          opts.finished === true,
        ],
      );
      const last = rows[rows.length - 1];
      return {
        recordIds: rows.map((r) => r.record_id),
        next:
          rows.length === limit && last !== undefined ? last.record_id : null,
      };
    });
  }

  async redactionsSince(orgId: string, sinceMs: number): Promise<boolean> {
    if (!oidOf(orgId)) return false;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ found: boolean }>(
        `/* pipeshub:conversation.redactions_since */ SELECT EXISTS (SELECT 1 FROM conversation.redacted_records r
          WHERE r.org_id = $1 AND (r.version IS NULL OR r.version < $2 OR r.done_at >= to_timestamp($3::double precision / 1000)))
          AS found`,
        [k.orgId, CURRENT_REDACTION_VERSION, sinceMs],
      );
      return rows[0]?.found === true;
    });
  }

  /** The org's rows that carry one of `recordIds` (`rowsCarrying`), outside `except` when given. */
  private async carryingRows(
    orgId: string,
    recordIds: readonly string[],
    ownerOf: ReadonlyMap<string, string>,
    except: string | null = null,
    liveOnly = false,
  ): Promise<CarryingRow[]> {
    const rows = await inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const found: CarryingRow[] = [];
      // One statement per record keeps each on the attachments index (a containment test per value).
      for (const recordId of new Set(recordIds)) {
        // Without a macro of `SQL`: the check of what row security keeps from an index plans the text as it is here.
        const { rows: attaching } = await k.query<
          RowAuthorship & {
            session_id: string;
            seq: number;
            filesPutBy: unknown;
            copied: boolean;
            chat_id: string | null;
            metadata: unknown;
          }
        >(
          `/* pipeshub:conversation.attachment_carriers */ SELECT m.session_id, m.seq, m.sender_id AS "senderId",
              m.author_user_id AS "authorUserId", m.requested_by AS "requestedBy", m.harness->'filesPutBy' AS "filesPutBy",
              COALESCE(m.harness->>'copied' = 'true', false) AS copied, s.id AS chat_id, s.metadata
             FROM conversation.chat_messages m
             LEFT JOIN conversation.chat_sessions s ON s.org_id = m.org_id AND s.id = m.session_id
            WHERE m.org_id = $1 AND m.attachments <> '[]'::jsonb
              AND m.attachments @> jsonb_build_array(jsonb_build_object('recordId', $2::text))
              AND ($3::text IS NULL OR m.session_id <> $3::text)
              AND (NOT $4::boolean OR (s.id IS NOT NULL AND NOT s.is_deleted))`,
          [k.orgId, recordId, except, liveOnly],
        );
        for (const row of attaching)
          found.push(
            carryingRow(
              row,
              row.session_id,
              recordId,
              row.chat_id === null ? null : { metadata: row.metadata },
            ),
          );
      }
      return found;
    });
    return rowsCarrying(rows, ownerOf);
  }

  async findAttachmentCarriers(
    orgId: string,
    recordIds: readonly string[],
    ownerOf: ReadonlyMap<string, string> = new Map(),
  ): Promise<Map<string, string>> {
    if (!oidOf(orgId) || recordIds.length === 0) return new Map();
    const rows = await this.carryingRows(orgId, recordIds, ownerOf);
    return new Map(rows.map((row) => [row.recordId, row.sessionId]));
  }

  async listOwnedChatsHolding(
    orgId: string,
    files: readonly ChatFileRef[],
  ): Promise<ChatHoldingFiles[]> {
    if (!oidOf(orgId) || files.length === 0) return [];
    const wanted = [...new Set(files.map((file) => file.recordId))];
    const owners = oidsOf([...new Set(files.map((file) => file.ownerId))]);
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      // One statement for all the files: under row-level security the containment operator (`@>`) cannot use the
      // attachments index, so a statement per file would read the org's messages once for each of them.
      const { rows: attaching } = await k.query<
        RowAuthorship & {
          session_id: string;
          record_id: string;
          seq: number;
          filesPutBy: unknown;
          copied: boolean;
        }
      >(
        SQL(`/* pipeshub:conversation.chats_attaching */ SELECT m.session_id, a->>'recordId' AS record_id, m.seq,
             m.sender_id AS "senderId", m.author_user_id AS "authorUserId", m.requested_by AS "requestedBy",
             m.harness->'filesPutBy' AS "filesPutBy", COALESCE(m.harness->>'copied' = 'true', false) AS copied
           FROM conversation.chat_messages m CROSS JOIN LATERAL jsonb_array_elements(
             CASE WHEN jsonb_typeof(m.attachments) = 'array' THEN m.attachments ELSE '[]'::jsonb END) a
          WHERE m.org_id = $1 AND m.attachments <> '[]'::jsonb AND a->>'recordId' = ANY($2::text[]) AND @{LIVE}`),
        [k.orgId, wanted],
      );
      // A citation speaks for whoever asked, so the files' owners' chats, those handed over and what the owners asked in
      // any other chat are read.
      const { rows: citing } = await k.query<{
        session_id: string;
        record_id: string;
        seq: number;
        author: string | null;
      }>(
        SQL(`/* pipeshub:conversation.chats_citing */ WITH cited AS MATERIALIZED (
             SELECT c.id, c.record_id FROM conversation.citations c
              WHERE c.org_id = $1 AND c.record_id = ANY($2::text[]) AND upper(c.metadata->>'connector') = $3)
           SELECT m.session_id, cited.record_id, m.seq, @{WRITER} AS author
             FROM conversation.chat_sessions s
             JOIN conversation.chat_messages m ON m.org_id = s.org_id AND m.session_id = s.id
            CROSS JOIN LATERAL jsonb_array_elements(
              CASE WHEN jsonb_typeof(m.citations) = 'array' THEN m.citations ELSE '[]'::jsonb END) x
             JOIN cited ON cited.id = x->>'citationId'
            WHERE s.org_id = $1 AND NOT s.is_deleted AND EXISTS (SELECT 1 FROM cited)
              AND (s.user_id = ANY($4::text[]) OR s.metadata->'@{HANDED}' IS NOT NULL OR @{WRITER} = ANY($4::text[]))`),
        [k.orgId, wanted, CHAT_ATTACHMENT_CONNECTOR, owners],
      );
      const rows = [
        ...attaching.map((row) =>
          attachingRow(row, row.session_id, row.record_id),
        ),
        ...citing.map((row): FileRow => ({
          sessionId: row.session_id,
          recordId: row.record_id,
          seq: row.seq,
          author: row.author,
          cited: true,
        })),
      ];
      const named = new Set([
        ...rows.map((row) => row.sessionId),
        ...oidsOf(files.flatMap((file) => file.conversationId ?? [])),
      ]);
      if (named.size === 0) return [];
      const { rows: chats } = await k.query<{
        id: string;
        agent_key: string | null;
        user_id: string;
        metadata: Record<string, unknown> | null;
      }>(
        SQL(`/* pipeshub:conversation.chats_among */ SELECT s.id, s.agent_key, s.user_id, s.metadata
           FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.id = ANY($2::text[]) AND NOT s.is_deleted ORDER BY s.id DESC`),
        [k.orgId, [...named]],
      );
      return chatsHolding(
        files,
        rows,
        chats.map((chat) => ({
          sessionId: chat.id,
          agentKey: chat.agent_key,
          ownerId: chat.user_id,
          handedOver: chat.metadata?.[HANDED_OVER],
          metadata: chat.metadata,
        })),
      );
    });
  }

  async listTitles(
    orgId: string,
    ids: readonly string[],
  ): Promise<Map<string, string>> {
    const found = new Map<string, string>();
    const want = oidsOf([...new Set(ids)]);
    if (!oidOf(orgId) || want.length === 0) return found;
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string; title: string | null }>(
        `/* pipeshub:conversation.session_titles */ SELECT s.id, s.title FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.id = ANY($2::text[]) AND NOT s.is_deleted`,
        [k.orgId, want],
      );
      for (const row of rows) found.set(row.id, shownTitle(row.title) ?? '');
      return found;
    });
  }

  async listOwnedForHandover(
    orgId: string,
    userId: string,
    tx?: Tx,
  ): Promise<OwnedForHandover[]> {
    const user = oidOf(userId);
    if (!oidOf(orgId) || !user) return [];
    return inUnit(tx, { write: tx !== undefined }, async (k) => {
      assertOrg(k, orgId);
      // Held in a statement of its own: a share being written is waited for, and the read below then sees its rows.
      if (tx !== undefined)
        await k.query(
          `/* pipeshub:conversation.lock_owned */ SELECT 1 FROM conversation.chat_sessions s
            WHERE s.org_id = $1 AND s.user_id = $2::text AND NOT s.is_deleted ORDER BY s.id FOR UPDATE`,
          [k.orgId, user],
        );
      const { rows } = await k.query<{
        id: string;
        shared: boolean;
        project_id: string | null;
      }>(
        `/* pipeshub:conversation.owned_for_handover */ SELECT s.id, s.is_shared AND EXISTS (
             SELECT 1 FROM conversation.chat_session_members m WHERE m.org_id = s.org_id AND m.session_id = s.id) AS shared,
             CASE WHEN s.project_visibility = 'project' THEN s.project_id END AS project_id
           FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.user_id = $2::text AND NOT s.is_deleted ORDER BY s.id`,
        [k.orgId, user],
      );
      return rows.map((r) => ({
        sessionId: r.id,
        shared: r.shared,
        ...(r.project_id ? { projectId: r.project_id } : {}),
      }));
    });
  }

  async closeToProjects(
    orgId: string,
    userId: string,
    projectIds: readonly string[],
    tx?: Tx,
  ): Promise<number> {
    const [user, projects] = [oidOf(userId), oidsOf([...projectIds])];
    if (!oidOf(orgId) || !user || projects.length === 0) return 0;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        `/* pipeshub:conversation.close_to_projects */ UPDATE conversation.chat_sessions s SET project_visibility = 'private', updated_at = $4
          WHERE s.org_id = $1 AND s.user_id = $2::text AND s.project_id = ANY($3::text[]) AND s.project_visibility = 'project' RETURNING s.id`,
        [k.orgId, user, projects, new Date()],
      );
      if (rows.length > 0)
        await this.sessionsChanged(
          k,
          'session.visibility',
          rows.map((r) => r.id),
        );
      return rows.length;
    });
  }

  async unlinkTakenFrom(
    orgId: string,
    userId: string,
    projectId: string,
  ): Promise<string[]> {
    const [user, project] = [oidOf(userId), oidOf(projectId)];
    if (!oidOf(orgId) || !user || !project) return [];
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        SQL(`/* pipeshub:conversation.unlink_taken_from */ UPDATE conversation.chat_sessions s SET project_id = NULL, project_visibility = NULL, updated_at = $4
          WHERE s.org_id = $1 AND s.user_id <> $2::text AND s.project_id = $3::text AND NOT s.is_deleted
            AND s.metadata->'@{HANDED}' @> jsonb_build_array(jsonb_build_object('from', $2::text)) RETURNING s.id`),
        [k.orgId, user, project, new Date()],
      );
      const ids = rows.map((r) => r.id);
      if (ids.length > 0) await this.sessionsChanged(k, 'session.project', ids);
      return ids;
    });
  }

  async listTakenFrom(
    orgId: string,
    userId: string,
    limit: number,
  ): Promise<string[]> {
    const user = oidOf(userId);
    if (!oidOf(orgId) || !user) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        SQL(`/* pipeshub:conversation.taken_from */ SELECT s.id FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.user_id <> $2::text AND NOT s.is_deleted
            AND s.metadata->'@{HANDED}' @> jsonb_build_array(jsonb_build_object('from', $2::text))
          ORDER BY s.id LIMIT $3`),
        [k.orgId, user, limit],
      );
      return rows.map((r) => r.id);
    });
  }

  async transferOwners(
    orgId: string,
    ids: readonly string[],
    fromUserId: string,
    toUserId: string,
    tx?: Tx,
  ): Promise<string[]> {
    const [want, from, to] = [
      oidsOf([...ids]),
      oidOf(fromUserId),
      oidOf(toUserId),
    ];
    if (!oidOf(orgId) || want.length === 0 || !from || !to) return [];
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        SQL(`/* pipeshub:conversation.transfer_owners */ UPDATE conversation.chat_sessions s
            SET user_id = $3::text, initiator = $3::text, version = s.version + 1, updated_at = $4,
                archived_by = CASE WHEN s.archived_by = $5::text THEN $3::text ELSE s.archived_by END,
                metadata = COALESCE(s.metadata, '{}'::jsonb) || jsonb_build_object('@{HANDED}',
                  COALESCE(s.metadata->'@{HANDED}', '[]'::jsonb)
                    || jsonb_build_array(jsonb_build_object('from', $5::text, 'seq', s.next_seq)))
          WHERE s.org_id = $1 AND s.id = ANY($2::text[]) AND s.user_id = $5::text RETURNING s.id`),
        [k.orgId, want, to, new Date(), from],
      );
      if (rows.length === 0) return [];
      // Who wrote the turns that name no author, kept for the memory parts registry only: once the owner changes, nothing
      // else says it (their text, revision and readers do not change). Not an older copy that names nobody: whose words it
      // holds is not known, so not the leaving owner's either.
      await k.query(
        `/* pipeshub:conversation.transfer_owners_part_authors */ UPDATE conversation.chat_messages m
            SET metadata = COALESCE(m.metadata, '{}'::jsonb) || jsonb_build_object($4::text, $3::text)
          WHERE m.org_id = $1 AND m.session_id = ANY($2::text[]) AND m.sender_id IS NULL
            AND m.metadata->>$4::text IS NULL AND (m.harness->>'copied') IS DISTINCT FROM 'true'
            AND ((m.message_type = 'user_query' AND m.author_user_id IS NULL)
                 OR (m.message_type = 'bot_response' AND m.requested_by IS NULL))`,
        [k.orgId, rows.map((r) => r.id), from, PART_AUTHOR_FIELD],
      );
      await k.query(
        `/* pipeshub:conversation.transfer_owners_unshare */ DELETE FROM conversation.chat_session_members
          WHERE org_id = $1 AND session_id = ANY($2::text[]) AND user_id = $3::text`,
        [k.orgId, rows.map((r) => r.id), to],
      );
      // The repository the chat works on is each owner's own choice (`coding-engine-preferences/pg.ts` keeps it).
      await k.query(
        `/* pipeshub:conversation.transfer_owners_repository */ UPDATE harness.personal_choices SET doc = doc - 'repository'
          WHERE org_id = $1 AND subject = ANY($2::text[]) AND doc ? 'repository'`,
        [k.orgId, rows.map((r) => `session:${r.id}`)],
      );
      await this.sessionsChanged(
        k,
        'session.owner',
        rows.map((r) => r.id),
      );
      return rows.map((r) => r.id);
    });
  }

  async markDeletedForErasure(
    orgId: string,
    ids: readonly string[],
    at: number,
    tx?: Tx,
  ): Promise<number> {
    const want = oidsOf([...ids]);
    if (!oidOf(orgId) || want.length === 0) return 0;
    return inUnit(tx, { write: true }, async (k) => {
      assertOrg(k, orgId);
      // Only the ones not deleted yet change for a reader: a second erasure request writes no change row.
      const { rows: live } = await k.query<{ id: string }>(
        `/* pipeshub:conversation.mark_deleted_for_erasure_live */ SELECT s.id FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND s.id = ANY($2::text[]) AND NOT s.is_deleted FOR UPDATE`,
        [k.orgId, want],
      );
      const r = await k.query(
        `/* pipeshub:conversation.mark_deleted_for_erasure */ UPDATE conversation.chat_sessions s
            SET is_deleted = true, erasure_requested_at = COALESCE(s.erasure_requested_at, $3), updated_at = $4
          WHERE s.org_id = $1 AND s.id = ANY($2::text[])`,
        [k.orgId, want, at, new Date()],
      );
      await this.sessionsChanged(
        k,
        'session.deleted',
        live.map((row) => row.id),
      );
      return r.rowCount ?? 0;
    });
  }

  async listSessionIdsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    const afterId = after !== null ? oidOf(after) : null;
    if (!oidOf(orgId) || afterId === undefined || limit <= 0) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{ id: string }>(
        `/* pipeshub:conversation.session_ids_after */ SELECT s.id FROM conversation.chat_sessions s
          WHERE s.org_id = $1 AND ($2::text IS NULL OR s.id > $2::text) ORDER BY s.id LIMIT $3`,
        [k.orgId, afterId, limit],
      );
      return rows.map((r) => r.id);
    });
  }

  async deleteOrgCitations(orgId: string, limit: number): Promise<number> {
    if (!oidOf(orgId) || limit <= 0) return 0;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const r = await k.query(
        `/* pipeshub:conversation.delete_org_citations */ DELETE FROM conversation.citations
          WHERE org_id = $1 AND id IN (SELECT id FROM conversation.citations WHERE org_id = $1 LIMIT $2)`,
        [k.orgId, limit],
      );
      return r.rowCount ?? 0;
    });
  }

  // ---- chat lifecycle
  async markAccessRevoked(
    orgId: string,
    id: string,
    at: number,
  ): Promise<void> {
    const oid = oidOf(id);
    if (!oidOf(orgId) || !oid) return;
    await inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      await k.query(
        `/* pipeshub:conversation.mark_access_revoked */ UPDATE conversation.chat_sessions s SET access_revoked_at = $3
          WHERE s.org_id = $1 AND s.id = $2::text AND s.is_deleted`,
        [k.orgId, oid, at],
      );
    });
  }

  async markEphemeral(
    orgId: string,
    id: string,
    userId: string,
  ): Promise<boolean> {
    const [oid, user] = [oidOf(id), oidOf(userId)];
    if (!oidOf(orgId) || !oid || !user) return false;
    return inUnit(undefined, { write: true }, async (k) => {
      assertOrg(k, orgId);
      const now = new Date();
      const r = await k.query(
        `/* pipeshub:conversation.mark_ephemeral */ UPDATE conversation.chat_sessions s SET is_deleted = true, deleted_by = $3,
            deleted_at = 0, access_revoked_at = $4, updated_at = $5
          WHERE s.org_id = $1 AND s.id = $2::text AND s.user_id = $3::text`,
        [k.orgId, oid, user, now.getTime(), now],
      );
      if ((r.rowCount ?? 0) === 0) return false;
      await this.sessionsChanged(k, 'session.deleted', [oid]);
      return true;
    });
  }

  listRevocationOwed(
    after: DeletedSessionCursor | null,
    limit: number,
    handedOverBefore?: number,
  ): Promise<DeletedSessionDto[]> {
    return this.listDeleted(
      'conversation-revocations',
      's.deleted_at IS NOT NULL AND s.access_revoked_at IS NULL',
      null,
      after,
      limit,
      handedOverBefore,
    );
  }

  listPurgeable(
    cutoffMs: number,
    after: DeletedSessionCursor | null,
    limit: number,
    handedOverBefore?: number,
  ): Promise<DeletedSessionDto[]> {
    return this.listDeleted(
      'conversation-purge',
      's.deleted_at <= $5::bigint',
      cutoffMs,
      after,
      limit,
      handedOverBefore,
    );
  }

  // A session whose harness erasure was asked for belongs to that erasure job, which deletes it on its own schedule,
  // unless it was asked for at or before `handedOverBefore`.
  private async listDeleted(
    reason: string,
    predicate: string,
    cutoffMs: number | null,
    after: DeletedSessionCursor | null,
    limit: number,
    handedOverBefore?: number,
  ): Promise<DeletedSessionDto[]> {
    const afterId = after !== null ? oidOf(after.id) : null;
    if (limit <= 0 || afterId === undefined) return [];
    const deleted = await jobsReadAcrossOrgs(reason, async (k) => {
      const { rows } = await k.query<{
        org_id: string;
        id: string;
        user_id: string;
        deleted_at: string;
        access_revoked_at: string | null;
        erasure_requested_at: string | null;
      }>(
        fill(
          `/* pipeshub:conversation.deleted_sessions_by_time */ SELECT s.org_id, s.id, s.user_id, s.deleted_at, s.access_revoked_at,
              s.erasure_requested_at
            FROM conversation.chat_sessions s
            WHERE s.is_deleted AND (s.erasure_requested_at IS NULL OR s.erasure_requested_at <= $4::bigint) AND @{PRED}
              AND ($1::bigint IS NULL OR (s.deleted_at, s.id) > ($1::bigint, $2::text))
            ORDER BY s.deleted_at, s.id LIMIT $3`,
          { PRED: predicate },
        ),
        [
          afterId !== null ? (after?.deletedAt ?? null) : null,
          afterId,
          limit,
          handedOverBefore ?? null,
          ...(cutoffMs !== null ? [cutoffMs] : []),
        ],
      );
      return rows;
    });
    const idsByOrg = new Map<string, string[]>();
    for (const r of deleted)
      idsByOrg.set(r.org_id, [...(idsByOrg.get(r.org_id) ?? []), r.id]);
    // A chat's people are read in its own organisation, not as the jobs role, through the share seam.
    const people = new Map<string, string[]>();
    for (const [orgId, ids] of idsByOrg) {
      const found = await forEnumeratedOrg(orgId, reason, () =>
        inUnit(undefined, { write: false }, async (k) => {
          assertOrg(k, orgId);
          const { rows } = await k.query<{
            session_id: string;
            user_ids: string[];
          }>(
            `/* pipeshub:conversation.deleted_session_people */ SELECT m.session_id, array_agg(DISTINCT m.user_id::text) AS user_ids
              FROM conversation.session_members m WHERE m.org_id = $1 AND m.session_id = ANY($2::text[]) GROUP BY m.session_id`,
            [k.orgId, ids],
          );
          return rows;
        }),
      );
      for (const p of found) people.set(`${orgId}/${p.session_id}`, p.user_ids);
    }
    return deleted.map((r) => ({
      orgId: r.org_id,
      id: r.id,
      ownerId: r.user_id,
      sharedWithUserIds: (people.get(`${r.org_id}/${r.id}`) ?? []).filter(
        (u) => u !== r.user_id,
      ),
      deletedAt: Number(r.deleted_at),
      ...(r.access_revoked_at !== null
        ? { accessRevokedAt: Number(r.access_revoked_at) }
        : {}),
      ...(r.erasure_requested_at !== null
        ? { erasureRequestedAt: Number(r.erasure_requested_at) }
        : {}),
    }));
  }

  async listSessionAttachmentRefs(
    orgId: string,
    id: string,
  ): Promise<SessionAttachmentRef[]> {
    const oid = oidOf(id);
    if (!oidOf(orgId) || !oid) return [];
    return inUnit(undefined, { write: false }, async (k) => {
      assertOrg(k, orgId);
      const { rows } = await k.query<{
        record_id: string;
        virtual_record_id: string | null;
      }>(
        `/* pipeshub:conversation.session_attachment_refs */ SELECT DISTINCT ON (a->>'recordId') a->>'recordId' AS record_id,
            a->>'virtualRecordId' AS virtual_record_id
          FROM conversation.chat_messages m CROSS JOIN LATERAL jsonb_array_elements(m.attachments) a
          WHERE m.org_id = $1 AND m.session_id = $2::text AND m.attachments <> '[]'::jsonb AND a->>'recordId' IS NOT NULL
          ORDER BY a->>'recordId', (a->>'virtualRecordId') IS NULL`,
        [k.orgId, oid],
      );
      return rows.map((r) => ({
        recordId: r.record_id,
        ...(r.virtual_record_id
          ? { virtualRecordId: r.virtual_record_id }
          : {}),
      }));
    });
  }

  async listCarriedAttachments(
    orgId: string,
    recordIds: readonly string[],
    exceptSessionId?: string,
    opts: { liveOnly?: boolean; ownerOf?: ReadonlyMap<string, string> } = {},
  ): Promise<string[]> {
    const except =
      exceptSessionId !== undefined ? oidOf(exceptSessionId) : null;
    if (!oidOf(orgId) || recordIds.length === 0 || except === undefined)
      return [];
    const rows = await this.carryingRows(
      orgId,
      recordIds,
      opts.ownerOf ?? new Map(),
      except,
      opts.liveOnly === true,
    );
    return [...new Set(rows.map((row) => row.recordId))];
  }

  async listUndatedDeleted(
    after: string | null,
    limit: number,
  ): Promise<UndatedDeletedSession[]> {
    const afterId = after !== null ? oidOf(after) : null;
    if (limit <= 0 || afterId === undefined) return [];
    return jobsReadAcrossOrgs('conversation-deleted-at-backfill', async (k) => {
      const { rows } = await k.query<{
        org_id: string;
        id: string;
        last_activity_at: Date | null;
        updated_at: Date;
      }>(
        `/* pipeshub:conversation.deleted_at_backfill_page */ SELECT s.org_id, s.id, s.last_activity_at, s.updated_at FROM conversation.chat_sessions s
          WHERE s.is_deleted AND s.deleted_at IS NULL AND ($1::text IS NULL OR s.id > $1::text)
          ORDER BY s.id LIMIT $2`,
        [afterId, limit],
      );
      return rows.map((r) => ({
        orgId: r.org_id,
        id: r.id,
        ...(r.last_activity_at !== null
          ? { lastActivityAt: r.last_activity_at.getTime() }
          : {}),
        updatedAt: r.updated_at.getTime(),
      }));
    });
  }

  async listAgentSessionsInProjects(
    after: string | null,
    limit: number,
  ): Promise<AgentSessionInProject[]> {
    const afterId = after !== null ? oidOf(after) : null;
    if (limit <= 0 || afterId === undefined) return [];
    return jobsReadAcrossOrgs('agent-chats-out-of-projects', async (k) => {
      const { rows } = await k.query<AgentInProjectRow>(
        SQL(
          `/* pipeshub:conversation.agent_sessions_in_projects_page */ SELECT @{COLUMNS}
            FROM conversation.chat_sessions s
            WHERE @{AGENT_IN_PROJECT} AND ($1::text IS NULL OR s.id > $1::text)
            ORDER BY s.id LIMIT $2`,
          AGENT_IN_PROJECT_SQL,
        ),
        [afterId, limit],
      );
      return agentsInProjectOf(k, rows);
    });
  }

  async findAgentSessionInProject(
    orgId: string,
    id: string,
  ): Promise<AgentSessionInProject | null> {
    const sessionId = oidOf(id);
    if (sessionId === undefined) return null;
    return jobsReadAcrossOrgs('agent-chats-out-of-projects', async (k) => {
      const { rows } = await k.query<AgentInProjectRow>(
        SQL(
          `/* pipeshub:conversation.agent_session_in_project */ SELECT @{COLUMNS}
            FROM conversation.chat_sessions s
            WHERE s.org_id = $1 AND s.id = $2::text AND @{AGENT_IN_PROJECT}`,
          AGENT_IN_PROJECT_SQL,
        ),
        [orgId, sessionId],
      );
      return (await agentsInProjectOf(k, rows))[0] ?? null;
    });
  }

  async moveAgentSessionOutOfProject(
    session: { orgId: string; id: string; projectId: string },
    accessUpdate: Record<string, unknown>,
  ): Promise<boolean> {
    if (Object.keys(accessUpdate).length > 0) {
      throw new Error('Access versions are not kept on this document store');
    }
    const id = oidOf(session.id);
    const projectId = oidOf(session.projectId);
    if (id === undefined || projectId === undefined || !oidOf(session.orgId))
      return false;
    // In the chat's own organisation, not as the jobs role: its change row is appended inside an organisation.
    return asOrg(session.orgId, () =>
      inUnit(undefined, { write: true }, async (k) => {
        assertOrg(k, session.orgId);
        const r = await k.query(
          `/* pipeshub:conversation.move_agent_session_out_of_project */ UPDATE conversation.chat_sessions s
              SET project_id = NULL, project_visibility = NULL, rev = s.rev + 1, updated_at = $4
            WHERE s.org_id = $1 AND s.id = $2::text AND s.session_type = 'agent' AND NOT s.is_deleted AND s.project_id = $3::text`,
          [k.orgId, id, projectId, new Date()],
        );
        if ((r.rowCount ?? 0) === 0) return false;
        await this.sessionsChanged(k, 'session.project', [id]);
        return true;
      }),
    );
  }

  async setDeletedAtIfUndated(
    dates: ReadonlyArray<{ orgId: string; id: string; deletedAt: number }>,
  ): Promise<number> {
    const valid = dates.filter((d) => oidOf(d.id) !== undefined);
    if (valid.length === 0) return 0;
    return jobsReadAcrossOrgs(
      'conversation-deleted-at-backfill',
      async (k) => {
        const r = await k.query(
          `/* pipeshub:conversation.deleted_at_backfill */ UPDATE conversation.chat_sessions s SET deleted_at = d.deleted_at
             FROM unnest($1::text[], $2::text[], $3::bigint[]) AS d(org_id, id, deleted_at)
            WHERE s.org_id = d.org_id AND s.id = d.id AND s.is_deleted AND s.deleted_at IS NULL`,
          [
            valid.map((d) => d.orgId),
            valid.map((d) => d.id),
            valid.map((d) => d.deletedAt),
          ],
        );
        return r.rowCount ?? 0;
      },
      true,
    );
  }

  dropMigratedLegacyCopies(): Promise<{
    scanned: number;
    matched: number;
    deleted: number;
    next: string | null;
  }> {
    return Promise.resolve({ scanned: 0, matched: 0, deleted: 0, next: null });
  }
}
