/**
 * Mongo implementation of the conversation repository. The queries are the
 * ones the controllers used to run, moved here unchanged (same filters,
 * projections, sorts, lean/populate, options, call order). Ids come in as
 * strings and go out as strings; Mongoose casts them the way it always did.
 */
import { shownTitle } from '../../../libs/utils/quoted-selection';
import { randomUUID } from 'crypto';
import mongoose from 'mongoose';
import { ChatSession } from '../../../modules/enterprise_search/schema/chat.session.schema';
import {
  ChatSessionMessage,
  NOT_REMOVED,
} from '../../../modules/enterprise_search/schema/chat.session.message.schema';
import { ChatAnswerClosure } from '../../../modules/enterprise_search/schema/chat.answer.closure.schema';
import { RedactedRecord } from '../../../modules/enterprise_search/schema/redacted.record.schema';
import Citation from '../../../modules/enterprise_search/schema/citation.schema';
import { Conversation } from '../../../modules/enterprise_search/schema/conversation.schema';
import { AgentConversation } from '../../../modules/enterprise_search/schema/agent.conversation.schema';
import { CONVERSATION_STATUS } from '../../../modules/enterprise_search/constants/constants';
import { ConflictError, NotFoundError } from '../errors';
import { InternalServerError } from '../../errors/http.errors';
import { Logger } from '../../services/logger.service';
import { afterCommit } from '../../utils/transaction-follow-up';
import { currentOrgContext } from '../../context/orgContext';
import { toPlain } from '../plain';
import { sessionOf } from '../mongo';
import { asQueryFilter } from '../../utils/mongo-filter';
import type {
  FilePutBy,
  IChatSessionDocument,
  IChatSessionMessageDocument,
} from '../../../modules/enterprise_search/types/conversation.interfaces';
import type { Tx } from '../uow';
import { withTiebreak } from '../sort';
import { THREAD_OPENING } from '../../utils/thread-text';
import { MESSAGE_LABEL_FIELDS, STEP_KEYS } from './message-label-fields';
import * as answerShares from './answer-shares/mongo';
import * as rows from './row-writer/mongo';
import * as durableRows from './durable-rows/mongo';
import * as lists from './list/mongo';
import {
  chatsHolding,
  HANDED_OVER,
  keepEarlierOwners,
  attachingRow,
  carryingRow,
  rowsCarrying,
  whoPutFiles,
  withoutHandOvers,
  placesOfOthers,
  writerOf,
  type CarryingRow,
  type FileRow,
  type RowAuthorship,
} from './chat-files';
import { CHAT_SOURCE_KIND, cleanBlockFill } from './citation-fields';
import { appendChanges, inChangeUnit } from './change-rows/mongo';
import { handedOverChats, notAnEarlierOwners } from './hand-overs/mongo';
import { withoutOthersTurns, withTheirOwners } from './hand-overs/rows';
import { UNNAMED_FAILURE } from './hand-overs/turn-writer';
import {
  audienceOf,
  changesOfRows,
  sessionChanges,
  sharingOf,
} from './changes';
import { unusedCitationIds } from './citations';
import { dropVerificationsOf } from '../citation-verification/mongo';
import {
  REDACT_PAGE,
  namesGraphRecord,
  readRecordIds,
  partsWithoutToolResults,
  redactableRecordIds,
  redactedCitationMetadata,
  goneRecordsOf,
  mentionsAny,
  rowWithoutRecords,
  withoutNotes,
  NOTE_KEYS,
  redactionExpiredApprovals,
  uniqueApprovals,
  type SettledApproval,
  toolsWithoutResults,
  type RedactableFields,
  type RowRedaction,
  CURRENT_REDACTION_VERSION,
} from './record-redaction';
import type {
  AgentArchiveGroup,
  AnswerClosureDoc,
  AnswerConsentDto,
  AnswerRowRef,
  ArchivedSearchResult,
  AttachmentsAndCitedRecords,
  ChatFileRef,
  ChatHoldingFiles,
  ChatSessionDto,
  CitationBlockFill,
  CitationDto,
  ClosedShareRequestState,
  ConversationRepository,
  AnswerConsentChange,
  EndedAnswerShare,
  NewAnswerShare,
  ShareRequestDto,
  MessageDto,
  ConversationChangeKind,
  AnswerQuestionRef,
  HistoryRevisions,
  MessageHistoryRevisions,
  PartVersionDto,
  SessionStateDto,
  MessageLabelRow,
  LabelledAnswerRow,
  RunStepsRow,
  MessageRow,
  NewCitation,
  NewMessage,
  QuestionFiles,
  QuestionWriter,
  NewSession,
  OpeningMessageDto,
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
  HarnessVersionDto,
  HarnessLedgerDto,
  ErasureRequestDto,
  SessionDeletionDto,
  RecordRedactionDto,
  RedactionRequestRef,
  UserSessionDto,
  ShareMarkRow,
  DeletedSessionCursor,
  DeletedSessionDto,
  ExpiredTemporaryCursor,
  ExpiredTemporaryDto,
  IdleRunSession,
  UndatedDeletedSession,
  AgentSessionInProject,
  SessionAttachmentRef,
  EditionRowFilter,
  EditionSessionUpdate,
  RowWriteOptions,
  SessionDetailDto,
  SessionLookup,
  TurnSessionPatch,
  ConversationListQuery,
  ContentCandidates,
  ContentSearchLimits,
  SessionPlaces,
  ListScope,
  OwnedForHandover,
} from './types';
import {
  CHAT_ATTACHMENT_CONNECTOR,
  MAX_ANSWER_LOOKUP,
  MAX_CONVERSATION_ERRORS,
  PartVersionsUnsettledError,
  SessionExistsError,
} from './types';
import { orgOfCall } from './mongo-org';
import { PART_AUTHOR_FIELD } from '../../../modules/agent-harness/domain/memory-parts';
import { readsDeleted } from '../../../modules/agent-harness/domain/sources-given';

const DUPLICATE_KEY = 11000;

/** Attempts at a row whose parts another write changed between the read and the write. */
const REDACT_ROW_ATTEMPTS = 3;

/** What a row's redaction reads of it: its text and steps, and what says whether it holds a deleted record's text. */
export type RedactRow = RedactableFields & {
  _id: mongoose.Types.ObjectId;
  sessionId?: unknown;
  runId?: unknown;
  inReplyTo?: unknown;
  citations?: Array<{ citationId?: unknown }>;
  sourcesRead?: { recordIds?: unknown } | null;
  sourcesGiven?: unknown;
};
export const REDACT_ROW_FIELDS = {
  _id: 1,
  sessionId: 1,
  runId: 1,
  inReplyTo: 1,
  messageType: 1,
  content: 1,
  parts: 1,
  reasoning: 1,
  followUpQuestions: 1,
  referenceData: 1,
  citations: 1,
  sourcesRead: 1,
  sourcesGiven: 1,
  sourceRemoved: 1,
  notFound: 1,
  limits: 1,
  labelVer: 1,
  provenance: 1,
} as const;

/**
 * A row that holds what a redaction of a record it may have read removes (`rowWithoutRecords` with `reads`): steps,
 * reasoning, follow-up questions or references. A migrated answer can keep reasoning with no parts.
 */
const HOLDS_STEPS = [
  { 'parts.0': { $exists: true } },
  { 'reasoning.0': { $exists: true } },
  { 'followUpQuestions.0': { $exists: true } },
  { 'referenceData.0': { $exists: true } },
];

/** The tool results of a row's parts, and nothing else: what a caller that knows no deleted record removes. */
const toolResultsOnly = (row: RedactRow): RowRedaction | null => {
  const parts = partsWithoutToolResults(row.parts);
  return parts === null ? null : { parts };
};

/**
 * Writes what `redact` removes from a row (by default its tool results), only over the text and steps it read, and
 * only while that row still names a deleted record (`names`): a regenerate that replaced them meanwhile is read again
 * and judged again, never overwritten with the old answer's, and never stripped when its new answer reads another
 * record only. Whether it changed the row.
 */
export async function withoutToolResultsOf(
  org: mongoose.Types.ObjectId,
  read: RedactRow,
  names: (row: RedactRow) => boolean,
  redact: (row: RedactRow) => RowRedaction | null = toolResultsOnly,
): Promise<boolean> {
  let seen = read;
  for (let attempt = 0; attempt < REDACT_ROW_ATTEMPTS; attempt++) {
    if (!names(seen)) return false;
    const change = redact(seen);
    if (change === null) return false;
    // A note goes from the row, never kept as null.
    const notes = NOTE_KEYS.filter((k) => change[k] === null);
    const written = await inChangeUnit(undefined, async (tx) => {
      const session = sessionOf(tx);
      // row-writer-exempt: a deleted record's text is removed from other chats' rows, its label restamped by `redact`: their readers see it at their next full read
      const one = await ChatSessionMessage.collection.updateOne(
        {
          _id: read._id,
          orgId: org,
          // Every field the change writes, as read: a concurrent change to any of them is read again, never overwritten.
          parts: seen.parts ?? null,
          content: seen.content ?? null,
          // And what the decision read: a source added since is judged again on the next attempt.
          citations: seen.citations ?? null,
          sourcesRead: seen.sourcesRead ?? null,
          ...Object.fromEntries(
            Object.keys(change).map((k) => [
              k,
              seen[k as keyof RowRedaction] ?? null,
            ]),
          ),
        },
        {
          $set: { ...withoutNotes(change), updatedAt: new Date() },
          ...(notes.length > 0 && {
            $unset: Object.fromEntries(notes.map((k) => [k, ''])),
          }),
          $inc: { contentRev: 1 },
        },
        session ? { session } : {},
      );
      if (one.modifiedCount === 1 && read.sessionId != null) {
        await appendChanges(
          changesOfRows(String(org), 'messages.rewritten', [
            {
              sessionId: (read.sessionId as mongoose.Types.ObjectId).toString(),
              messageId: String(read._id),
            },
          ]),
          session,
        );
      }
      return one;
    });
    if (written.modifiedCount === 1) return true;
    const now = await ChatSessionMessage.findOne(
      { _id: read._id, orgId: org },
      REDACT_ROW_FIELDS,
    ).lean();
    if (now === null) return false;
    seen = now;
  }
  throw new ConflictError(
    'A conversation changed while a deleted record was being removed from it. Try again.',
  );
}

const logger = new Logger({ service: 'conversation-repository' });

/** Tries of a share write whose sharing changed under it (a standalone server, where nothing else orders them). */
const SHARE_WRITE_ATTEMPTS = 3;
/** Tries of `currentPartVersions` while a row's text keeps moving under it, before it fails as unreadable. */
const PART_VERSION_READ_ATTEMPTS = 3;

/** A source deleted meanwhile (a fork's artifacts are copied before its rows) is gone; a row from before the field is not. */
const LIVE_SOURCE = { isDeleted: { $ne: true } } as const;

/**
 * Whether the org's conversation `id` has its memory switch off, read in `tx`: what a copy of it takes. A source that
 * cannot be read (not the org's, gone or deleted, a malformed id) refuses the copy: a copy that came out with memory on by default
 * could carry what the person kept out of it.
 */
async function memoryOffOf(
  id: string,
  orgId: string,
  tx?: Tx,
): Promise<boolean> {
  // In a transaction the read is also a write: a switch written by another transaction then conflicts with the copy,
  // and one of the two retries, so the copy never keeps a switch that was turned off before it committed.
  const session = sessionOf(tx);
  const source = !mongoose.isValidObjectId(id)
    ? null
    : session !== undefined
      ? await ChatSession.findOneAndUpdate(
          { _id: id, orgId, ...LIVE_SOURCE },
          { $inc: { copyFence: 1 } },
          { session, projection: { memoryOn: 1 }, timestamps: false },
        ).lean<{ memoryOn?: boolean }>()
      : await ChatSession.findOne(
          { _id: id, orgId, ...LIVE_SOURCE },
          { memoryOn: 1 },
        ).lean<{
          memoryOn?: boolean;
        }>();
  if (source === null)
    throw new NotFoundError('The conversation to copy was not found');
  return source.memoryOn === false;
}

const oid = (id: string): mongoose.Types.ObjectId =>
  new mongoose.Types.ObjectId(id);
const oids = (ids: string[]): mongoose.Types.ObjectId[] => ids.map(oid);

/** ``list`` in pages of `REDACT_PAGE`, for `$in` filters a redaction runs. */
const redactPages = <T>(list: readonly T[]): T[][] => {
  const out: T[][] = [];
  for (let i = 0; i < list.length; i += REDACT_PAGE)
    out.push(list.slice(i, i + REDACT_PAGE));
  return out;
};
/** The ambient org, as PostgreSQL's unit of work takes it: throws when none or a system context is bound. */
const ambientOrg = (): mongoose.Types.ObjectId =>
  oid(currentOrgContext().orgId as string);
const opts = (tx?: Tx): { session: mongoose.ClientSession } | undefined => {
  const session = sessionOf(tx);
  return session ? { session } : undefined;
};

const citationIdsOf = (
  rows: Array<{ citations?: Array<{ citationId?: unknown }> }>,
): string[] =>
  rows.flatMap((row) =>
    (row.citations ?? []).flatMap((c) =>
      c.citationId ? [String(c.citationId as { toString(): string })] : [],
    ),
  );

/** `sessionType` (and the agent key when named) for a scope. */
const scopeFilter = (scope: SessionScope): Record<string, unknown> =>
  scope.kind === 'chat'
    ? { sessionType: 'chat' }
    : {
        sessionType: 'agent',
        ...(scope.agentKey ? { agentKey: scope.agentKey } : {}),
      };

/** A live session of the org by id: the access policy's condition in place of the kind when it gives one. */
const liveFilter = (
  scope: SessionScope,
  id: string,
  orgId: string,
  lookup: SessionLookup,
): Record<string, unknown> => ({
  _id: id,
  orgId,
  isDeleted: false,
  ...(lookup.liveOnly && { isArchived: false }),
  ...(lookup.editionFilter ?? scopeFilter(scope)),
});

/** What a conversation's detail reads of its session (`SessionDetailDto`). */
const DETAIL_FIELDS = {
  orgId: 1,
  title: 1,
  initiator: 1,
  createdAt: 1,
  isShared: 1,
  sharedWith: 1,
  status: 1,
  failReason: 1,
  conversationErrors: { $slice: -1 },
  failedRunBy: 1,
  modelInfo: 1,
  projectId: 1,
  projectVisibility: 1,
  metadata: 1,
  agentKey: 1,
  isTemporary: 1,
  rev: 1,
};

/** Only the session type, for updates that address a row by id. */
const kindFilter = (scope: SessionScope): Record<string, unknown> => ({
  sessionType: scope.kind === 'chat' ? 'chat' : 'agent',
});

/** Who may delete or archive a chat: the person who started it, or a member it was shared with for writing. */
const initiatorOrWriter = (userId: string): Record<string, unknown>[] => [
  { initiator: userId },
  { 'sharedWith.userId': userId, 'sharedWith.accessLevel': 'write' },
];

/** The owner. A recipient of a shared agent chat can read it but never continue, cancel or regenerate it. */
const ownerOrWriter = (
  _scope: SessionScope,
  userId: string,
): Record<string, unknown> => ({ userId });

/** The Mongo filter for a typed session list query (what `buildFilter` and `buildAgentConversationFilter` built). */
export function buildSessionFilter(
  q: SessionListQuery,
): Record<string, unknown> {
  const userOid = oid(q.userId);
  const accessible =
    q.accessibleProjectIds && q.accessibleProjectIds.length > 0
      ? oids(q.accessibleProjectIds)
      : [];
  const filter: Record<string, unknown> =
    q.scope.kind === 'chat'
      ? {
          orgId: oid(q.orgId),
          isDeleted: false,
          $or: [
            ...(q.owned ? [{ userId: userOid }] : []),
            ...(q.shared
              ? [
                  {
                    $and: [
                      { isShared: true },
                      { 'sharedWith.userId': userOid },
                    ],
                  },
                ]
              : []),
            // A chat shared to its project is visible to every member who may view the project.
            ...(q.shared && accessible.length > 0
              ? [
                  {
                    projectId: { $in: accessible },
                    projectVisibility: 'project',
                  },
                ]
              : []),
          ],
        }
      : {
          ...scopeFilter(q.scope),
          orgId: oid(q.orgId),
          $or: [
            { userId: userOid },
            ...(q.sharedAccess
              ? [
                  {
                    isShared: true,
                    // The owner archiving a chat takes it away from the people it was shared with.
                    isArchived: { $ne: true },
                    sharedWith: {
                      $elemMatch: {
                        userId: userOid,
                        ...(q.sharedAccess === 'write' && {
                          accessLevel: 'write',
                        }),
                      },
                    },
                  },
                ]
              : []),
            ...(accessible.length > 0
              ? [
                  {
                    projectId: { $in: accessible },
                    projectVisibility: 'project',
                    isArchived: { $ne: true },
                  },
                ]
              : []),
          ],
          isDeleted: false,
        };
  if (q.scope.kind === 'chat') Object.assign(filter, { isArchived: false });
  if (q.id) filter._id = oid(q.id);
  // A Compare models branch is opened by its id, never listed.
  else filter.compareOf = { $exists: false };
  if (q.projectFilter?.kind === 'unassigned')
    filter.projectId = { $exists: false };
  else if (q.projectFilter) filter.projectId = oid(q.projectFilter.id);
  if (q.search !== undefined) {
    filter.$and = [
      {
        $or: [
          lists.titleMatch(q.search),
          ...(q.contentMatchIds && q.contentMatchIds.length > 0
            ? [{ _id: { $in: oids(q.contentMatchIds) } }]
            : []),
        ],
      },
    ];
  }
  if (q.startDate || q.endDate) {
    const createdAt: Record<string, Date> = {};
    if (q.startDate) createdAt.$gte = q.startDate;
    if (q.endDate) createdAt.$lte = q.endDate;
    filter.createdAt = createdAt;
  }
  if (q.isSharedFilter !== undefined) filter.isShared = q.isSharedFilter;
  if (q.archived === 'notTrue') filter.isArchived = { $ne: true };
  else if (q.archived === 'only')
    Object.assign(filter, { isArchived: true, archivedBy: { $exists: true } });
  if (!(q.id && q.includeTemporary)) filter.isTemporary = { $ne: true };
  const scoped = { ...filter, ...scopeFilter(q.scope) };
  if (
    q.scope.kind === 'chat' &&
    q.shared &&
    !q.owned &&
    q.sharedIncludesAgentChats
  )
    scoped.sessionType = { $in: ['chat', 'agent'] };
  return scoped;
}

/** Agent chats shared with the user (not archived); a status can narrow them. */
export function buildAgentSharedWithMeFilter(q: {
  orgId: string;
  userId: string;
  agentKey: string;
  status?: string;
}): Record<string, unknown> {
  const filter: Record<string, unknown> = {
    sessionType: 'agent',
    agentKey: q.agentKey,
    orgId: oid(q.orgId),
    isDeleted: false,
    isShared: true,
    'sharedWith.userId': q.userId,
    isTemporary: { $ne: true },
  };
  if (q.status) filter.status = q.status;
  filter.isArchived = { $ne: true };
  return filter;
}

const ACTIVE_RUN_WINDOW_MS = 10 * 60 * 1000;
const ACTIVE_RUN_SETTLE_MS = 15_000;
const ACTIVE_RUN_POLL_MS = 250;

const AI_MODEL_FIELDS = [
  'modelKey',
  'modelName',
  'modelProvider',
  'chatMode',
  'modelFriendlyName',
  'reasoningEffort',
] as const;

const SUMMARY_FIELDS = {
  orgId: 1,
  title: 1,
  initiator: 1,
  createdAt: 1,
  isShared: 1,
  sharedWith: 1,
  status: 1,
  failReason: 1,
  // Whose failure the reason tells (`withoutHandOvers`); `summaryOf` leaves it out.
  conversationErrors: { $slice: -1 },
  modelInfo: 1,
  projectId: 1,
  projectVisibility: 1,
  metadata: 1,
  agentKey: 1,
};

/** A message row as it leaves the repository, without what only the store reads. */
const msgOf = (doc: unknown): MessageDto => rows.messageOf(doc);

/** A row just read, as `asOfItsOwner` names it. */
const named = async (
  row: MessageDto,
  orgId: string,
  tx?: Tx | null,
): Promise<MessageDto> =>
  (
    await withTheirOwners([row], orgId, { session: sessionOf(tx ?? undefined) })
  )[0] ?? row;

/** The fields a label is read with: every name a row may store is one of them. */
const LABEL_READ_FIELDS = MESSAGE_LABEL_FIELDS.join(' ');

/** What `listStepsOfRuns` reads: of a step, what `STEP_KEYS` names; below its sub-steps, all of it. */
const STEP_READ_FIELDS = [
  'runId',
  'removedAt',
  'sourcesRead',
  ...STEP_KEYS.map((key) => `parts.${key}`),
  ...STEP_KEYS.map((key) => `parts.parts.${key}`),
  'parts.parts.parts',
].join(' ');

/** Rows read with `LABEL_READ_FIELDS`, as `withTheirOwners` names them. */
const labelRows = async (
  read: readonly object[],
  orgId: string,
): Promise<MessageLabelRow[]> =>
  withTheirOwners(
    read.map((row) => toPlain<MessageLabelRow>(row)),
    orgId,
  );

const toRow = (dto: MessageDto): MessageRow => ({ dto });

/** A session as it leaves the repository: never with its hand-overs. */
const sessionOfDoc = (doc: unknown): ChatSessionDto =>
  withoutHandOvers(toPlain<ChatSessionDto>(doc));

/** A session read with `SUMMARY_FIELDS`, without the error read to judge its `failReason`. */
const summaryOf = (doc: unknown): ChatSessionDto => {
  const session = sessionOfDoc(doc);
  const { conversationErrors: _errors, ...summary } = session;
  return keepEarlierOwners(session, summary as ChatSessionDto);
};

/** What tells who put a file on a row. */
const FILE_ROW_FIELDS = {
  sessionId: 1,
  seq: 1,
  senderId: 1,
  authorUserId: 1,
  requestedBy: 1,
  copied: 1,
} as const;
const QUESTION_FILE_FIELDS = {
  ...FILE_ROW_FIELDS,
  'attachments.recordId': 1,
  filesPutBy: 1,
} as const;

interface FileMessage extends RowAuthorship {
  sessionId: mongoose.Types.ObjectId;
  seq: number;
  attachments?: Array<{ recordId: string }>;
  filesPutBy?: FilePutBy[];
  citations?: Array<{ citationId?: unknown }>;
}

interface FileSession {
  userId: unknown;
  metadata?: Record<string, unknown> | null;
}

/** Chats unlinked from a project per write. */
export const UNLINK_BATCH = 500;

/**
 * A live agent chat in a project, for the start-up move-out. The partial index `agent_chats_in_projects` holds exactly
 * these, by id, so a page reads only them (none, once every agent chat is out of its project).
 */
const AGENT_IN_PROJECT = {
  sessionType: 'agent',
  projectId: { $type: 'objectId' },
  isDeleted: false,
} as const;
const AGENT_IN_PROJECT_FIELDS = {
  _id: 1,
  orgId: 1,
  userId: 1,
  agentKey: 1,
  projectId: 1,
  projectVisibility: 1,
  'sharedWith.userId': 1,
} as const;
interface AgentInProjectRow {
  _id: mongoose.Types.ObjectId;
  orgId: mongoose.Types.ObjectId;
  userId: mongoose.Types.ObjectId;
  agentKey?: string;
  projectId: mongoose.Types.ObjectId;
  projectVisibility?: 'private' | 'project';
  sharedWith?: unknown[];
}
const agentInProjectOf = (row: AgentInProjectRow): AgentSessionInProject => ({
  orgId: String(row.orgId),
  id: String(row._id),
  userId: String(row.userId),
  ...(row.agentKey !== undefined && row.agentKey !== ''
    ? { agentKey: row.agentKey }
    : {}),
  projectId: String(row.projectId),
  ...(row.projectVisibility !== undefined
    ? { projectVisibility: row.projectVisibility }
    : {}),
  hasMembers: (row.sharedWith?.length ?? 0) > 0,
});
const visibilityOf = (v: string | null | undefined): 'private' | 'project' =>
  v === 'project' ? 'project' : 'private';
const sessionTypeOf = (
  t: string | null | undefined,
): 'chat' | 'agent' | null => (t === 'chat' || t === 'agent' ? t : null);

const HANDOVER_BATCH = 10_000;

export class MongoConversationRepository implements ConversationRepository {
  internalSessionFields(): ReadonlySet<string> {
    // The schema's `select: false` paths, the edition's own included.
    return new Set(
      Object.values(ChatSession.schema.paths)
        .filter(
          (type) => (type.options as { select?: unknown }).select === false,
        )
        .map((type) => type.path),
    );
  }

  isConnected(): boolean {
    return (
      (mongoose.connection as mongoose.Connection | undefined)?.readyState ===
      mongoose.ConnectionStates.connected
    );
  }

  async findById(id: string): Promise<ChatSessionDto | null> {
    const doc = await ChatSession.findOne({ _id: id, orgId: ambientOrg() });
    return doc ? sessionOfDoc(doc) : null;
  }

  // ---- sessions: create and read
  async openSession(
    fields: NewSession,
    firstMessage: NewMessage,
    tx?: Tx,
  ): Promise<ChatSessionDto> {
    return inChangeUnit(tx, async (unit) => {
      const saved = await this.createSession(fields, unit);
      // The session was just given its activity: its first message leaves it as given.
      const written = await rows.appendRows(
        saved._id,
        fields.orgId,
        [firstMessage],
        unit,
        false,
        false,
      );
      await this.added(fields.orgId, saved._id, written, unit);
      return saved;
    });
  }

  async createSession(fields: NewSession, tx?: Tx): Promise<ChatSessionDto> {
    // A copy reads its source's switch in the transaction that writes it: no switch turned off in between is lost.
    if (fields.copyOf === undefined) return this.insertSession(fields, tx);
    return inChangeUnit(tx, (unit) => this.insertSession(fields, unit));
  }

  private async insertSession(
    fields: NewSession,
    tx: Tx | undefined,
  ): Promise<ChatSessionDto> {
    const { id, metadata, memoryOn, copyOf, ...rest } = fields;
    // The source first: a copy of a source that cannot be read is refused whatever the copy's own switch.
    const sourceOff =
      copyOf !== undefined && (await memoryOffOf(copyOf, rest.orgId, tx));
    const off = memoryOn === false || sourceOff;
    let saved;
    try {
      saved = await new ChatSession({
        ...rest,
        // Stored only when off: absent means on.
        ...(off && { memoryOn: false }),
        ...(id && { _id: id }),
        ...(metadata && { metadata: new Map(Object.entries(metadata)) }),
      }).save(opts(tx));
    } catch (error) {
      if (id && (error as { code?: unknown }).code === DUPLICATE_KEY) {
        throw new SessionExistsError(id);
      }
      throw error;
    }
    // Read through the repository's own reads only, as on PostgreSQL.
    const { memoryOn: _memoryOn, ...dto } = toPlain<
      ChatSessionDto & { memoryOn?: boolean }
    >(saved);
    return dto;
  }

  async findForTurn(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const doc = await ChatSession.findOne(
      {
        _id: id,
        orgId: actor.orgId,
        isDeleted: false,
        ...scopeFilter(scope),
        ...ownerOrWriter(scope, actor.userId),
      },
      null,
      opts(tx),
    );
    return doc ? sessionOfDoc(doc) : null;
  }

  async findAgentWithAccess(
    id: string,
    agentKey: string,
    actor: SessionActor,
    level: 'read' | 'write',
  ): Promise<ChatSessionDto | null> {
    try {
      const doc = await ChatSession.findOne({
        sessionType: 'agent',
        _id: id,
        agentKey,
        orgId: actor.orgId,
        isDeleted: false,
        $or: [
          { userId: actor.userId },
          {
            isShared: true,
            isArchived: { $ne: true },
            // One entry must carry both the user and the level (separate dotted paths match across entries).
            sharedWith: {
              $elemMatch: {
                userId: actor.userId,
                ...(level === 'write' && { accessLevel: 'write' }),
              },
            },
          },
        ],
      });
      return doc ? sessionOfDoc(doc) : null;
    } catch (error: unknown) {
      logger.error('Error validating agent conversation access', {
        conversationId: id,
        agentKey,
        userId: actor.userId,
        accessLevel: level,
        error: error instanceof Error ? error.message : String(error),
      });
      // A malformed id can match nothing; any other failure is not "not found".
      if (error instanceof mongoose.Error.CastError) return null;
      throw error;
    }
  }

  async findOwnedByInitiator(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
  ): Promise<ChatSessionDto | null> {
    const doc = await ChatSession.findOne({
      _id: id,
      orgId: actor.orgId,
      userId: actor.userId,
      initiator: actor.userId,
      isDeleted: false,
      ...scopeFilter(scope),
    });
    return doc ? sessionOfDoc(doc) : null;
  }

  async findLive(
    scope: SessionScope,
    id: string,
    orgId: string,
    tx?: Tx,
    lookup: SessionLookup = {},
  ): Promise<ChatSessionDto | null> {
    if (!mongoose.isValidObjectId(id)) return null;
    const doc = await ChatSession.findOne(
      liveFilter(scope, id, orgId, lookup),
      lookup.editionFields ?? null,
      tx ? opts(tx) : {},
    );
    return doc ? sessionOfDoc(doc) : null;
  }

  async findDetail(
    scope: SessionScope,
    id: string,
    orgId: string,
    lookup: SessionLookup = {},
  ): Promise<SessionDetailDto | null> {
    if (!mongoose.isValidObjectId(id)) return null;
    const row = await ChatSession.findOne(liveFilter(scope, id, orgId, lookup))
      .select(DETAIL_FIELDS)
      .lean()
      .exec();
    if (!row) return null;
    // A session written before change stamps has no `rev` yet.
    const detail = toPlain<Omit<SessionDetailDto, 'rev'> & { rev?: number }>(
      row,
    );
    return withoutHandOvers({ ...detail, rev: detail.rev ?? 0 });
  }

  async renameSession(
    scope: SessionScope,
    id: string,
    orgId: string,
    title: string,
    tx?: Tx,
    lookup: SessionLookup = {},
  ): Promise<ChatSessionDto | null> {
    if (!mongoose.isValidObjectId(id)) return null;
    // One `$set`: a load-and-save would write back the defaults Mongoose filled in on load over a concurrent bump.
    const doc = await ChatSession.findOneAndUpdate(
      liveFilter(scope, id, orgId, lookup),
      { $set: { title }, $inc: { rev: 1 } },
      // A rename is no activity: the chat keeps its `updatedAt`.
      { returnDocument: 'after', session: sessionOf(tx), timestamps: false },
    );
    return doc ? sessionOfDoc(doc) : null;
  }

  async softDeleteGranted(
    id: string,
    orgId: string,
    by: string,
    opts_: { bumpAcl?: boolean },
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    if (!mongoose.isValidObjectId(id)) return null;
    return inChangeUnit(tx, (unit) =>
      this.softDeleteGrantedIn(id, orgId, by, opts_, unit),
    );
  }

  private async softDeleteGrantedIn(
    id: string,
    orgId: string,
    by: string,
    opts_: { bumpAcl?: boolean },
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    const session = sessionOf(tx);
    const now = Date.now();
    const updated = await ChatSession.findOneAndUpdate(
      { _id: id, orgId, isDeleted: false, ...scopeFilter({ kind: 'chat' }) },
      {
        // `deletedAt` dates the delete for the purge that follows it
        $set: {
          isDeleted: true,
          deletedBy: by,
          lastActivityAt: now,
          deletedAt: now,
        },
        ...(opts_.bumpAcl && { $inc: { aclVersion: 1 } }),
      },
      {
        returnDocument: 'after',
        session,
        runValidators: true,
        // The access version is the access policy's field, not the default schema's.
        ...(opts_.bumpAcl && { strict: false }),
      },
    );
    if (!updated) return null;
    await this.sessionsChanged(orgId, 'session.deleted', [id], tx);
    const messages = await ChatSessionMessage.find(
      { sessionId: id, orgId },
      { citations: 1 },
      { session },
    ).lean();
    const citationIds = messages.flatMap((msg) =>
      (msg.citations ?? []).flatMap((c) =>
        c.citationId ? [String(c.citationId)] : [],
      ),
    );
    if (citationIds.length > 0) {
      await Citation.updateMany(
        { _id: { $in: oids(citationIds) }, orgId, isDeleted: false },
        { $set: { isDeleted: true, deletedBy: by } },
        { session },
      );
    }
    // Deletion bookkeeping is not part of the session's response shape (the PostgreSQL store never returns it).
    const { deletedAt: _deletedAt, ...deleted } = toPlain<
      ChatSessionDto & { deletedAt?: number }
    >(updated);
    return { session: withoutHandOvers(deleted), citationIds };
  }

  async applyEditionUpdate(
    scope: SessionScope,
    id: string,
    orgId: string,
    update: EditionSessionUpdate,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    if (!mongoose.isValidObjectId(id)) return null;
    return inChangeUnit(tx, async (unit) => {
      const doc = await ChatSession.findOneAndUpdate(
        { _id: id, orgId, isDeleted: false, ...kindFilter(scope) },
        update,
        {
          returnDocument: 'after',
          session: sessionOf(unit),
          runValidators: true,
        },
      );
      if (!doc) return null;
      await this.sessionsChanged(orgId, 'session.updated', [id], unit);
      return sessionOfDoc(doc);
    });
  }

  async findOwned(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const doc = await ChatSession.findOne(
      {
        _id: id,
        orgId: actor.orgId,
        userId: actor.userId,
        isDeleted: false,
        ...scopeFilter(scope),
      },
      null,
      tx ? opts(tx) : {},
    );
    return doc ? sessionOfDoc(doc) : null;
  }

  async listForksOf(
    scope: SessionScope,
    sourceId: string,
    actor: SessionActor,
  ): Promise<ChatSessionDto[]> {
    const docs = await ChatSession.find({
      orgId: actor.orgId,
      userId: actor.userId,
      isDeleted: false,
      isArchived: { $ne: true },
      'metadata.forkedFromConversationId': sourceId,
      ...scopeFilter(scope),
    })
      .select(SUMMARY_FIELDS)
      .sort({ createdAt: 1 })
      .limit(50);
    return docs.map((d) => summaryOf(d));
  }

  async findForShare(
    id: string,
    actor: SessionActor,
    scope: SessionScope = { kind: 'chat' },
  ): Promise<ChatSessionDto | null> {
    const doc = await ChatSession.findOne({
      _id: id,
      orgId: actor.orgId,
      userId: actor.userId,
      isDeleted: false,
      initiator: actor.userId, // Only initiator can share
      ...scopeFilter(scope),
    });
    return doc ? sessionOfDoc(doc) : null;
  }

  async findForUnshare(
    id: string,
    actor: SessionActor,
    scope: SessionScope = { kind: 'chat' },
  ): Promise<ChatSessionDto | null> {
    const doc = await ChatSession.findOne({
      _id: id,
      orgId: actor.orgId,
      isDeleted: false,
      initiator: actor.userId, // Only initiator can unshare
      ...scopeFilter(scope),
    });
    return doc ? sessionOfDoc(doc) : null;
  }

  async findGranted(
    scope: SessionScope,
    id: string,
    orgId: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    // In a transaction, a concurrent write to the row is a write conflict and the unit retries with a fresh read.
    const doc = await ChatSession.findOne(
      { _id: id, orgId, isDeleted: false, ...scopeFilter(scope) },
      null,
      { session: sessionOf(tx) },
    );
    return doc ? sessionOfDoc(doc) : null;
  }

  async findDeletable(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const doc = await ChatSession.findOne(
      {
        _id: id,
        userId: actor.userId,
        orgId: actor.orgId,
        isDeleted: false,
        sessionType: 'chat',
        $or: initiatorOrWriter(actor.userId),
      },
      undefined,
      tx ? { session: sessionOf(tx) } : undefined,
    );
    return doc ? sessionOfDoc(doc) : null;
  }

  async findArchivable(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    if (scope.kind === 'chat') {
      // Read outside the transaction, as before.
      const doc = await ChatSession.findOne({
        _id: id,
        userId: actor.userId,
        orgId: actor.orgId,
        isDeleted: false,
        sessionType: 'chat',
        $or: initiatorOrWriter(actor.userId),
      });
      return doc ? sessionOfDoc(doc) : null;
    }
    const doc = await ChatSession.findOne(
      {
        _id: id,
        userId: actor.userId,
        orgId: actor.orgId,
        agentKey: scope.agentKey,
        isDeleted: false,
        sessionType: 'agent',
      },
      null,
      { session: sessionOf(tx) },
    );
    return doc ? sessionOfDoc(doc) : null;
  }

  async findForFeedback(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const query =
      scope.kind === 'chat'
        ? {
            _id: id,
            orgId: actor.orgId,
            isDeleted: false,
            sessionType: 'chat',
            $or: [
              { initiator: actor.userId },
              { isShared: true, 'sharedWith.userId': actor.userId },
            ],
          }
        : {
            _id: id,
            orgId: actor.orgId,
            userId: actor.userId,
            agentKey: scope.agentKey,
            isDeleted: false,
            sessionType: 'agent',
          };
    const doc = await ChatSession.findOne(
      asQueryFilter<IChatSessionDocument>(query),
      null,
      opts(tx),
    );
    return doc ? sessionOfDoc(doc) : null;
  }

  async findVisibleSummary(
    q: SessionListQuery,
  ): Promise<SessionSummary | null> {
    const row = await ChatSession.findOne(buildSessionFilter(q))
      .select(SUMMARY_FIELDS)
      .lean()
      .exec();
    return row ? summaryOf(row) : null;
  }

  async listSessions(q: SessionListQuery): Promise<SessionPage> {
    const filter = buildSessionFilter(q);
    const [rows, total] = await Promise.all([
      lists.rowsInOrder(
        filter,
        withTiebreak(q.sort),
        q,
        q.omitSharedWith ? '-__v -sharedWith -isPinned' : '-__v',
      ),
      ChatSession.countDocuments(asQueryFilter<IChatSessionDocument>(filter)),
    ]);
    return { rows: rows.map(sessionOfDoc), total };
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
    const filter = buildAgentSharedWithMeFilter(q);
    const rows = await lists.rowsInOrder(
      filter,
      withTiebreak(q.sort),
      q,
      '-__v -sharedWith',
    );
    return rows.map(sessionOfDoc);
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
    const orgOid = oid(q.orgId);
    const userOid = oid(q.userId);
    const titleOrContentMatch = {
      $or: [
        lists.titleMatch(q.escapedSearch),
        ...(q.contentMatchIds.length > 0
          ? [{ _id: { $in: oids(q.contentMatchIds) } }]
          : []),
      ],
    };
    const assistantAccessPredicate: Record<string, unknown> = {
      sessionType: 'chat',
      $or: [
        { userId: userOid },
        { $and: [{ 'sharedWith.userId': userOid }, { isShared: true }] },
      ],
    };
    const agentAccessPredicate: Record<string, unknown> = {
      sessionType: 'agent',
      userId: userOid,
    };
    if (q.deletedAgentKeys !== null)
      agentAccessPredicate.agentKey = { $nin: q.deletedAgentKeys };
    const baseFilter = {
      orgId: orgOid,
      isDeleted: false,
      isArchived: true,
      archivedBy: { $exists: true },
      compareOf: { $exists: false },
      isTemporary: { $ne: true },
      $and: [titleOrContentMatch],
    };
    const [rows, assistantCount, agentCount] = await Promise.all([
      ChatSession.aggregate([
        {
          $match: {
            ...baseFilter,
            $or: [assistantAccessPredicate, agentAccessPredicate],
          },
        },
        {
          $addFields: {
            source: {
              $cond: [{ $eq: ['$sessionType', 'agent'] }, 'agent', 'assistant'],
            },
          },
        },
        { $sort: { lastActivityAt: -1, _id: -1 } },
        { $skip: q.skip },
        { $limit: q.limit },
        { $project: { __v: 0, nextSeq: 0, sessionType: 0 } },
      ]),
      ChatSession.countDocuments({
        ...baseFilter,
        ...assistantAccessPredicate,
      }),
      ChatSession.countDocuments({ ...baseFilter, ...agentAccessPredicate }),
    ]);
    return {
      rows: toPlain<ArchivedSearchResult['rows']>(rows).map(withoutHandOvers),
      assistantCount,
      agentCount,
    };
  }

  listArchivedAgentGroups(
    q: Parameters<ConversationRepository['listArchivedAgentGroups']>[0],
  ): Promise<{ groups: AgentArchiveGroup[]; totalAgents: number }> {
    return lists.archivedAgentGroups(q);
  }

  listConversationUnion(
    q: Parameters<ConversationRepository['listConversationUnion']>[0],
  ): ReturnType<ConversationRepository['listConversationUnion']> {
    return lists.listConversationUnion(q);
  }

  listConversations(
    q: ConversationListQuery,
  ): Promise<{ rows: ChatSessionDto[]; total: number }> {
    return lists.listConversations(q);
  }

  findContentCandidates(
    q: Parameters<ConversationRepository['findContentCandidates']>[0],
    escapedSearch: string,
    limits: ContentSearchLimits,
  ): Promise<ContentCandidates> {
    return lists.findContentCandidates(q, escapedSearch, limits);
  }

  async findIdsByContent(
    orgId: string,
    userId: string,
    escapedSearch: string,
    limit = 10000,
  ): Promise<ContentMatches> {
    if (!mongoose.isValidObjectId(userId)) return { ids: [], truncated: false };
    const owner = oid(userId);
    // Their newest chats, one more than the cap, so a list of chats cut short reports itself too.
    const own = await ChatSession.find({ orgId: oid(orgId), userId: owner })
      .sort({ lastActivityAt: -1, _id: -1 })
      .limit(limit + 1)
      .select('_id')
      .lean()
      .exec();
    if (own.length === 0) return { ids: [], truncated: false };
    const searched = own.slice(0, limit).map((row) => row._id);
    const handed = await handedOverChats(searched, orgId);
    const matching = {
      orgId: oid(orgId),
      sessionId: { $in: searched },
      // A row with no author is the owner's of its time (`notAnEarlierOwners`).
      authorUserId: { $in: [owner, null] },
      requestedBy: { $in: [owner, null] },
      senderId: { $in: [owner, null] },
      ...notAnEarlierOwners(owner, handed),
      ...NOT_REMOVED,
      messageType: { $ne: 'tool_call' },
      ...lists.wordsMatch(escapedSearch),
    };
    const rows = await ChatSessionMessage.aggregate<{
      _id: mongoose.Types.ObjectId;
    }>([
      {
        $match: { ...matching, $nor: [UNNAMED_FAILURE] },
      },
      { $group: { _id: '$sessionId' } },
      // One more than asked for tells whether the search was cut short.
      { $limit: limit + 1 },
    ]);
    // A failed run that names no one is its turn's, so whose it is is read apart.
    const failed = await ChatSessionMessage.find(
      asQueryFilter<IChatSessionMessageDocument>({
        ...matching,
        ...UNNAMED_FAILURE,
      }),
      { sessionId: 1, seq: 1, messageType: 1 },
    )
      .sort({ _id: -1 })
      .limit(limit + 1)
      .lean()
      .exec();
    const ids = new Set(rows.map((r) => String(r._id)));
    for (const { sessionId } of await withoutOthersTurns(
      failed,
      owner,
      orgId,
      handed,
    ))
      ids.add(String(sessionId));
    return {
      ids: [...ids].slice(0, limit),
      truncated:
        ids.size > limit || failed.length > limit || own.length > limit,
    };
  }

  async listVisibleSummaries(
    orgId: string,
    userId: string,
    ids: string[],
    accessibleProjectIds: string[],
    scope?: ListScope,
  ): Promise<VisibleSummaryRow[]> {
    const userObjectId = oid(userId);
    const want = ids.filter((id) => mongoose.isValidObjectId(id));
    if (scope) {
      if (want.length === 0) return [];
      const sessions = await ChatSession.find(
        asQueryFilter<IChatSessionDocument>({
          $and: [
            lists.scopeFilter(orgId, userId, scope, false),
            { _id: { $in: oids(want) } },
            // An archived chat is listed only where the archive can open it: for its owner, and for people an
            // assistant chat is shared with.
            {
              $or: [
                { isArchived: { $ne: true } },
                { userId: userObjectId },
                {
                  sessionType: { $ne: 'agent' },
                  // a member row counts only while the chat is shared, as it does for opening it
                  isShared: true,
                  'sharedWith.userId': userObjectId,
                },
              ],
            },
            // A Compare models branch is opened by its id, never listed.
            { compareOf: { $exists: false } },
          ],
        }),
        {
          _id: 1,
          title: 1,
          sessionType: 1,
          agentKey: 1,
          projectId: 1,
          isArchived: 1,
        },
      ).lean();
      return toPlain<VisibleSummaryRow[]>(sessions);
    }
    const sessions = await ChatSession.find(
      {
        _id: { $in: oids(ids) },
        orgId: oid(orgId),
        isDeleted: { $ne: true },
        compareOf: { $exists: false },
        isTemporary: { $ne: true },
        $or: [
          { userId: userObjectId },
          {
            $and: [
              { isShared: true },
              { 'sharedWith.userId': userObjectId },
              // Archiving an agent chat takes it away from the people it was shared with.
              {
                $or: [
                  { sessionType: { $ne: 'agent' } },
                  { isArchived: { $ne: true } },
                ],
              },
            ],
          },
          ...(accessibleProjectIds.length > 0
            ? [
                {
                  projectId: { $in: oids(accessibleProjectIds) },
                  projectVisibility: 'project' as const,
                  // Project members cannot open an archived chat.
                  isArchived: { $ne: true },
                },
              ]
            : []),
        ],
      },
      {
        _id: 1,
        title: 1,
        sessionType: 1,
        agentKey: 1,
        projectId: 1,
        isArchived: 1,
      },
    ).lean();
    return toPlain<VisibleSummaryRow[]>(sessions);
  }

  async listByProject(q: {
    orgId: string;
    projectId: string;
    userId: string;
    skip: number;
    limit: number;
  }): Promise<SessionPage> {
    const filter = {
      orgId: oid(q.orgId),
      projectId: oid(q.projectId),
      isDeleted: false,
      compareOf: { $exists: false },
      isTemporary: { $ne: true },
      $or: [{ userId: oid(q.userId) }, { projectVisibility: 'project' }],
    };
    const [rows, total] = await Promise.all([
      ChatSession.find(asQueryFilter<IChatSessionDocument>(filter))
        .sort({ lastActivityAt: -1, _id: -1 })
        .skip(q.skip)
        .limit(q.limit)
        .select('-__v')
        .lean()
        .exec(),
      ChatSession.countDocuments(asQueryFilter<IChatSessionDocument>(filter)),
    ]);
    return { rows: rows.map(sessionOfDoc), total };
  }

  async countByProject(
    orgId: string,
    userId: string,
    projectIds: string[],
    scope?: ListScope,
  ): Promise<Map<string, number>> {
    if (projectIds.length === 0) return new Map();
    const counts = await ChatSession.aggregate<{
      _id: mongoose.Types.ObjectId;
      count: number;
    }>([
      {
        // `$match` skips the casting `find` does, so the guard's filter is cast here.
        $match: ChatSession.where({
          $and: [
            scope
              ? lists.scopeFilter(orgId, userId, scope)
              : {
                  isDeleted: false,
                  isTemporary: { $ne: true },
                  $or: [
                    { userId: oid(userId) },
                    { projectVisibility: 'project' },
                  ],
                },
            { orgId: oid(orgId) },
            { projectId: { $in: oids(projectIds) } },
            // As the project's chat list: an archived chat is in Archived chats.
            { isArchived: false },
            // A Compare models branch is opened by its id, never listed.
            { compareOf: { $exists: false } },
          ],
        }).cast() as Record<string, unknown>,
      },
      { $group: { _id: '$projectId', count: { $sum: 1 } } },
    ]);
    return new Map(counts.map((c) => [c._id.toString(), c.count]));
  }

  async listBranches(
    orgId: string,
    parentId: string,
    userId: string | undefined,
    tx?: Tx,
  ): Promise<ChatSessionDto[]> {
    const rows = await ChatSession.find(
      {
        compareOf: oid(parentId),
        orgId: oid(orgId),
        ...(userId !== undefined && { userId: oid(userId) }),
        isDeleted: false,
      },
      null,
      opts(tx),
    )
      .sort({ _id: 1 })
      .lean()
      .exec();
    return rows.map(sessionOfDoc);
  }

  async listStaleBranches(
    orgId: string,
    userId: string,
    beforeMs: number,
  ): Promise<ChatSessionDto[]> {
    const rows = await ChatSession.find({
      compareOf: { $exists: true },
      orgId: oid(orgId),
      userId: oid(userId),
      // Last touched, not created: a branch kept open for a day is still live. A branch never run has no activity yet.
      $or: [
        { lastActivityAt: { $lt: beforeMs } },
        { lastActivityAt: null, createdAt: { $lt: new Date(beforeMs) } },
      ],
    })
      .lean()
      .exec();
    return rows.map(sessionOfDoc);
  }

  async discardBranches(
    orgId: string,
    parentId: string,
    ids?: string[],
    tx?: Tx,
  ): Promise<void> {
    const branches = await ChatSession.find(
      {
        compareOf: oid(parentId),
        orgId: oid(orgId),
        ...(ids && { _id: { $in: oids(ids) } }),
      },
      { _id: 1 },
      opts(tx),
    )
      .lean()
      .exec();
    for (const branch of branches) {
      await this.discardSession(String(branch._id), orgId, tx);
    }
  }

  /**
   * The cascade of a parent's delete or archive. Branches are hidden everywhere, so one left behind by a failure here
   * is invisible, and it must not fail (or abort the transaction of) the delete itself.
   */
  private async discardBranchesQuietly(
    orgId: string,
    parentId: string,
    tx?: Tx,
  ): Promise<void> {
    try {
      await this.discardBranches(orgId, parentId, undefined, tx);
    } catch (error) {
      logger.warn('Could not remove the Compare branches of a conversation', {
        parentId,
        error: error instanceof Error ? error.message : String(error),
      });
    }
  }

  async unlinkProject(projectId: string, tx?: Tx): Promise<string[]> {
    // In batches, so a project with thousands of chats stays well inside a transaction's time limit. Each batch writes
    // only the chats still linked to the project, and returns exactly those.
    const linked = { projectId: oid(projectId), orgId: ambientOrg() };
    const session = sessionOf(tx);
    const ids: string[] = [];
    for (;;) {
      const batch = (
        await ChatSession.find(linked, { _id: 1 }, { session })
          .limit(UNLINK_BATCH)
          .lean()
      ).map((r) => String(r._id));
      if (batch.length === 0) return ids;
      if (session === undefined) {
        // No transaction holds the batch: one conditional write per chat, so each id returned is one this call unlinked
        // (a chat moved meanwhile is neither written nor reported, whatever happens to it after).
        for (const id of batch) {
          const unlinked = await inChangeUnit(undefined, async (unit) => {
            const one = await ChatSession.updateOne(
              { _id: oid(id), ...linked },
              { $unset: { projectId: '', projectVisibility: '' } },
              opts(unit),
            );
            if (one.modifiedCount !== 1) return false;
            await this.sessionsChanged(
              String(linked.orgId),
              'session.project',
              [id],
              unit,
            );
            return true;
          });
          if (unlinked) ids.push(id);
        }
        continue;
      }
      await this.sessionsChanged(
        String(linked.orgId),
        'session.project',
        batch,
        tx,
      );
      const { modifiedCount } = await ChatSession.updateMany(
        { _id: { $in: oids(batch) }, ...linked },
        { $unset: { projectId: '', projectVisibility: '' } },
        { session },
      );
      // The transaction holds what the batch read: every chat of it is still linked when written.
      if (modifiedCount !== batch.length) {
        throw new Error(
          'A project unlink wrote fewer chats than its batch read',
        );
      }
      ids.push(...batch);
    }
  }

  async bumpAclVersion(orgId: string, ids: string[], tx?: Tx): Promise<void> {
    if (ids.length === 0) return;
    await ChatSession.updateMany(
      { orgId: oid(orgId), _id: { $in: oids(ids) } },
      { $inc: { aclVersion: 1 } },
      { strict: false, ...opts(tx) },
    );
  }

  async unlinkFromProject(
    orgId: string,
    sessionId: string,
    projectId: string,
  ): Promise<void> {
    await inChangeUnit(undefined, async (unit) => {
      const one = await ChatSession.updateOne(
        { _id: oid(sessionId), orgId: oid(orgId), projectId: oid(projectId) },
        { $unset: { projectId: '', projectVisibility: '' } },
        opts(unit),
      );
      if (one.modifiedCount === 1)
        await this.sessionsChanged(orgId, 'session.project', [sessionId], unit);
    });
  }

  // ---- sessions: change
  async recordRunState(
    id: string,
    change: RunStateChange,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const conversation = await ChatSession.findOne(
      { _id: id, orgId: ambientOrg() },
      null,
      opts(tx),
    );
    if (!conversation) return null;
    if (change.status !== undefined) conversation.status = change.status;
    if (change.failReason === null) conversation.failReason = undefined;
    else if (change.failReason !== undefined)
      conversation.failReason = change.failReason;
    if (change.modelInfo) {
      for (const field of AI_MODEL_FIELDS) {
        const value: unknown = change.modelInfo[field];
        if (value !== undefined && value !== null) {
          (conversation.modelInfo as unknown as Record<string, unknown>)[
            field
          ] = value;
        }
      }
    }
    if (change.lastActivityAt !== undefined)
      conversation.lastActivityAt = change.lastActivityAt;
    if (change.title !== undefined) conversation.title = change.title;
    if (change.appendError) {
      if (!conversation.conversationErrors)
        conversation.conversationErrors = [];
      conversation.conversationErrors.push({
        message: change.appendError.message,
        errorType: change.appendError.errorType,
        timestamp: new Date(),
        messageId: change.appendError.messageId,
        stack: change.appendError.stack,
        metadata: change.appendError.metadata,
      });
    }
    const saved = await conversation.save(opts(tx));
    return sessionOfDoc(saved);
  }

  async patchTurnSession(
    id: string,
    orgId: string,
    patch: TurnSessionPatch,
    tx?: Tx,
  ): Promise<boolean> {
    const $set: Record<string, unknown> = {};
    if (patch.lastActivityAt !== undefined)
      $set.lastActivityAt = patch.lastActivityAt;
    if (patch.title !== undefined) $set.title = patch.title;
    if (patch.status !== undefined) $set.status = patch.status;
    if (patch.failReason !== undefined) $set.failReason = patch.failReason;
    if (patch.failedRunBy !== undefined) $set.failedRunBy = patch.failedRunBy;
    for (const field of AI_MODEL_FIELDS) {
      const value: unknown = patch.modelInfo?.[field];
      if (value !== undefined && value !== null) {
        $set[`modelInfo.${field}`] = value;
      }
    }
    const error = patch.appendError && {
      ...patch.appendError,
      timestamp: new Date(),
    };
    const result = await ChatSession.updateOne(
      {
        ...(patch.leaseRunId !== undefined && {
          'activeRun.runId': patch.leaseRunId,
        }),
        ...(patch.onlyIfIdleSince !== undefined && {
          status: CONVERSATION_STATUS.INPROGRESS,
          lastActivityAt: { $lte: patch.onlyIfIdleSince },
        }),
        _id: id,
        orgId,
        isDeleted: false,
      },
      {
        $set,
        ...(patch.clearFailReason && { $unset: { failReason: 1 } }),
        ...(error && {
          $push: {
            conversationErrors: {
              $each: [error],
              $slice: -MAX_CONVERSATION_ERRORS,
            },
          },
        }),
      },
      // A schema without `activeRun` (no edition keeps leases) would drop the lease condition and write anyway: kept, it
      // matches nothing there.
      {
        ...opts(tx),
        ...(patch.leaseRunId !== undefined && { strictQuery: false }),
      },
    );
    return result.matchedCount > 0;
  }

  async setTitle(
    id: string,
    title: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const conv = await ChatSession.findOne(
      { _id: id, orgId: ambientOrg() },
      null,
      tx ? opts(tx) : {},
    );
    if (!conv) return null;
    conv.title = title;
    await conv.save(tx ? (opts(tx) ?? {}) : {});
    return sessionOfDoc(conv);
  }

  async replaceTitle(
    sessionId: string,
    orgId: string,
    expected: string,
    title: string,
    tx?: Tx,
  ): Promise<boolean> {
    if (
      !mongoose.isValidObjectId(sessionId) ||
      !mongoose.isValidObjectId(orgId)
    ) {
      return false;
    }
    const result = await ChatSession.updateOne(
      asQueryFilter<IChatSessionDocument>({
        _id: oid(sessionId),
        orgId: oid(orgId),
        title: expected,
      }),
      // Readers learn of a change by `rev`, a rename too.
      { $set: { title }, $inc: { rev: 1 } },
      // Not an edit of the chat, so `updatedAt` stays.
      { ...opts(tx), timestamps: false },
    ).exec();
    return result.modifiedCount > 0;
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
    if (!mongoose.isValidObjectId(id)) return null;
    const updateObject: Record<string, unknown> = { ...patch.aclBump };
    if (patch.isShared !== undefined) updateObject.isShared = patch.isShared;
    updateObject.sharedWith = patch.sharedWith;
    // An undefined value is dropped from an update, so the link is unset explicitly.
    if (patch.clearShareLink) updateObject.$unset = { shareLink: 1 };
    // Merged with the access policy's own `$inc`, never in place of it: both counters move.
    if (patch.expectedRev !== undefined)
      updateObject.$inc = {
        ...(updateObject.$inc as Record<string, unknown> | undefined),
        rev: 1,
      };
    const orgId = orgOfCall(patch.orgId);
    return inChangeUnit(tx, async (unit) => {
      const target = {
        _id: id,
        ...kindFilter(scope),
        isDeleted: false,
        orgId,
        // Only while the chat is at the counter read: a chat stored before the counter has none, which reads as 0.
        ...(patch.expectedRev !== undefined && {
          rev: patch.expectedRev === 0 ? { $in: [0, null] } : patch.expectedRev,
        }),
      };
      for (let attempt = 1; ; attempt += 1) {
        const before = (await ChatSession.findOne(
          { _id: id, orgId },
          { isShared: 1, sharedWith: 1, shareLink: 1 },
          { ...opts(unit), lean: true },
        )) as Parameters<typeof sharingOf>[0] | null;
        // Written only while the sharing is as read, so the notice and the answer are this write's own: on a standalone
        // server a share that landed in between would otherwise be overwritten unseen, and an unshare after it tell nobody.
        const updated = await ChatSession.findOneAndUpdate(
          asQueryFilter<IChatSessionDocument>({
            ...target,
            isShared: before?.isShared ?? null,
            shareLink: before?.shareLink ?? null,
            // The rows as stored, compared uncast: the query cast would give each an `_id` and drop fields the
            // schema does not declare (an edition's), and then never match.
            $expr: {
              $eq: [
                { $ifNull: ['$sharedWith', null] },
                { $literal: before?.sharedWith ?? null },
              ],
            },
          }),
          updateObject,
          {
            returnDocument: 'after',
            session: sessionOf(unit),
            runValidators: true,
          },
        );
        if (updated) {
          const saved = sessionOfDoc(updated);
          // Shared as it already was: nobody can read it who could not before, so there is no change to tell.
          if (sharingOf(before ?? {}) !== sharingOf(saved))
            await this.sessionsChanged(orgId, 'session.sharing', [id], unit);
          return saved;
        }
        // Gone, past the counter read, or changed under each try: nothing is written, and the caller says so.
        if (!before || attempt >= SHARE_WRITE_ATTEMPTS) return null;
      }
    });
  }

  async setArchived(
    scope: SessionScope,
    id: string,
    orgId: string,
    archived: { by: string } | null,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    if (!mongoose.isValidObjectId(id)) return null;
    // Archiving takes a chat from its project, and an agent chat from the people it is shared with: who can read it changes.
    const updated = await inChangeUnit(tx, (unit) =>
      this.setArchivedIn(scope, id, orgId, archived, unit),
    );
    // After the archive commits, the caller's unit included, and outside it: a failed cleanup must not take it back.
    if (updated && archived)
      await afterCommit(sessionOf(tx), () =>
        this.discardBranchesQuietly(updated.orgId, id),
      );
    return updated;
  }

  private async setArchivedIn(
    scope: SessionScope,
    id: string,
    orgId: string,
    archived: { by: string } | null,
    tx: Tx | undefined,
  ): Promise<ChatSessionDto | null> {
    const set = archived
      ? {
          isArchived: true,
          archivedBy: archived.by,
          lastActivityAt: Date.now(),
        }
      : { isArchived: false, archivedBy: null, lastActivityAt: Date.now() };
    const updated = await ChatSession.findOneAndUpdate(
      {
        _id: id,
        orgId,
        ...kindFilter(scope),
        isDeleted: false,
        // Only from the other state: of two concurrent requests, the second changes nothing.
        isArchived: archived ? { $ne: true } : true,
      },
      // An archived chat is out of the list; restoring it must not bring back a pin the owner no longer remembers.
      archived && scope.kind === 'chat'
        ? { $set: set, $unset: { isPinned: 1 } }
        : { $set: set },
      { returnDocument: 'after', session: sessionOf(tx), runValidators: true },
    ).exec();
    if (updated)
      await this.sessionsChanged(orgId, 'session.visibility', [id], tx);
    return updated ? sessionOfDoc(updated) : null;
  }

  async discardSession(
    id: string,
    orgId: string,
    tx?: Tx,
    { onlyDeleted = false }: { onlyDeleted?: boolean } = {},
  ): Promise<{ sessions: number; messages: number }> {
    return inChangeUnit(tx, async (unit) => {
      const removed = await this.discardSessionIn(id, orgId, unit, onlyDeleted);
      if (removed.sessions + removed.messages > 0)
        await this.sessionsChanged(orgId, 'session.deleted', [id], unit);
      return removed;
    });
  }

  private async discardSessionIn(
    id: string,
    orgId: string,
    tx: Tx | undefined,
    onlyDeleted: boolean,
  ): Promise<{ sessions: number; messages: number }> {
    if (
      onlyDeleted &&
      !(await ChatSession.exists({ _id: id, orgId, isDeleted: true }).session(
        sessionOf(tx) ?? null,
      ))
    )
      return { sessions: 0, messages: 0 };
    const cited = await ChatSessionMessage.find(
      { sessionId: id, orgId, 'citations.0': { $exists: true } },
      { citations: 1 },
      opts(tx),
    ).lean();
    // row-writer-exempt: removes a fork that failed half-way, or an erased chat; nobody reads it again
    const messages = await ChatSessionMessage.deleteMany(
      { sessionId: id, orgId },
      opts(tx),
    );
    await this.dropCitations(orgId, citationIdsOf(cited), tx);
    const sessions = await ChatSession.deleteOne(
      { _id: id, orgId, ...(onlyDeleted ? { isDeleted: true } : {}) },
      opts(tx),
    );
    if (mongoose.isValidObjectId(id) && mongoose.isValidObjectId(orgId)) {
      await ChatAnswerClosure.deleteMany(
        { orgId: oid(orgId), sessionId: oid(id) },
        opts(tx),
      );
    }
    return {
      sessions: sessions.deletedCount,
      messages: messages.deletedCount,
    };
  }

  async hardDeleteTemporary(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    return inChangeUnit(tx, (unit) =>
      this.hardDeleteTemporaryIn(id, actor, unit),
    );
  }

  private async hardDeleteTemporaryIn(
    id: string,
    actor: SessionActor,
    tx: Tx | undefined,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    const session = await ChatSession.findOne(
      {
        _id: id,
        orgId: actor.orgId,
        userId: actor.userId,
        isTemporary: true,
        isDeleted: { $ne: true },
      },
      null,
      opts(tx),
    );
    if (!session) return null;
    const dto = sessionOfDoc(session);
    const messages = await ChatSessionMessage.find(
      { sessionId: id, orgId: actor.orgId },
      { citations: 1 },
      opts(tx),
    ).lean();
    const citationIds = messages.flatMap((msg) =>
      (msg.citations ?? []).map((citation) => String(citation.citationId)),
    );
    // Only the citations no other chat names, as every other path drops them (`dropCitations`).
    const gone = await unusedCitationIds(citationIds, (wanted) =>
      this.citationIdsInUse(actor.orgId, wanted, { exceptSession: id }, tx),
    );
    if (gone.length > 0) {
      // Citations carry their org only in metadata (a top-level `orgId` is stripped by strictQuery and pins nothing).
      await Citation.deleteMany(
        { _id: { $in: oids(gone) }, 'metadata.orgId': actor.orgId },
        opts(tx),
      );
      await dropVerificationsOf(actor.orgId, gone, opts(tx));
    }
    // row-writer-exempt: a purged temporary chat's rows go with it; nobody reads them again
    await ChatSessionMessage.deleteMany(
      { sessionId: id, orgId: actor.orgId },
      opts(tx),
    );
    await ChatSession.deleteOne({ _id: id, orgId: actor.orgId }, opts(tx));
    await this.sessionsChanged(actor.orgId, 'session.deleted', [id], tx);
    return { session: dto, citationIds };
  }

  async listExpiredTemporary(
    now: Date,
    after: ExpiredTemporaryCursor | null,
    limit: number,
  ): Promise<ExpiredTemporaryDto[]> {
    if (limit <= 0 || (after !== null && !validIds(after.id))) return [];
    const from = after === null ? null : new Date(after.expiresAt);
    const rows = await ChatSession.find({
      isTemporary: true,
      isDeleted: { $ne: true },
      expiresAt: { $lte: now },
      ...(after !== null && from !== null
        ? {
            $or: [
              { expiresAt: { $gt: from } },
              { expiresAt: from, _id: { $gt: oid(after.id) } },
            ],
          }
        : {}),
    })
      .select('_id orgId userId expiresAt')
      .sort({ expiresAt: 1, _id: 1 })
      .limit(limit)
      .lean<
        Array<{
          _id: unknown;
          orgId: unknown;
          userId: unknown;
          expiresAt: Date;
        }>
      >()
      .exec();
    return rows.map((r) => ({
      id: String(r._id),
      expiresAt: r.expiresAt.getTime(),
      orgId: String(r.orgId),
      userId: String(r.userId),
    }));
  }

  async setPinned(
    id: string,
    actor: SessionActor,
    pinned: boolean,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const updated = await ChatSession.findOneAndUpdate(
      {
        _id: id,
        userId: actor.userId,
        orgId: actor.orgId,
        initiator: actor.userId,
        isDeleted: false,
        ...(pinned ? { isArchived: false } : {}),
        ...scopeFilter({ kind: 'chat' }),
      },
      // Unpinning removes the field: a stored `false` would sort ahead of rows without it in a descending sort.
      pinned ? { $set: { isPinned: true } } : { $unset: { isPinned: 1 } },
      // Pinning is not an edit of the chat, so it must not change `updatedAt`.
      { returnDocument: 'after', timestamps: false, session: sessionOf(tx) },
    ).exec();
    return updated ? sessionOfDoc(updated) : null;
  }

  async softDelete(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    const deleted = await inChangeUnit(tx, (unit) =>
      this.softDeleteIn(id, actor, unit),
    );
    // After the delete commits, the caller's unit included, and outside it: a failed cleanup must not take it back.
    if (deleted)
      await afterCommit(sessionOf(tx), () =>
        this.discardBranchesQuietly(actor.orgId, id),
      );
    return deleted;
  }

  private async softDeleteIn(
    id: string,
    actor: SessionActor,
    tx: Tx | undefined,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null> {
    const session = sessionOf(tx);
    const conversation = await this.findDeletable(id, actor, tx);
    if (!conversation) throw new NotFoundError('Conversation not found');

    const now = Date.now();
    const updatedConversation = await ChatSession.findOneAndUpdate(
      { _id: id, orgId: actor.orgId, sessionType: 'chat' },
      {
        $set: {
          isDeleted: true,
          deletedBy: actor.userId,
          lastActivityAt: now,
          deletedAt: now,
        },
      },
      { returnDocument: 'after', session, runValidators: true },
    );
    if (!updatedConversation)
      throw new InternalServerError('Failed to delete conversation');
    await this.sessionsChanged(actor.orgId, 'session.deleted', [id], tx);

    const sessionMessages = await ChatSessionMessage.find(
      { sessionId: id, orgId: actor.orgId },
      { citations: 1 },
      { session: session || undefined },
    ).lean();
    const citationIds = sessionMessages
      .filter((msg) => msg.citations?.length)
      .flatMap((msg) => msg.citations?.map((citation) => citation.citationId));

    if (citationIds.length > 0) {
      await Citation.updateMany(
        {
          _id: { $in: citationIds as mongoose.Types.ObjectId[] },
          orgId: actor.orgId,
          isDeleted: false,
        },
        { $set: { isDeleted: true, deletedBy: actor.userId } },
        { session: session || undefined },
      );
    }
    return {
      session: sessionOfDoc(updatedConversation),
      citationIds: citationIds.map(String),
    };
  }

  async softDeleteAgent(
    id: string,
    orgId: string,
    userId: string,
    agentKey: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    if (!mongoose.isValidObjectId(id)) return null;
    return inChangeUnit(tx, async (unit) => {
      const saved = await this.softDeleteAgentIn(
        id,
        orgId,
        userId,
        agentKey,
        unit,
      );
      if (saved)
        await this.sessionsChanged(orgId, 'session.deleted', [id], unit);
      return saved;
    });
  }

  private async softDeleteAgentIn(
    id: string,
    orgId: string,
    userId: string,
    agentKey: string,
    tx: Tx | undefined,
  ): Promise<ChatSessionDto | null> {
    const now = Date.now();
    // One conditional write: a retried or concurrent delete matches nothing once the first has written.
    const updated = await ChatSession.findOneAndUpdate(
      {
        _id: id,
        orgId,
        isDeleted: false,
        ...scopeFilter({ kind: 'agent', agentKey }),
      },
      {
        $set: {
          isDeleted: true,
          deletedBy: userId,
          lastActivityAt: now,
          deletedAt: now,
        },
      },
      { returnDocument: 'after', session: sessionOf(tx) },
    );
    if (!updated) return null;
    // Deletion bookkeeping is not part of the session's response shape (the PostgreSQL store never returns it).
    const { deletedAt: _deletedAt, ...saved } = toPlain<
      ChatSessionDto & { deletedAt?: number }
    >(updated, { json: true });
    return withoutHandOvers(saved);
  }

  async softDeleteByAgent(
    orgId: string,
    agentKey: string,
    deletedBy: string | null,
    tx?: Tx,
    keep: readonly string[] = [],
  ): Promise<number> {
    if (!agentKey) return 0;
    const kept = keep.filter((id) => validIds(id)).map((id) => oid(id));
    return this.softDeleteWhere(
      {
        orgId: oid(orgId),
        agentKey,
        ...(kept.length > 0 && { _id: { $nin: kept } }),
      },
      deletedBy,
      tx,
    );
  }

  async softDeleteProjectSessions(
    orgId: string,
    projectId: string,
    deletedBy: string,
    tx?: Tx,
  ): Promise<string[]> {
    if (!validIds(orgId, projectId)) return [];
    // Not "none taken": the caller would mark the project deleted and leave its chats live.
    if (!validIds(deletedBy)) {
      throw new InternalServerError('A project delete needs the deleting user');
    }
    const scope = { orgId: oid(orgId), projectId: oid(projectId) };
    // The write's own stamp, read back: a session deleted before it, or moved out of the project before it, has another.
    const deletedAt = Date.now();
    // A write that changed none took none, though another delete by the same user may share its millisecond.
    // shortcut: two deletes that each take some chats in the same millisecond both read all of them back; a per-write marker field would fix it.
    if ((await this.softDeleteWhere(scope, deletedBy, tx, deletedAt)) === 0) {
      return [];
    }
    const rows = await ChatSession.find(
      { ...scope, isDeleted: true, deletedBy: oid(deletedBy), deletedAt },
      { _id: 1 },
      opts(tx),
    ).lean();
    return rows.map((r) => String(r._id));
  }

  async softDeleteByProject(
    orgId: string,
    projectId: string,
    deletedBy: string | null,
    tx?: Tx,
  ): Promise<number> {
    if (!validIds(projectId)) return 0;
    return this.softDeleteWhere(
      { orgId: oid(orgId), projectId: oid(projectId) },
      deletedBy,
      tx,
    );
  }

  async softDeleteByOwner(
    orgId: string,
    userId: string,
    deletedAt: number,
    keep: readonly string[] = [],
  ): Promise<number> {
    if (!validIds(orgId, userId)) return 0;
    return this.softDeleteWhere(
      {
        orgId: oid(orgId),
        userId: oid(userId),
        ...(keep.length > 0 ? { _id: { $nin: oids([...keep]) } } : {}),
      },
      null,
      undefined,
      deletedAt,
    );
  }

  private async softDeleteWhere(
    filter: Record<string, unknown>,
    deletedBy: string | null,
    tx?: Tx,
    deletedAt?: number,
  ): Promise<number> {
    return inChangeUnit(tx, async (unit) => {
      const now = Date.now();
      const live = { ...filter, isDeleted: { $ne: true } };
      const ids = (
        await ChatSession.find(live, { _id: 1 }, opts(unit)).lean()
      ).map((r) => String(r._id));
      // Only the chats read: each one deleted then has its change row, also on a standalone server, where a chat that
      // matches only after the read would otherwise be deleted unnamed.
      const result = await ChatSession.updateMany(
        {
          ...live,
          // with the caller's own condition on the id, when it has one (the chats an agent delete keeps)
          _id: {
            ...((live as { _id?: Record<string, unknown> })._id ?? {}),
            $in: oids(ids),
          },
        },
        {
          $set: {
            isDeleted: true,
            ...(deletedBy ? { deletedBy: oid(deletedBy) } : {}),
            lastActivityAt: now,
            deletedAt: deletedAt ?? now,
          },
        },
        opts(unit),
      );
      await this.sessionsChanged(
        String(filter.orgId),
        'session.deleted',
        ids,
        unit,
      );
      return result.modifiedCount;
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
    const update = link
      ? {
          $set: {
            projectId: oid(link.projectId),
            projectVisibility: link.projectVisibility,
          },
        }
      : { $unset: { projectId: '', projectVisibility: '' } };
    const orgId = ambientOrg();
    return inChangeUnit(undefined, async (unit) => {
      const updated = await ChatSession.findOneAndUpdate(
        { _id: id, orgId, ...scopeFilter(scope) },
        update,
        { returnDocument: 'after', session: sessionOf(unit) },
      );
      if (!updated) return null;
      await this.sessionsChanged(String(orgId), 'session.project', [id], unit);
      return sessionOfDoc(updated);
    });
  }

  async setProjectVisibility(
    scope: SessionScope,
    id: string,
    visibility: 'private' | 'project',
  ): Promise<ChatSessionDto | null> {
    const orgId = ambientOrg();
    return inChangeUnit(undefined, async (unit) => {
      const updated = await ChatSession.findOneAndUpdate(
        { _id: id, orgId, ...scopeFilter(scope) },
        { $set: { projectVisibility: visibility } },
        { returnDocument: 'after', session: sessionOf(unit) },
      );
      if (!updated) return null;
      await this.sessionsChanged(
        String(orgId),
        'session.visibility',
        [id],
        unit,
      );
      return sessionOfDoc(updated);
    });
  }

  // ---- run lease
  /**
   * Claims the thread for a new run in one atomic update, so two requests that
   * arrive together cannot both start one. Reads and writes without a session on
   * purpose: inside a transaction snapshot the status would never change.
   */
  async reserveRun(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    settleMs: number = ACTIVE_RUN_SETTLE_MS,
    lookup: Pick<SessionLookup, 'editionFilter'> = {},
  ): Promise<RunReservation | null> {
    const filter = {
      // First, so that nothing in it takes the place of a condition below.
      ...(lookup.editionFilter ?? scopeFilter(scope)),
      _id: id,
      orgId: orgOfCall(actor.orgId),
      isDeleted: false,
      ...ownerOrWriter(scope, actor.userId),
    };
    const deadline = Date.now() + settleMs;
    const runId = randomUUID();
    for (;;) {
      const now = Date.now();
      const previous = await ChatSession.findOneAndUpdate(
        {
          $and: [
            filter,
            {
              $or: [
                { status: { $ne: CONVERSATION_STATUS.INPROGRESS } },
                { lastActivityAt: null },
                { lastActivityAt: { $lte: now - ACTIVE_RUN_WINDOW_MS } },
              ],
            },
          ],
        },
        {
          $set: {
            status: CONVERSATION_STATUS.INPROGRESS,
            lastActivityAt: now,
            activeRunId: runId,
          },
        },
        { returnDocument: 'before' },
      )
        .select('status')
        .lean();
      if (previous) {
        const was = String(previous.status ?? CONVERSATION_STATUS.COMPLETE);
        return {
          sessionId: String(previous._id),
          runId,
          previousStatus:
            was === CONVERSATION_STATUS.INPROGRESS
              ? CONVERSATION_STATUS.FAILED
              : was,
        };
      }
      const exists = await ChatSession.findOne(filter).select('_id').lean();
      if (!exists) return null;
      if (Date.now() >= deadline) {
        throw new ConflictError(
          'A response is still being generated for this conversation. Wait for it to finish, or stop it, then send your message again.',
        );
      }
      await new Promise((resolve) => setTimeout(resolve, ACTIVE_RUN_POLL_MS));
    }
  }

  async releaseRun(r: RunReservation): Promise<void> {
    await ChatSession.findOneAndUpdate(
      {
        _id: r.sessionId,
        orgId: ambientOrg(),
        status: CONVERSATION_STATUS.INPROGRESS,
        activeRunId: r.runId,
      },
      { $set: { status: r.previousStatus } },
    ).lean();
  }

  async holdRun(
    r: Pick<RunReservation, 'sessionId' | 'runId'>,
    tx?: Tx,
  ): Promise<boolean> {
    const held = await ChatSession.updateOne(
      { _id: r.sessionId, orgId: ambientOrg(), activeRunId: r.runId },
      { $set: { lastActivityAt: Date.now() } },
      { ...opts(tx), timestamps: false },
    );
    return held.matchedCount === 1;
  }

  async touchRun(id: string, runId?: string): Promise<void> {
    await ChatSession.updateOne(
      {
        _id: id,
        orgId: ambientOrg(),
        status: CONVERSATION_STATUS.INPROGRESS,
        ...(runId ? { activeRunId: runId } : {}),
      },
      { $set: { lastActivityAt: Date.now() } },
      { timestamps: false },
    );
  }

  async listIdleRuns(
    since: number,
    until: number,
    limit: number,
  ): Promise<IdleRunSession[]> {
    const rows = await ChatSession.find(
      asQueryFilter<IChatSessionDocument>({
        lastActivityAt: { $gte: since, $lte: until },
        status: CONVERSATION_STATUS.INPROGRESS,
        isDeleted: { $ne: true },
        harnessVersion: { $exists: false },
        'activeRun.runId': { $exists: false },
      }),
      { _id: 1, orgId: 1, userId: 1, lastActivityAt: 1 },
      // The schema has no `activeRun`; without this its condition would be dropped.
      { strictQuery: false },
    )
      .sort({ lastActivityAt: 1 })
      .limit(Math.max(1, limit))
      .read('primary')
      .lean()
      .exec();
    return rows.map((r) => ({
      orgId: String(r.orgId),
      id: String(r._id),
      userId: String(r.userId),
      lastActivityAt: Number(r.lastActivityAt),
    }));
  }

  // ---- messages: the row writer (`row-writer/mongo.ts`) stamps every write
  async appendMessages(
    sessionId: string,
    orgId: string,
    messages: NewMessage[],
    tx?: Tx,
    opts?: RowWriteOptions,
  ): Promise<MessageDto[]> {
    if (messages.length === 0) return [];
    return inChangeUnit(tx, async (unit) => {
      const written = await rows.appendRows(
        sessionId,
        orgId,
        messages,
        unit,
        opts?.sealed,
        opts?.keepActivity !== true,
      );
      await this.added(orgId, sessionId, written, unit);
      return written;
    });
  }

  /** The change row of rows just appended to `sessionId`. */
  private async added(
    orgId: string,
    sessionId: string,
    written: readonly MessageDto[],
    tx: Tx | undefined,
  ): Promise<void> {
    await appendChanges(
      [
        {
          orgId,
          sessionId,
          kind: 'messages.added',
          messageIds: written.map((m) => m._id),
        },
      ],
      sessionOf(tx),
    );
  }

  /** One change row per session of `ids`, naming no message. */
  private async sessionsChanged(
    orgId: string,
    kind: ConversationChangeKind,
    ids: readonly string[],
    tx: Tx | undefined,
  ): Promise<void> {
    await appendChanges(sessionChanges(orgId, kind, ids), sessionOf(tx));
  }

  async replaceMessage(
    messageId: string,
    orgId: string,
    newContent: NewMessage,
    tx?: Tx,
    opts?: RowWriteOptions,
  ): Promise<MessageDto | null> {
    return inChangeUnit(tx, async (unit) => {
      // The citations only the replaced version named go once it is replaced (`dropCitations`).
      let previous: string[] = [];
      const text = { changed: false };
      const replaced = await rows.replaceRow(
        messageId,
        orgId,
        newContent,
        unit,
        opts?.sealed,
        (ids, changed, said) => {
          previous = ids;
          text.changed = changed || said;
        },
      );
      if (replaced) {
        if (text.changed) await this.rewritten(orgId, replaced, unit);
        const keep = new Set(citationIdsOf([newContent]));
        await this.dropCitations(
          orgId,
          previous.filter((id) => !keep.has(id)),
          unit,
        );
      }
      return replaced && named(replaced, orgId, unit);
    });
  }

  private async rewritten(
    orgId: string,
    row: MessageDto,
    tx: Tx | undefined,
  ): Promise<void> {
    await appendChanges(
      changesOfRows(orgId, 'messages.rewritten', [
        { sessionId: row.sessionId, messageId: row._id },
      ]),
      sessionOf(tx),
    );
  }

  async retireMessages(
    sessionId: string,
    orgId: string,
    messageIds: readonly string[],
    removedBy?: string,
    tx?: Tx,
  ): Promise<number> {
    return inChangeUnit(tx, async (unit) => {
      const { retired, citationIds, ids } = await rows.retireRows(
        sessionId,
        orgId,
        messageIds,
        removedBy,
        unit,
      );
      if (retired === 0) return 0;
      await appendChanges(
        changesOfRows(
          orgId,
          'messages.removed',
          ids.map((messageId) => ({ sessionId, messageId })),
        ),
        sessionOf(unit),
      );
      // A retired row names no citation any more: those no other message names go, as a deleted row's do.
      await this.dropCitations(orgId, citationIds, unit);
      return retired;
    });
  }

  async reserveChangeRevs(
    sessionId: string,
    orgId: string,
    k: number,
    tx?: Tx,
  ): Promise<number> {
    return rows.reserveChangeRevs(sessionId, k, tx, orgId);
  }

  /** Deletes the citations of dropped or replaced rows that no message names any more (`unusedCitationIds`). */
  private async dropCitations(
    orgId: string,
    ids: string[],
    tx?: Tx,
  ): Promise<void> {
    const gone = await unusedCitationIds(ids, (wanted) =>
      this.citationIdsInUse(orgId, wanted, {}, tx),
    );
    if (gone.length === 0) return;
    // Citations carry their org only in metadata; it still pins the delete to the org.
    await Citation.deleteMany(
      { _id: { $in: oids(gone) }, 'metadata.orgId': orgId },
      opts(tx),
    );
    await dropVerificationsOf(orgId, gone, opts(tx));
  }

  async deleteMessages(
    messageIds: string[],
    orgId: string,
    tx?: Tx,
    sessionId?: string,
  ): Promise<number> {
    if (messageIds.length === 0) return 0;
    return inChangeUnit(tx, async (unit) => {
      const filter = {
        _id: { $in: messageIds },
        orgId,
        ...(sessionId ? { sessionId } : {}),
      };
      const found = await ChatSessionMessage.find(
        filter,
        { sessionId: 1, citations: 1 },
        opts(unit),
      ).lean();
      if (found.length === 0) return 0;
      // row-writer-exempt: a compare adopt removes the owner's own later rows in their own chat (refused in shared chats)
      const result = await ChatSessionMessage.deleteMany(
        { ...filter, _id: { $in: found.map((r) => r._id) } },
        opts(unit),
      );
      await appendChanges(
        changesOfRows(
          orgId,
          'messages.removed',
          found.map((r) => ({
            sessionId: String(r.sessionId),
            messageId: String(r._id),
          })),
        ),
        sessionOf(unit),
      );
      await this.dropCitations(orgId, citationIdsOf(found), unit);
      return result.deletedCount;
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
    return inChangeUnit(tx, async (unit) => {
      const told = { changed: false };
      const updated = await rows.rewriteQuestion(
        messageId,
        orgId,
        sessionId,
        content,
        files,
        unit,
        (changed) => (told.changed = changed),
        writer,
      );
      if (updated && told.changed) await this.rewritten(orgId, updated, unit);
      return updated && named(updated, orgId, unit);
    });
  }

  async whoPutQuestionFiles(
    orgId: string,
    sessionId: string,
    messageId: string,
    tx?: Tx,
  ): Promise<FilePutBy[]> {
    if (!validIds(orgId, sessionId, messageId)) return [];
    const session = sessionOf(tx) ?? null;
    // One after the other: a transaction's reads can't run side by side.
    const question = await ChatSessionMessage.findOne(
      {
        _id: messageId,
        orgId,
        sessionId,
        messageType: 'user_query',
        ...NOT_REMOVED,
      },
      QUESTION_FILE_FIELDS,
    )
      .session(session)
      .lean<FileMessage>();
    const chat = await ChatSession.findOne(
      { _id: sessionId, orgId },
      { userId: 1, [`metadata.${HANDED_OVER}`]: 1 },
    )
      .session(session)
      .lean<FileSession>();
    return question && chat
      ? whoPutFiles(question, {
          ownerId: String(chat.userId),
          handedOver: chat.metadata?.[HANDED_OVER],
        })
      : [];
  }

  async appendFeedback(
    messageId: string,
    orgId: string,
    feedback: unknown,
    tx?: Tx,
  ): Promise<MessageDto | null> {
    const updated = await rows.putFeedback(messageId, orgId, feedback, tx);
    return updated && named(updated, orgId, tx);
  }

  async markAnswerActed(
    messageId: string,
    orgId: string,
    tx?: Tx,
  ): Promise<void> {
    await rows.putActed(messageId, orgId, tx);
  }

  async listMessageLabels(
    orgId: string,
    messageIds: string[],
  ): Promise<Map<string, MessageLabelRow>> {
    const out = new Map<string, MessageLabelRow>();
    const ids = [...new Set(messageIds)].filter((id) =>
      mongoose.isValidObjectId(id),
    );
    if (ids.length === 0 || !mongoose.isValidObjectId(orgId)) return out;
    // A turn reads this for every answer of its chat: only what the reader check reads comes back. Naming a field
    // returns it even where the schema hides it (the label, the consent) and nothing where the schema lacks it.
    const rows = await ChatSessionMessage.find({
      _id: { $in: oids(ids) },
      orgId: oid(orgId),
    })
      .select(LABEL_READ_FIELDS)
      .lean()
      .exec();
    for (const row of await labelRows(rows, orgId)) out.set(row._id, row);
    return out;
  }

  async listAnswerClosures(
    orgId: string,
    keys: string[],
  ): Promise<Map<string, AnswerClosureDoc>> {
    const out = new Map<string, AnswerClosureDoc>();
    const wanted = [...new Set(keys)].filter(
      (k) => typeof k === 'string' && k !== '',
    );
    if (wanted.length === 0 || !mongoose.isValidObjectId(orgId)) return out;
    const docs = await ChatAnswerClosure.find({
      _id: { $in: wanted },
      orgId: oid(orgId),
    })
      .lean()
      .exec();
    for (const doc of docs) {
      out.set(doc._id, {
        _id: doc._id,
        orgId: String(doc.orgId),
        ...(doc.sessionId && { sessionId: String(doc.sessionId) }),
        rowId: doc.rowId,
        ver: doc.ver,
        rev: doc.rev,
        self: doc.self,
        add: doc.add,
        chain: doc.chain,
        folded: doc.folded,
        size: doc.size,
        spans: doc.spans,
        pub: doc.pub,
        shares: doc.shares,
        digest: doc.digest,
        at: doc.at,
      });
    }
    return out;
  }

  async saveAnswerClosures(
    orgId: string,
    closures: AnswerClosureDoc[],
  ): Promise<void> {
    if (closures.length === 0 || !mongoose.isValidObjectId(orgId)) return;
    const org = oid(orgId);
    const ops: Parameters<typeof ChatAnswerClosure.bulkWrite>[0] = closures
      .filter((c) => c.orgId === orgId)
      .map((c) => ({
        replaceOne: {
          filter: { _id: c._id, orgId: org },
          replacement: {
            _id: c._id,
            orgId: org,
            ...(c.sessionId !== undefined &&
              mongoose.isValidObjectId(c.sessionId) && {
                sessionId: oid(c.sessionId),
              }),
            rowId: c.rowId,
            ver: c.ver,
            rev: c.rev,
            self: c.self,
            add: c.add,
            chain: c.chain,
            folded: c.folded,
            size: c.size,
            spans: c.spans,
            pub: c.pub,
            shares: c.shares,
            digest: c.digest,
            at: c.at,
          },
          upsert: true,
        },
      }));
    await ChatAnswerClosure.bulkWrite(ops, { ordered: false });
  }

  async listShareMarks(
    orgId: string,
    sessionIds: string[],
  ): Promise<ShareMarkRow[]> {
    const sessions = [...new Set(sessionIds)].filter((id) =>
      mongoose.isValidObjectId(id),
    );
    if (sessions.length === 0 || !mongoose.isValidObjectId(orgId)) return [];
    const scope = { orgId: oid(orgId), sessionId: { $in: oids(sessions) } };
    // One branch per kind of share, each read from its own partial index.
    const rows = await ChatSessionMessage.find(
      asQueryFilter<IChatSessionMessageDocument>({
        $or: [
          { ...scope, consent: { $type: 'object' } },
          { ...scope, 'labelHistory.consent': { $type: 'object' } },
        ],
      }),
    )
      .select({
        _id: 1,
        sessionId: 1,
        labelVer: 1,
        consent: 1,
        'labelHistory.ver': 1,
        'labelHistory.consent': 1,
      })
      .lean()
      .exec();
    return rows.map((row) => {
      const plain = row as unknown as {
        _id: unknown;
        sessionId: unknown;
        labelVer?: string;
        consent?: unknown;
        labelHistory?: Array<{ ver?: unknown; consent?: unknown }>;
      };
      return {
        _id: String(plain._id),
        sessionId: String(plain.sessionId),
        ...(typeof plain.labelVer === 'string' && { labelVer: plain.labelVer }),
        ...(plain.consent !== undefined && { consent: plain.consent }),
        ...(Array.isArray(plain.labelHistory) && {
          labelHistory: plain.labelHistory,
        }),
      };
    });
  }

  async listMessagesOfRuns(
    orgId: string,
    sessionIds: string[],
    runIds: string[],
  ): Promise<MessageLabelRow[]> {
    const sessions = [...new Set(sessionIds)].filter((id) =>
      mongoose.isValidObjectId(id),
    );
    const runs = [...new Set(runIds)].filter(
      (id) => typeof id === 'string' && id !== '',
    );
    if (
      sessions.length === 0 ||
      runs.length === 0 ||
      !mongoose.isValidObjectId(orgId)
    ) {
      return [];
    }
    const rows = await ChatSessionMessage.find(
      asQueryFilter<IChatSessionMessageDocument>({
        orgId: oid(orgId),
        sessionId: { $in: oids(sessions) },
        messageType: { $in: ['bot_response', 'error'] },
        $or: [
          { runId: { $in: runs } },
          { 'labelHistory.runId': { $in: runs } },
          // A row saved without a lease names its run only in its steps (`runIdOfRow`).
          { 'parts.runId': { $in: runs } },
        ],
      }),
    )
      .select(LABEL_READ_FIELDS)
      .lean()
      .exec();
    return labelRows(rows, orgId);
  }

  async listStepsOfRuns(
    orgId: string,
    sessionId: string,
    runIds: string[],
  ): Promise<RunStepsRow[]> {
    if (
      runIds.length === 0 ||
      !mongoose.isValidObjectId(orgId) ||
      !mongoose.isValidObjectId(sessionId)
    )
      return [];
    const rows = await ChatSessionMessage.find(
      asQueryFilter<IChatSessionMessageDocument>({
        orgId: oid(orgId),
        sessionId: oid(sessionId),
        messageType: { $in: ['bot_response', 'error'] },
        runId: { $in: runIds },
      }),
    )
      .select(STEP_READ_FIELDS)
      .lean<
        Array<{
          runId: string;
          removedAt?: Date | null;
          parts?: unknown[];
          sourcesRead?: unknown;
        }>
      >()
      .exec();
    return rows.map(({ runId, removedAt, parts, sourcesRead }) => ({
      runId,
      removed: removedAt != null,
      ...(parts != null && { parts }),
      ...(sourcesRead != null && { sourcesRead }),
    }));
  }

  async listLabelledAnswers(
    orgId: string,
    sessionId: string,
    maxSeq: number,
  ): Promise<LabelledAnswerRow[]> {
    if (
      !mongoose.isValidObjectId(orgId) ||
      !mongoose.isValidObjectId(sessionId)
    )
      return [];
    const besideLabel = (list: string): object => ({
      $cond: [{ $eq: [{ $ifNull: ['$label', null] }, null] }, '$$REMOVE', list],
    });
    const rows = await ChatSessionMessage.find(
      asQueryFilter<IChatSessionMessageDocument>({
        orgId: oid(orgId),
        sessionId: oid(sessionId),
        seq: { $lte: maxSeq },
        messageType: { $in: ['bot_response', 'error'] },
      }),
    )
      .select({
        _id: 0,
        seq: 1,
        labelVer: 1,
        label: 1,
        sourcesRead: besideLabel('$sourcesRead'),
        sourcesGiven: besideLabel('$sourcesGiven'),
      })
      .sort({ seq: 1 })
      .lean()
      .exec();
    return rows.map((row) => toPlain<LabelledAnswerRow>(row));
  }

  async findOpeningMessage(
    sessionId: string,
    orgId: string,
    tx?: Tx,
  ): Promise<OpeningMessageDto | null> {
    if (
      !mongoose.isValidObjectId(sessionId) ||
      !mongoose.isValidObjectId(orgId)
    ) {
      return null;
    }
    // Removed or not: a title made from it keeps it.
    const row = await ChatSessionMessage.findOne(
      asQueryFilter<IChatSessionMessageDocument>({
        sessionId: oid(sessionId),
        orgId: oid(orgId),
        messageType: { $in: ['user_query', 'note'] },
      }),
      { _id: 0, content: 1, appliedFilters: 1 },
      opts(tx),
    )
      .sort({ seq: 1 })
      .lean<Partial<OpeningMessageDto>>()
      .exec();
    return row
      ? {
          content: row.content ?? '',
          ...(row.appliedFilters && { appliedFilters: row.appliedFilters }),
        }
      : null;
  }

  async findMessage(
    sessionId: string,
    orgId: string,
    messageId: string,
    tx?: Tx,
    rowFilter: EditionRowFilter = {},
  ): Promise<MessageDto | null> {
    const doc = await ChatSessionMessage.findOne(
      { ...rowFilter, _id: messageId, sessionId, orgId, ...NOT_REMOVED },
      null,
      opts(tx),
    );
    return doc ? named(msgOf(doc), orgId, tx) : null;
  }

  /** `limit <= 0` is an empty page: Mongo's own `.limit(0)` means no limit. */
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
      neverHandedOver?: boolean;
      afterSeq?: number;
      maxSeq?: number;
      messageTypes?: readonly string[];
      rowFilter?: EditionRowFilter;
    },
    tx?: Tx,
  ): Promise<MessageRow[]> {
    const {
      orgId,
      skip = 0,
      limit,
      withCitations = false,
      order = 'asc',
      withLabels = false,
      withSenders = false,
      neverHandedOver = false,
      afterSeq,
      maxSeq,
      rowFilter = {},
    } = q;
    if (limit !== undefined && limit <= 0) return [];
    let query = ChatSessionMessage.find(
      asQueryFilter<IChatSessionMessageDocument>({
        ...rowFilter,
        ...NOT_REMOVED,
        ...(q.messageTypes && { messageType: { $in: [...q.messageTypes] } }),
        sessionId,
        orgId,
        ...(afterSeq !== undefined || maxSeq !== undefined
          ? {
              seq: {
                ...(afterSeq !== undefined && { $gt: afterSeq }),
                ...(maxSeq !== undefined && { $lte: maxSeq }),
              },
            }
          : {}),
      }),
    ).sort({
      seq: order === 'desc' ? -1 : 1,
    });
    if (withLabels)
      query = query.select('+label +carriedThread') as typeof query;
    if (skip) query = query.skip(skip);
    if (limit !== undefined) query = query.limit(limit);
    if (withCitations) {
      query = query.populate({
        path: 'citations.citationId',
        model: 'citation',
        select: '-__v',
      });
    }
    const session = sessionOf(tx);
    if (session) query = query.session(session);
    const rows = await query.lean().exec();
    const messages = rows.map((row) => ({
      ...msgOf(row),
      // Selected with the labels alone, and left out of every other row that leaves the store.
      ...(row.carriedThread && { carriedThread: true as const }),
    }));
    if (neverHandedOver) return messages.map(toRow);
    return (
      await withTheirOwners(messages, orgId, {
        session,
        withSender: withSenders,
      })
    ).map(toRow);
  }

  async listMessagesOfSessions(
    sessionIds: string[],
    q: { orgId: string; withCitations?: boolean; places?: SessionPlaces[] },
  ): Promise<Map<string, MessageRow[]>> {
    const out = new Map<string, MessageRow[]>();
    if (sessionIds.length === 0 || q.places?.length === 0) return out;
    let query = ChatSessionMessage.find({
      sessionId: { $in: sessionIds },
      orgId: q.orgId,
      ...NOT_REMOVED,
      ...(q.places && {
        $or: q.places.map(({ sessionId, fromSeq, toSeq }) => ({
          sessionId,
          seq: { $gte: fromSeq, $lte: toSeq },
        })),
      }),
    }).sort({ seq: 1 });
    if (q.withCitations) {
      query = query.populate({
        path: 'citations.citationId',
        model: 'citation',
        select: '-__v',
      });
    }
    const rows = await query.lean().exec();
    for (const dto of await withTheirOwners(rows.map(msgOf), q.orgId)) {
      const bucket = out.get(dto.sessionId) ?? [];
      bucket.push(toRow(dto));
      out.set(dto.sessionId, bucket);
    }
    return out;
  }

  async listArtifactMarkerContents(
    sessionId: string,
    orgId: string,
    lastSeq: number,
    rowFilter: EditionRowFilter = {},
  ): Promise<string[]> {
    const rows = await ChatSessionMessage.find(
      {
        ...rowFilter,
        sessionId,
        orgId,
        seq: { $lte: lastSeq },
        ...NOT_REMOVED,
        content: { $regex: '::artifact\\[' },
      },
      {
        content: 1,
        senderId: 1,
        authorUserId: 1,
        requestedBy: 1,
        copied: 1,
        seq: 1,
      },
    )
      .sort({ seq: 1 })
      .lean();
    const session = await ChatSession.findOne(
      { _id: sessionId, orgId },
      { userId: 1 },
    ).lean();
    const chat = (await handedOverChats([sessionId], orgId)).get(sessionId);
    const others = chat === undefined ? [] : placesOfOthers(chat);
    // The owner's own turns only (`writerOf`), checked here: a name in the query would replace one the row filter holds.
    return rows
      .filter((row) => {
        const writer = writerOf(row);
        return writer === null
          ? !others.some((p) => row.seq > p.after && row.seq <= p.upTo)
          : writer === String(session?.userId);
      })
      .map((row) => {
        const { content } = row as { content?: unknown };
        return typeof content === 'string' ? content : '';
      });
  }

  async countMessages(
    sessionId: string,
    orgId: string,
    opts: { rowFilter?: EditionRowFilter; maxSeq?: number } = {},
  ): Promise<number> {
    return ChatSessionMessage.countDocuments({
      ...opts.rowFilter,
      sessionId,
      orgId,
      ...(opts.maxSeq !== undefined && { seq: { $lte: opts.maxSeq } }),
      ...NOT_REMOVED,
    });
  }

  async findLatestQuestionBefore(
    sessionId: string,
    orgId: string,
    at: Date,
  ): Promise<string | null> {
    const q = await ChatSessionMessage.findOne(
      { sessionId, orgId, messageType: 'user_query', createdAt: { $lte: at } },
      { _id: 1 },
    )
      .sort({ createdAt: -1, seq: -1 })
      .lean();
    return q ? String(q._id) : null;
  }

  async findAnswers(
    sessionId: string,
    orgId: string,
    questionIds: string[],
  ): Promise<Map<string, string>> {
    const out = new Map<string, string>();
    const ids = questionIds
      .slice(0, MAX_ANSWER_LOOKUP)
      .filter((id) => mongoose.isValidObjectId(id));
    if (ids.length === 0) return out;
    const questions = await ChatSessionMessage.find(
      { _id: { $in: ids }, sessionId, orgId, messageType: 'user_query' },
      { _id: 1, seq: 1 },
    ).lean();
    for (const q of questions) {
      const next = await ChatSessionMessage.findOne(
        {
          sessionId,
          orgId,
          messageType: { $in: ['user_query', 'bot_response'] },
          seq: { $gt: q.seq },
        },
        { _id: 1, messageType: 1 },
      )
        .sort({ seq: 1 })
        .lean();
      if (next?.messageType === 'bot_response')
        out.set(String(q._id), String(next._id));
    }
    return out;
  }

  async listAttachmentsAndCitedRecords(
    sessionId: string,
  ): Promise<AttachmentsAndCitedRecords[]> {
    const rows = await ChatSessionMessage.find(
      { sessionId, orgId: ambientOrg() },
      {
        messageType: 1,
        senderId: 1,
        authorUserId: 1,
        requestedBy: 1,
        filesPutBy: 1,
        attachments: 1,
        citations: 1,
      },
    )
      .populate({
        path: 'citations.citationId',
        model: 'citation',
        select: 'metadata.recordId metadata.connector',
      })
      .lean();
    return toPlain<AttachmentsAndCitedRecords[]>(rows);
  }

  // ---- answer shares
  addShareRequest(
    row: AnswerRowRef,
    labelVer: string | undefined,
    request: ShareRequestDto,
    share: AnswerConsentDto | null,
    tx?: Tx,
  ): Promise<boolean> {
    return answerShares.addShareRequest(row, labelVer, request, share, tx);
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
    return answerShares.closeShareRequests(row, asks, tx);
  }

  setAnswerConsent(
    row: AnswerRowRef,
    share: NewAnswerShare,
    tx?: Tx,
  ): Promise<string[] | null> {
    return answerShares.setAnswerConsent(row, share, tx);
  }

  changeAnswerConsent(
    row: AnswerRowRef,
    change: AnswerConsentChange,
    tx?: Tx,
  ): Promise<boolean> {
    return answerShares.changeAnswerConsent(row, change, tx);
  }

  clearAnswerConsent(
    row: AnswerRowRef,
    onlyBy?: string,
    tx?: Tx,
  ): Promise<EndedAnswerShare | null> {
    return answerShares.clearAnswerConsent(row, onlyBy, tx);
  }

  clearArchivedConsents(
    row: AnswerRowRef,
    only?: { by?: string; ver?: string },
    tx?: Tx,
  ): Promise<AnswerConsentDto[]> {
    return answerShares.clearArchivedConsents(row, only, tx);
  }

  // ---- citations
  async createCitations(cs: NewCitation[], tx?: Tx): Promise<CitationDto[]> {
    if (cs.length === 0) return [];
    // One round trip for an answer's citations, however many it has.
    const saved = await Citation.insertMany(
      cs.map(({ id, ...fields }) => (id ? { ...fields, _id: id } : fields)),
      opts(tx) ?? {},
    );
    return saved.map((doc) => toPlain<CitationDto>(doc, { json: true }));
  }

  async getCitations(ids: string[], orgId: string): Promise<CitationDto[]> {
    if (ids.length === 0) return [];
    const docs = await Citation.find({
      _id: { $in: ids },
      'metadata.orgId': orgId,
    })
      .select('-__v')
      .lean();
    return toPlain<CitationDto[]>(docs);
  }

  async deleteCitations(
    ids: string[],
    orgId: string,
    tx?: Tx,
  ): Promise<number> {
    const valid = ids.filter((id) => mongoose.Types.ObjectId.isValid(id));
    if (valid.length === 0) return 0;
    // Citations carry their org only in metadata; it still pins the delete to the org.
    const deleted = await Citation.deleteMany(
      { _id: { $in: oids(valid) }, 'metadata.orgId': orgId },
      opts(tx),
    );
    await dropVerificationsOf(orgId, valid, opts(tx));
    return deleted.deletedCount;
  }

  async citationsAfter(
    orgId: string,
    page: { after?: string; limit: number },
  ): Promise<CitationDto[]> {
    const { after, limit } = page;
    if (!validIds(orgId) || limit <= 0) return [];
    if (after !== undefined && !validIds(after)) return [];
    // Index `{metadata.orgId, _id}` (citation.schema.ts).
    const docs = await Citation.find({
      'metadata.orgId': orgId,
      ...(after !== undefined && { _id: { $gt: oid(after) } }),
    })
      .sort({ _id: 1 })
      .limit(limit)
      .select('-__v')
      .lean();
    return toPlain<CitationDto[]>(docs);
  }

  async fillCitationBlocks(
    orgId: string,
    fills: readonly CitationBlockFill[],
  ): Promise<number> {
    let written = 0;
    for (const fill of fills) {
      const clean = cleanBlockFill(fill);
      if (clean === null || !validIds(fill.citationId)) continue;
      const r = await Citation.updateOne(
        {
          _id: oid(fill.citationId),
          'metadata.orgId': orgId,
          // Only a citation without one: the answer path's own references are never overwritten.
          'metadata.blockId': { $exists: false },
          'metadata.recordDeleted': { $ne: true },
          'metadata.sourceKind': { $ne: CHAT_SOURCE_KIND },
        },
        {
          $set: Object.fromEntries(
            Object.entries(clean).map(([k, v]) => [`metadata.${k}`, v]),
          ),
        },
      );
      written += r.modifiedCount;
    }
    return written;
  }

  async citationIdsInUse(
    orgId: string,
    ids: string[],
    { exceptSession }: { exceptSession?: string } = {},
    tx?: Tx,
  ): Promise<string[]> {
    const wanted = [...new Set(ids)].filter((id) =>
      mongoose.Types.ObjectId.isValid(id),
    );
    if (wanted.length === 0) return [];
    const named = await ChatSessionMessage.find(
      {
        orgId,
        'citations.citationId': { $in: oids(wanted) },
        ...(exceptSession ? { sessionId: { $ne: exceptSession } } : {}),
      },
      { citations: 1 },
      opts(tx),
    ).lean();
    const used = new Set(citationIdsOf(named));
    return wanted.filter((id) => used.has(id));
  }

  // ---- the agent harness's fields and sweeps
  async findHarnessSession(
    id: string,
    orgId: string,
    _opts?: { forUpdate?: boolean },
    tx?: Tx,
  ): Promise<HarnessSessionRow | null> {
    if (!validIds(id, orgId)) return null;
    const query = ChatSession.findOne({ _id: id, orgId }).select(
      '+sessionType +nextSeq +harnessVersion +harnessLedger +erasureRequestedAt +memoryOn',
    );
    const session = sessionOf(tx);
    const row = await (session ? query.session(session) : query).lean().exec();
    if (row === null) return null;
    const {
      sessionType,
      nextSeq,
      harnessVersion,
      harnessLedger,
      erasureRequestedAt,
      memoryOn,
      ...rest
    } = toPlain<
      ChatSessionDto & {
        harnessVersion?: HarnessVersionDto;
        harnessLedger?: HarnessLedgerDto | null;
        erasureRequestedAt?: number | null;
        memoryOn?: boolean;
      }
    >(row);
    return {
      session: withoutHandOvers(rest),
      sessionType: sessionType ?? 'chat',
      nextSeq: nextSeq ?? 0,
      ...(harnessVersion ? { harnessVersion } : {}),
      ...(harnessLedger
        ? {
            harnessLedger: {
              seq: harnessLedger.seq,
              digest: harnessLedger.digest,
              ...(harnessLedger.diverged === true ? { diverged: true } : {}),
            },
          }
        : {}),
      ...(typeof erasureRequestedAt === 'number' ? { erasureRequestedAt } : {}),
      ...(memoryOn === false ? { memoryOff: true as const } : {}),
    };
  }

  async appendDurableRows(
    ref: { sessionId: string; orgId: string },
    rows: DurableRows,
    write: DurableRowsWrite,
    tx: Tx,
  ): Promise<MessageDto[] | null> {
    return durableRows.appendDurableRows(ref, rows, write, tx);
  }

  async currentPartVersions(
    orgId: string,
    messageIds: readonly string[],
  ): Promise<PartVersionDto[]> {
    const org = oid(orgOfCall(orgId));
    const ids = [...new Set(messageIds)].filter((id) => validIds(id));
    if (ids.length === 0) return [];
    // The text and the conversation state are two reads here, where PostgreSQL reads them in one statement. An edit and
    // a share between them would pair the old text with the new audience, so the state counts only when every row's
    // revision is the same after it as before it (`contentRev` only moves up). Retried, then thrown, never served.
    for (let attempt = 1; ; attempt += 1) {
      const { versions, moved } = await this.readPartVersions(orgId, org, ids);
      if (moved.length === 0) return versions;
      if (attempt >= PART_VERSION_READ_ATTEMPTS) {
        throw new PartVersionsUnsettledError(versions, moved);
      }
    }
  }

  async threadTextReached(orgId: string, sessionId: string): Promise<boolean> {
    if (!validIds(sessionId, orgId)) return false;
    const opens = { $regex: `^${THREAD_OPENING}` };
    const found = await ChatSessionMessage.exists({
      sessionId,
      orgId: oid(orgId),
      $or: [
        { carriedThread: true },
        { messageType: 'user_query', content: opens },
        { parts: { $elemMatch: { type: 'user_input', content: opens } } },
      ],
    }).read('primary');
    return found !== null;
  }

  async markAnswerServable(
    orgId: string,
    sessionId: string,
    runId: string,
    question: AnswerQuestionRef,
    answer: { messageId: string; history: HistoryRevisions },
  ): Promise<boolean> {
    if (!validIds(sessionId, orgId, answer.messageId)) return false;
    const row = await ChatSessionMessage.findOne(
      {
        _id: oid(answer.messageId),
        sessionId,
        orgId: oid(orgId),
        runId,
        messageType: 'bot_response',
        removedAt: null,
      },
      { _id: 1, contentRev: 1 },
    )
      .read('primary')
      .lean<{ _id: mongoose.Types.ObjectId; contentRev?: number }>();
    if (!row) return false;
    // Only while the text is the one read: a rewrite in between leaves the row unmarked, never marked for other words.
    return rows.setMessageFields(
      sessionId,
      orgId,
      {
        _id: row._id,
        // The same text written again by another run keeps the revision: the run must still be this one.
        runId,
        messageType: 'bot_response',
        contentRev: row.contentRev ?? { $in: [null, 0] },
      },
      {
        memoryServable: {
          v: 2,
          contentRev: row.contentRev ?? 0,
          question: {
            messageId: question.messageId,
            contentRev: question.contentRev,
          },
          history: {
            rows: answer.history.rows,
            live: answer.history.live,
            revs: answer.history.revs,
          },
        },
      },
    );
  }

  async historyRevisions(
    orgId: string,
    messageIds: readonly string[],
    tx?: Tx,
  ): Promise<MessageHistoryRevisions[]> {
    const ids = [...new Set(messageIds)].filter((id) => validIds(id));
    if (!validIds(orgId) || ids.length === 0) return [];
    const aggregate = ChatSessionMessage.aggregate<{
      _id: mongoose.Types.ObjectId;
      h?: { rows: number; live: number; revs: number; unplaced: number };
    }>([
      {
        $match: {
          _id: { $in: oids(ids) },
          orgId: oid(orgId),
          seq: { $type: 'number' },
        },
      },
      {
        // `{sessionId, seq}` serves each anchor's earlier rows.
        $lookup: {
          from: 'chatSessionMessages',
          localField: 'sessionId',
          foreignField: 'sessionId',
          let: { seq: '$seq' },
          pipeline: [
            // A row with no numeric seq has no place in the order: a missing seq even sorts below every number. Any
            // such row in the conversation leaves the anchor out (unknown), never counted or skipped.
            {
              $match: {
                $expr: {
                  $or: [
                    { $not: [{ $isNumber: '$seq' }] },
                    { $lt: ['$seq', '$$seq'] },
                  ],
                },
              },
            },
            {
              $group: {
                _id: null,
                unplaced: {
                  $sum: { $cond: [{ $isNumber: '$seq' }, 0, 1] },
                },
                rows: { $sum: 1 },
                live: {
                  $sum: {
                    $cond: [{ $eq: [{ $type: '$removedAt' }, 'date'] }, 0, 1],
                  },
                },
                revs: { $sum: { $ifNull: ['$contentRev', 0] } },
              },
            },
          ],
          as: 'h',
        },
      },
      { $project: { _id: 1, h: { $arrayElemAt: ['$h', 0] } } },
      { $match: { 'h.unplaced': { $not: { $gt: 0 } } } },
    ]).read('primary');
    const session = sessionOf(tx);
    if (session) aggregate.session(session);
    return (await aggregate).map((r) => ({
      messageId: String(r._id),
      rows: r.h?.rows ?? 0,
      live: r.h?.live ?? 0,
      revs: r.h?.revs ?? 0,
    }));
  }

  /** One attempt of `currentPartVersions`: the rows that held still, and the ids of those that moved during it. */
  private async readPartVersions(
    orgId: string,
    org: mongoose.Types.ObjectId,
    ids: string[],
  ): Promise<{ versions: PartVersionDto[]; moved: string[] }> {
    const rows = await ChatSessionMessage.find(
      { _id: { $in: oids(ids) }, orgId: org },
      {
        _id: 1,
        sessionId: 1,
        contentRev: 1,
        removedAt: 1,
        content: 1,
        parts: 1,
        messageType: 1,
        createdAt: 1,
        senderId: 1,
        authorUserId: 1,
        requestedBy: 1,
        foreignTurn: 1,
        copied: 1,
        metadata: 1,
        label: 1,
        memoryServable: 1,
      },
    )
      .read('primary')
      .lean<
        Array<{
          _id: mongoose.Types.ObjectId;
          sessionId: mongoose.Types.ObjectId;
          contentRev?: number;
          removedAt?: Date;
          content?: string;
          label?: unknown;
          memoryServable?: unknown;
          parts?: unknown;
          messageType?: string;
          createdAt?: Date;
          senderId?: mongoose.Types.ObjectId | string | null;
          authorUserId?: mongoose.Types.ObjectId | string | null;
          requestedBy?: mongoose.Types.ObjectId | string | null;
          foreignTurn?: boolean;
          copied?: boolean;
          metadata?: Record<string, unknown> | null;
        }>
      >();
    if (rows.length === 0) return { versions: [], moved: [] };
    const byId = new Map(
      (
        await this.currentSessionStates(
          orgId,
          rows.map((r) => String(r.sessionId)),
        )
      ).map(
        ({
          sessionId,
          projectVisibility: _visibility,
          rev: _rev,
          sessionType: _type,
          ...state
        }) => [sessionId, state],
      ),
    );
    const after = await ChatSessionMessage.find(
      { _id: { $in: rows.map((r) => r._id) }, orgId: org },
      // The copied author too: an owner transfer writes it without a revision, and a row naming no author is
      // registered under the owner read beside it (`registrationOf`).
      {
        _id: 1,
        sessionId: 1,
        contentRev: 1,
        removedAt: 1,
        [`metadata.${PART_AUTHOR_FIELD}`]: 1,
      },
    )
      .read('primary')
      .lean<
        Array<{
          _id: mongoose.Types.ObjectId;
          sessionId: mongoose.Types.ObjectId;
          contentRev?: number;
          removedAt?: Date;
          metadata?: Record<string, unknown> | null;
        }>
      >();
    const now = new Map(after.map((r) => [String(r._id), r]));
    const movedIds = new Set(
      rows
        .filter((row) => {
          const again = now.get(String(row._id));
          return (
            again === undefined ||
            String(again.sessionId) !== String(row.sessionId) ||
            (again.contentRev ?? 0) !== (row.contentRev ?? 0) ||
            (again.removedAt != null) !== (row.removedAt != null) ||
            again.metadata?.[PART_AUTHOR_FIELD] !==
              row.metadata?.[PART_AUTHOR_FIELD]
          );
        })
        .map((row) => String(row._id)),
    );
    const versions = rows.flatMap((row) => {
      if (movedIds.has(String(row._id))) return [];
      const session = byId.get(String(row.sessionId));
      if (session === undefined) return [];
      return [
        {
          messageId: String(row._id),
          sessionId: String(row.sessionId),
          contentRev: row.contentRev ?? 0,
          content: row.content ?? '',
          messageType: row.messageType ?? '',
          ...(row.createdAt != null
            ? { createdAt: new Date(row.createdAt).getTime() }
            : {}),
          ...(row.senderId != null ? { senderId: String(row.senderId) } : {}),
          ...(row.authorUserId != null
            ? { authorUserId: String(row.authorUserId) }
            : {}),
          ...(row.requestedBy != null
            ? { requestedBy: String(row.requestedBy) }
            : {}),
          ...(row.foreignTurn === true ? { foreignTurn: true } : {}),
          ...(row.copied === true ? { copied: true } : {}),
          ...(row.metadata != null ? { metadata: row.metadata } : {}),
          ...(row.parts !== undefined && row.parts !== null
            ? { parts: row.parts }
            : {}),
          ...(row.label != null ? { label: row.label } : {}),
          ...(row.memoryServable != null
            ? { memoryServable: row.memoryServable }
            : {}),
          removed: row.removedAt != null,
          session,
        },
      ];
    });
    return { versions, moved: [...movedIds] };
  }

  async currentSessionStates(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<SessionStateDto[]> {
    const org = oid(orgOfCall(orgId));
    const ids = [...new Set(sessionIds)].filter((id) => validIds(id));
    if (ids.length === 0) return [];
    const sessions = await ChatSession.find(
      { _id: { $in: oids(ids) }, orgId: org },
      {
        _id: 1,
        userId: 1,
        isDeleted: 1,
        isTemporary: 1,
        memoryOn: 1,
        isShared: 1,
        isArchived: 1,
        sessionType: 1,
        sharedWith: 1,
        agentKey: 1,
        projectId: 1,
        projectVisibility: 1,
        rev: 1,
      },
    )
      .read('primary')
      .lean<
        Array<{
          _id: mongoose.Types.ObjectId;
          userId: mongoose.Types.ObjectId;
          isDeleted?: boolean;
          isTemporary?: boolean;
          memoryOn?: boolean;
          isShared?: boolean;
          isArchived?: boolean;
          sessionType?: string;
          sharedWith?: Array<{
            userId?: mongoose.Types.ObjectId;
            teamId?: string;
          } | null>;
          agentKey?: string;
          projectId?: mongoose.Types.ObjectId;
          projectVisibility?: string;
          rev?: number;
        }>
      >();
    return sessions.map((session) => {
      const projectId =
        session.projectId == null ? null : String(session.projectId);
      return {
        sessionId: String(session._id),
        live: session.isDeleted !== true,
        temporary: session.isTemporary === true,
        memoryOn: session.memoryOn !== false,
        ownerId: String(session.userId),
        agentKey: session.agentKey ?? null,
        projectId,
        projectVisibility:
          projectId === null ? null : visibilityOf(session.projectVisibility),
        rev: session.rev ?? 0,
        sessionType: sessionTypeOf(session.sessionType),
        audience: audienceOf({
          ownerId: String(session.userId),
          isShared: session.isShared === true,
          isArchived: session.isArchived === true,
          agentChat:
            session.sessionType === 'agent' || session.agentKey != null,
          shareUserIds: (session.sharedWith ?? []).flatMap((m) =>
            m?.userId == null ? [] : [m.userId.toString()],
          ),
          shareTeamIds: (session.sharedWith ?? []).flatMap((m) =>
            typeof m?.teamId === 'string' ? [m.teamId] : [],
          ),
          projectId,
          projectVisibility: session.projectVisibility ?? null,
        }),
      };
    });
  }

  async setMemoryOn(
    id: string,
    actor: SessionActor,
    on: boolean,
    tx?: Tx,
  ): Promise<boolean> {
    if (!validIds(id, actor.orgId, actor.userId)) return false;
    return inChangeUnit(tx, async (unit) => {
      const result = await ChatSession.updateOne(
        {
          _id: oid(id),
          orgId: oid(actor.orgId),
          userId: oid(actor.userId),
          isDeleted: { $ne: true },
        },
        on ? { $unset: { memoryOn: 1 } } : { $set: { memoryOn: false } },
        { ...opts(unit), timestamps: false },
      );
      if (result.matchedCount === 0) return false;
      if (result.modifiedCount > 0)
        await this.sessionsChanged(actor.orgId, 'session.memory', [id], unit);
      return true;
    });
  }

  async setHarnessFields(
    id: string,
    orgId: string,
    patch: HarnessSessionPatch,
    tx?: Tx,
  ): Promise<boolean> {
    if (!validIds(id, orgId)) return false;
    const $set = Object.fromEntries(
      Object.entries(patch).filter(([, value]) => value !== undefined),
    );
    const result = await ChatSession.updateOne(
      { _id: id, orgId },
      {
        ...(Object.keys($set).length > 0 && { $set }),
        // Pinned to the harness, the chat is its turn's: no run that took it before is its last any more.
        ...(patch.harnessVersion !== undefined && {
          $unset: { activeRunId: 1 },
        }),
      },
      opts(tx),
    );
    return result.matchedCount === 1;
  }

  async markHarnessSeen(
    id: string,
    orgId: string,
    userId: string,
    at: number,
    tx?: Tx,
  ): Promise<number | null> {
    if (!validIds(id, orgId) || !SEEN_KEY.test(userId)) return null;
    const field = `harnessSeen.${userId}`;
    // The mark is the person's, not a change to the conversation: its `updatedAt` (the list's order) stays.
    const row = (await ChatSession.findOneAndUpdate(
      { _id: id, orgId },
      { $max: { [field]: at } },
      {
        ...opts(tx),
        returnDocument: 'after',
        timestamps: false,
        projection: { [field]: 1 },
      },
    ).lean()) as { harnessSeen?: Record<string, number> } | null;
    return row === null ? null : (row.harnessSeen?.[userId] ?? null);
  }

  async harnessSeenMarks(
    orgId: string,
    userId: string,
    ids: readonly string[],
  ): Promise<Map<string, number>> {
    const valid = ids.filter((id) => validIds(id));
    if (!validIds(orgId) || !SEEN_KEY.test(userId) || valid.length === 0) {
      return new Map();
    }
    const field = `harnessSeen.${userId}`;
    const rows = (await ChatSession.find(
      { _id: { $in: oids(valid) }, orgId, [field]: { $exists: true } },
      { _id: 1, [field]: 1 },
    ).lean()) as Array<{
      _id: mongoose.Types.ObjectId;
      harnessSeen?: Record<string, number>;
    }>;
    const marks = new Map<string, number>();
    for (const row of rows) {
      const mark = row.harnessSeen?.[userId];
      if (typeof mark === 'number') marks.set(String(row._id), mark);
    }
    return marks;
  }

  async listIdleSessions(
    orgId: string,
    before: number,
    limit: number,
  ): Promise<string[]> {
    if (!validIds(orgId)) return [];
    const sessions = await ChatSession.find(
      { orgId: oid(orgId), isDeleted: false, lastActivityAt: { $lt: before } },
      { _id: 1 },
    )
      .sort({ lastActivityAt: 1 })
      .limit(limit)
      .read('primary')
      .lean();
    return sessions.map((session) => String(session._id));
  }

  async expireIdleSession(
    orgId: string,
    id: string,
    before: number,
    at: number,
    tx?: Tx,
  ): Promise<boolean> {
    if (!validIds(id, orgId)) return false;
    return inChangeUnit(tx, async (unit) => {
      const expired = await ChatSession.updateOne(
        {
          _id: oid(id),
          orgId: oid(orgId),
          isDeleted: false,
          lastActivityAt: { $lt: before },
        },
        { $set: { isDeleted: true, erasureRequestedAt: at } },
        opts(unit),
      );
      if (expired.modifiedCount !== 1) return false;
      await this.sessionsChanged(orgId, 'session.deleted', [id], unit);
      return true;
    });
  }

  async listErasureRequests(
    after: { requestedAt: number; sessionId: string } | null,
    limit: number,
  ): Promise<ErasureRequestDto[]> {
    const afterFilter =
      after !== null && validIds(after.sessionId)
        ? {
            $or: [
              { erasureRequestedAt: { $gt: after.requestedAt } },
              {
                erasureRequestedAt: after.requestedAt,
                _id: { $gt: oid(after.sessionId) },
              },
            ],
          }
        : {};
    const sessions = await ChatSession.find(
      {
        // `$exists` keeps the query on the partial `erasure_requested` index.
        erasureRequestedAt: { $exists: true },
        isDeleted: true,
        ...afterFilter,
      },
      { _id: 1, orgId: 1, deletedBy: 1, erasureRequestedAt: 1 },
    )
      .sort({ erasureRequestedAt: 1, _id: 1 })
      .limit(limit)
      .read('primary')
      .lean();
    return sessions.map((session) => ({
      orgId: String(session.orgId),
      sessionId: String(session._id),
      requestedAt: Number(session.erasureRequestedAt),
      ...(session.deletedBy != null
        ? { deletedBy: String(session.deletedBy) }
        : {}),
    }));
  }

  async listDeletedSessions(
    after: string | null,
    limit: number,
    orgId: string | null,
  ): Promise<SessionDeletionDto[]> {
    if (orgId !== null && !validIds(orgId)) return [];
    const rows = await ChatSession.find(
      {
        isDeleted: true,
        ...(orgId !== null ? { orgId: oid(orgId) } : {}),
        ...(after !== null && validIds(after)
          ? { _id: { $gt: oid(after) } }
          : {}),
      },
      DELETION_PROJECTION,
    )
      .sort({ _id: 1 })
      .limit(limit)
      .read('primary')
      .lean<DeletionRow[]>();
    return deletionStates(rows);
  }

  async sessionDeletionStates(
    orgId: string,
    ids: readonly string[],
  ): Promise<SessionDeletionDto[]> {
    const valid = ids.filter((id) => validIds(id));
    if (!validIds(orgId) || valid.length === 0) return [];
    const rows = await ChatSession.find(
      { _id: { $in: oids(valid) }, orgId: oid(orgId) },
      DELETION_PROJECTION,
    )
      .sort({ _id: 1 })
      .read('primary')
      .lean<DeletionRow[]>();
    return deletionStates(rows);
  }

  async listUserSessionsAfter(
    orgId: string,
    userId: string,
    after: string | null,
    limit: number,
  ): Promise<UserSessionDto[]> {
    if (!validIds(orgId, userId) || (after !== null && !validIds(after)))
      return [];
    const rows = await ChatSession.find(
      {
        orgId: oid(orgId),
        userId: oid(userId),
        isDeleted: { $ne: true },
        ...(after !== null ? { _id: { $gt: oid(after) } } : {}),
      },
      {
        _id: 1,
        sessionType: 1,
        title: 1,
        agentKey: 1,
        createdAt: 1,
        updatedAt: 1,
      },
    )
      .select('+sessionType')
      .sort({ _id: 1 })
      .limit(limit)
      .lean()
      .exec();
    return toPlain<UserSessionDto[]>(rows);
  }

  async markAttachmentsRemoved(
    orgId: string,
    exceptSessionId: string,
    recordIds: readonly string[],
  ): Promise<number> {
    if (!validIds(orgId, exceptSessionId) || recordIds.length === 0) return 0;
    const ids = [...recordIds];
    // row-writer-exempt: an erased upload is marked removed on other chats' rows, unstamped: their readers see it at their next full read
    const marked = await ChatSessionMessage.updateMany(
      {
        orgId: oid(orgId),
        sessionId: { $ne: oid(exceptSessionId) },
        attachments: {
          $elemMatch: { recordId: { $in: ids }, removed: { $ne: true } },
        },
      },
      { $set: { 'attachments.$[gone].removed': true } },
      {
        arrayFilters: [{ 'gone.recordId': { $in: ids } }],
        writeConcern: { w: 'majority' },
      },
    );
    return marked.modifiedCount;
  }

  async requestRedaction(
    orgId: string,
    recordIds: readonly string[],
    request: string,
    opts: { ifAbsent?: boolean } = {},
  ): Promise<void> {
    const ids = redactableRecordIds(recordIds);
    if (!validIds(orgId) || ids.length === 0) return;
    const org = oid(orgId);
    await RedactedRecord.bulkWrite(
      ids.map((recordId) => ({
        updateOne: {
          filter: { _id: `${String(org)}/${recordId}` },
          // A new request makes the record unfinished until the caller's every step ran again (`finishRedaction`);
          // `ifAbsent` records only a record nobody requested, leaving a stored request (maybe a later caller's) alone.
          update: opts.ifAbsent
            ? {
                $setOnInsert: { orgId: org, recordId, at: new Date(), request },
              }
            : {
                $setOnInsert: { orgId: org, recordId, at: new Date() },
                $set: { request },
                $unset: { version: '', doneAt: '' },
              },
          upsert: true,
        },
      })),
      { ordered: false, writeConcern: { w: 'majority' } },
    );
  }

  async reopenRedactions(
    orgId: string,
    recordIds: readonly string[],
    request: string,
  ): Promise<string[]> {
    const ids = redactableRecordIds(recordIds);
    if (!validIds(orgId) || ids.length === 0) return [];
    const org = String(oid(orgId));
    // Never an upsert: a request taken back before this is not there to update, and one updated first no longer carries
    // the request `withdrawRedactions` was given.
    await RedactedRecord.updateMany(
      // By id alone, as in `listRedactedRecordIds`.
      { _id: { $in: ids.map((id) => `${org}/${id}`) } },
      { $set: { request }, $unset: { version: '', doneAt: '' } },
      { writeConcern: { w: 'majority' } },
    );
    return this.listRedactedRecordIds(orgId, ids);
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
    const done: RecordRedactionDto = { citations: 0, messages: 0 };
    if (!validIds(orgId) || ids.length === 0) return done;
    const org = oid(orgId);
    // The records first: a sweep of an org whose graph is empty redacts again only these, so text written later goes too.
    // A caller's own request was recorded before its other steps: a later request since then stays the one to finish.
    if (!opts.stillRequested)
      await this.requestRedaction(orgId, ids, opts.request ?? randomUUID(), {
        ifAbsent: opts.request !== undefined,
      });
    // Every citation of the records, redacted ones too: a call that stopped after them must still find their rows.
    const citations = await Citation.find(
      { 'metadata.orgId': orgId, 'metadata.recordId': { $in: ids } },
      { _id: 1, metadata: 1 },
    ).lean();
    const cited = citations.map((c) => c._id);
    const sessions = new Set<string>();
    const gone = new Set<string>(ids);
    const citing = new Set(cited.map(String));
    const legacySessions = new Set<string>();
    const goneRecords = goneRecordsOf(
      gone,
      citations.map((c) => ({
        id: String(c._id),
        metadata: c.metadata,
      })),
    );
    // The rules that found a row, judged again on the row as it is written: a regenerate may have replaced its answer.
    const names = (row: RedactRow): boolean => {
      if (readsDeleted(row, gone)) return true;
      if ((row.citations ?? []).some((c) => citing.has(String(c.citationId))))
        return true;
      const session = String(row.sessionId);
      return (
        row.sourcesRead === undefined &&
        (sessions.has(session) || legacySessions.has(session))
      );
    };
    // What a named row loses: an answer that cites or read the records goes whole, one that cannot say what it read loses
    // its tool results and reasoning (`rowWithoutRecords`). The approvals a redaction expired on it, this one or an
    // earlier one, go to the caller to refuse in their own stores.
    const approvals: SettledApproval[] = [];
    const redact = (row: RedactRow): RowRedaction | null => {
      const change = rowWithoutRecords(
        row,
        goneRecords,
        readsDeleted(row, gone),
      );
      approvals.push(...redactionExpiredApprovals(change?.parts ?? row.parts));
      return change;
    };
    const written = (): void => {
      done.messages += 1;
    };
    // The rows that cite or read the records, and the rows beside a citing row that cannot say what they read.
    const rowPass = async (): Promise<void> => {
      const rowIds = new Set<string>();
      for (let i = 0; i < cited.length; i += REDACT_PAGE) {
        const rows = await ChatSessionMessage.find(
          {
            orgId: org,
            'citations.citationId': { $in: cited.slice(i, i + REDACT_PAGE) },
          },
          { _id: 1, sessionId: 1 },
        ).lean();
        for (const r of rows) {
          rowIds.add(String(r._id));
          sessions.add(String(r.sessionId));
        }
      }
      const readers = await ChatSessionMessage.find(
        { orgId: org, 'sourcesRead.recordIds': { $in: ids } },
        { _id: 1 },
      ).lean();
      for (const r of readers) rowIds.add(String(r._id));
      const sessionIds = [...sessions];
      for (let i = 0; i < sessionIds.length; i += REDACT_PAGE) {
        // A row from before `sourcesRead` cannot say what its tools read; one beside a row citing the record may hold it.
        const unknown = await ChatSessionMessage.find(
          {
            orgId: org,
            sessionId: { $in: oids(sessionIds.slice(i, i + REDACT_PAGE)) },
            sourcesRead: { $exists: false },
            $or: HOLDS_STEPS,
          },
          { _id: 1 },
        ).lean();
        for (const r of unknown) rowIds.add(String(r._id));
      }
      const rowList = [...rowIds];
      // The runs and questions of the answers that named the records: their cards showed what those runs read.
      const runs = new Map<
        string,
        { runIds: Set<string>; asks: Set<string> }
      >();
      for (let i = 0; i < rowList.length; i += REDACT_PAGE) {
        const rows = await ChatSessionMessage.find(
          { _id: { $in: oids(rowList.slice(i, i + REDACT_PAGE)) }, orgId: org },
          REDACT_ROW_FIELDS,
        ).lean();
        for (const row of rows) {
          if (await withoutToolResultsOf(org, row, names, redact)) written();
          if (!names(row)) continue;
          const at = runs.get(String(row.sessionId)) ?? {
            runIds: new Set<string>(),
            asks: new Set<string>(),
          };
          if (typeof row.runId === 'string') at.runIds.add(row.runId);
          if (row.inReplyTo) at.asks.add(String(row.inReplyTo));
          runs.set(String(row.sessionId), at);
        }
      }
      done.messages += await this.cardsWithoutResults(org, runs, gone);
    };
    await rowPass();
    // Chats from before the message rows were split out, kept until the legacy drop: their rows carry no `sourcesRead`,
    // so a chat that cites the record loses every tool result it holds.
    const legacyIds: mongoose.Types.ObjectId[] = [];
    for (const legacy of [Conversation, AgentConversation] as const) {
      for (let i = 0; i < cited.length; i += REDACT_PAGE) {
        const docs = await (legacy as typeof Conversation).collection
          .find(
            {
              orgId: org,
              'messages.citations.citationId': {
                $in: cited.slice(i, i + REDACT_PAGE),
              },
            },
            {
              projection: {
                _id: 1,
                'messages.messageType': 1,
                'messages.content': 1,
                'messages.parts': 1,
                'messages.reasoning': 1,
                'messages.followUpQuestions': 1,
                'messages.referenceData': 1,
                'messages.citations': 1,
                'messages.sourceRemoved': 1,
              },
            },
          )
          .toArray();
        for (const doc of docs) {
          legacyIds.push(doc._id);
          const messages = (doc.messages ?? []) as RedactableFields[];
          const set: Record<string, unknown> = {};
          let changed = 0;
          messages.forEach((m, at) => {
            // These rows carry no `sourcesRead`: the ones that cite the record go whole, the others lose tool results and
            // reasoning.
            const change = rowWithoutRecords(m, goneRecords, false);
            if (change === null) return;
            changed += 1;
            for (const [k, v] of Object.entries(change))
              set[`messages.${String(at)}.${k}`] = v;
          });
          if (changed === 0) continue;
          // The driver's write: these documents are frozen, and no row writer stamps them.
          await (legacy as typeof Conversation).collection.updateOne(
            { _id: doc._id },
            { $set: set },
          );
          done.messages += changed;
        }
      }
    }
    // A legacy chat copied into rows while this ran may have been written after the row pass above, from what the copy
    // read before the legacy pass: its rows name the chat's id as their session and carry no `sourcesRead`, and go
    // through the row pass again. The copy re-reads the chat after it writes (`chat_sessions.migration.ts`), so a copy
    // written after this pass sees the legacy pass's work and clears itself.
    for (const id of legacyIds) legacySessions.add(String(id));
    for (let i = 0; i < legacyIds.length; i += REDACT_PAGE) {
      const copied = await ChatSessionMessage.find(
        {
          orgId: org,
          sessionId: { $in: legacyIds.slice(i, i + REDACT_PAGE) },
          sourcesRead: { $exists: false },
          $or: HOLDS_STEPS,
        },
        REDACT_ROW_FIELDS,
      ).lean();
      for (const row of copied)
        if (await withoutToolResultsOf(org, row, names, redact)) written();
    }
    // The caller's other stores of the text (saved searches) before the citations are marked, so a failure there
    // leaves them unredacted for the sweep.
    await opts.beforeMarking?.();
    // Again: a copy that shares the citations (a Compare branch) written after the pass above, from rows read before it,
    // is found by the citations it links. One written later finds the records requested and redacts them again
    // (`redactMarkedCitationRows`).
    await rowPass();
    // The citations last: an unredacted one is how a later pass finds what a stopped call left.
    for (let i = 0; i < cited.length; i += REDACT_PAGE) {
      const docs = await Citation.find(
        {
          _id: { $in: cited.slice(i, i + REDACT_PAGE) },
          'metadata.orgId': orgId,
          'metadata.recordDeleted': { $ne: true },
        },
        { _id: 1, metadata: 1 },
      ).lean();
      if (docs.length === 0) continue;
      const now = new Date();
      // The driver's write: a cast through the schema would put its defaults back into the kept metadata.
      const written = await Citation.collection.bulkWrite(
        docs.map((d) => ({
          updateOne: {
            filter: { _id: d._id, 'metadata.orgId': orgId },
            update: {
              $set: {
                content: '',
                metadata: redactedCitationMetadata(d.metadata),
                updatedAt: now,
              },
            },
          },
        })),
        { ordered: false },
      );
      done.citations += written.modifiedCount;
    }
    if (approvals.length > 0) done.approvals = uniqueApprovals(approvals);
    return done;
  }

  /**
   * The cards of the runs (and questions) that named deleted records lose their results: what a card showed is what
   * its run read. A card that names no run or question is cleared when its result names one of the records.
   */
  private async cardsWithoutResults(
    org: mongoose.Types.ObjectId,
    runs: ReadonlyMap<string, { runIds: Set<string>; asks: Set<string> }>,
    gone: ReadonlySet<string>,
  ): Promise<number> {
    let changed = 0;
    const sessionIds = [...runs.keys()];
    for (let i = 0; i < sessionIds.length; i += REDACT_PAGE) {
      const cards = await ChatSessionMessage.find(
        {
          orgId: org,
          sessionId: { $in: oids(sessionIds.slice(i, i + REDACT_PAGE)) },
          messageType: 'tool_call',
          'tools.toolResult': { $exists: true },
        },
        { _id: 1, sessionId: 1, runId: 1, inReplyTo: 1, tools: 1 },
      ).lean();
      for (const card of cards) {
        const at = runs.get(String(card.sessionId));
        const runId = typeof card.runId === 'string' ? card.runId : null;
        const ask = card.inReplyTo ? String(card.inReplyTo) : null;
        const linked =
          (runId !== null && at?.runIds.has(runId) === true) ||
          (ask !== null && at?.asks.has(ask) === true);
        if (
          !linked &&
          !(runId === null && ask === null && mentionsAny(card.tools, gone))
        )
          continue;
        const tools = toolsWithoutResults(card.tools);
        if (tools === null) continue;
        // Its change row in the same unit: a reader kept current by the change stream drops what the card showed.
        await inChangeUnit(undefined, async (tx) => {
          const session = sessionOf(tx);
          // row-writer-exempt: a card of a run that read a deleted record loses what it showed of it
          const one = await ChatSessionMessage.collection.updateOne(
            { _id: card._id, orgId: org },
            { $set: { tools, updatedAt: new Date() } },
            session ? { session } : {},
          );
          if (one.modifiedCount === 1) {
            await appendChanges(
              changesOfRows(String(org), 'messages.rewritten', [
                {
                  sessionId: String(card.sessionId),
                  messageId: String(card._id),
                },
              ]),
              session,
            );
          }
        });
        changed += 1;
      }
    }
    return changed;
  }

  async listCitedRecordIds(
    orgId: string,
    after: string | null,
    limit: number,
    among?: readonly string[],
  ): Promise<{ recordIds: string[]; next: string | null }> {
    if (!validIds(orgId) || limit <= 0) return { recordIds: [], next: null };
    const docs = await Citation.find(
      {
        'metadata.orgId': orgId,
        'metadata.recordId': {
          ...(after === null ? { $exists: true } : { $gt: after }),
          ...(among !== undefined && { $in: redactableRecordIds(among) }),
        },
        'metadata.recordDeleted': { $ne: true },
        // Before the limit: a page ending on a chat citation would skip a graph citation with the same record id.
        'metadata.sourceKind': { $ne: CHAT_SOURCE_KIND },
      },
      {
        _id: 0,
        citationType: 1,
        'metadata.recordId': 1,
        'metadata.origin': 1,
        'metadata.sourceKind': 1,
      },
    )
      .sort({ 'metadata.recordId': 1 })
      .limit(limit)
      .lean<
        Array<{
          citationType?: string;
          metadata: { recordId: string; origin?: string; sourceKind?: string };
        }>
      >();
    const recordIds = [
      ...new Set(
        docs.flatMap((d) =>
          namesGraphRecord(d.citationType, d.metadata)
            ? [d.metadata.recordId]
            : [],
        ),
      ),
    ];
    const last = docs[docs.length - 1]?.metadata.recordId;
    return {
      recordIds,
      next: docs.length === limit && last !== undefined ? last : null,
    };
  }

  async listReadRecordIds(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<{ recordIds: string[]; next: string | null }> {
    if (!validIds(orgId) || limit <= 0) return { recordIds: [], next: null };
    if (after !== null && !mongoose.Types.ObjectId.isValid(after))
      return { recordIds: [], next: null };
    const rows = await ChatSessionMessage.find(
      {
        orgId: oid(orgId),
        // The partial index's own predicate, so the walk is in its id order.
        'sourcesRead.recordIds': { $exists: true },
        ...(after !== null ? { _id: { $gt: oid(after) } } : {}),
      },
      { _id: 1, 'sourcesRead.recordIds': 1 },
    )
      .sort({ _id: 1 })
      // The walk's own index: in id order, so a page reads only its rows (the record index would sort them all).
      .hint({ orgId: 1, _id: 1 })
      .limit(limit)
      .lean<
        Array<{
          _id: mongoose.Types.ObjectId;
          sourcesRead?: { recordIds?: unknown };
        }>
      >();
    const last = rows[rows.length - 1];
    return {
      recordIds: readRecordIds(rows.map((r) => r.sourcesRead?.recordIds)),
      next:
        rows.length === limit && last !== undefined ? String(last._id) : null,
    };
  }

  async rowsNamingRecords(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ rowIds: string[]; sessionIds: string[] }> {
    if (!mongoose.isValidObjectId(orgId) || recordIds.length === 0)
      return { rowIds: [], sessionIds: [] };
    const org = new mongoose.Types.ObjectId(orgId);
    // Every citation of the records, redacted ones too, as the redaction finds its rows.
    const cited = (
      await Citation.find(
        {
          'metadata.orgId': orgId,
          'metadata.recordId': { $in: [...recordIds] },
        },
        { _id: 1 },
      ).lean()
    ).map((c) => c._id);
    const rows = new Set<string>();
    const citing = new Set<string>();
    for (const page of redactPages(cited)) {
      for (const r of await ChatSessionMessage.find(
        { orgId: org, 'citations.citationId': { $in: page } },
        { _id: 1, sessionId: 1 },
      ).lean()) {
        rows.add(String(r._id));
        citing.add(String(r.sessionId));
      }
    }
    const sessions = new Set(citing);
    const gone = new Set(recordIds);
    for (const r of await ChatSessionMessage.find(
      { orgId: org, 'sourcesRead.recordIds': { $in: [...recordIds] } },
      { _id: 1, sessionId: 1, sourcesRead: 1, sourcesGiven: 1 },
    ).lean()) {
      if (!readsDeleted(r, gone)) continue;
      rows.add(String(r._id));
      sessions.add(String(r.sessionId));
    }
    // A row from before `sourcesRead` cannot say what its tools read; one beside a row citing the record may hold it.
    // The conversation pass runs first and may have emptied its references, so a row it marked counts too.
    for (const page of redactPages([...citing])) {
      for (const r of await ChatSessionMessage.find(
        {
          orgId: org,
          sessionId: {
            $in: page.map((id) => new mongoose.Types.ObjectId(id)),
          },
          sourcesRead: { $exists: false },
          $or: [
            { 'parts.0': { $exists: true } },
            { 'referenceData.0': { $exists: true } },
            { sourceRemoved: { $exists: true } },
          ],
        },
        { _id: 1 },
      ).lean()) {
        rows.add(String(r._id));
      }
    }
    return { rowIds: [...rows], sessionIds: [...sessions] };
  }

  async listRedactedRecordIds(
    orgId: string,
    recordIds: readonly string[],
    opts: { finished?: boolean } = {},
  ): Promise<string[]> {
    const ids = redactableRecordIds(recordIds);
    if (!validIds(orgId) || ids.length === 0) return [];
    const org = String(oid(orgId));
    const found = await RedactedRecord.find(
      {
        // The id names the org. With `orgId` beside it, MongoDB may walk an index of the org's rows instead: all of them.
        _id: { $in: ids.map((id) => `${org}/${id}`) },
        ...(opts.finished === true && {
          version: { $gte: CURRENT_REDACTION_VERSION },
        }),
      },
      { recordId: 1 },
    ).lean();
    const redacted = new Set(found.map((r) => r.recordId));
    return ids.filter((id) => redacted.has(id));
  }

  async listRedactionRequests(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<RedactionRequestRef[]> {
    const ids = redactableRecordIds(recordIds);
    if (!validIds(orgId) || ids.length === 0) return [];
    const org = String(oid(orgId));
    const found = await RedactedRecord.find(
      { _id: { $in: ids.map((id) => `${org}/${id}`) }, orgId: oid(orgId) },
      { recordId: 1, request: 1 },
    ).lean();
    const requests = new Map(found.map((r) => [r.recordId, r.request ?? null]));
    return ids.flatMap((recordId) => {
      const request = requests.get(recordId);
      return request === undefined ? [] : [{ recordId, request }];
    });
  }

  async withdrawRedactions(
    orgId: string,
    requests: readonly RedactionRequestRef[],
  ): Promise<number> {
    if (!validIds(orgId) || requests.length === 0) return 0;
    const org = String(oid(orgId));
    const { deletedCount } = await RedactedRecord.bulkWrite(
      requests.map(({ recordId, request }) => ({
        deleteOne: {
          // `null` matches a row without a request too (one an older release wrote).
          filter: { _id: `${org}/${recordId}`, orgId: oid(orgId), request },
        },
      })),
      { ordered: false, writeConcern: { w: 'majority' } },
    );
    return deletedCount;
  }

  async finishRedaction(
    orgId: string,
    recordIds: readonly string[],
    request?: string,
  ): Promise<void> {
    const ids = redactableRecordIds(recordIds);
    if (!validIds(orgId) || ids.length === 0) return;
    const org = String(oid(orgId));
    await RedactedRecord.updateMany(
      {
        // By id alone, as in `listRedactedRecordIds`.
        _id: { $in: ids.map((id) => `${org}/${id}`) },
        // A later request reached the record: it is that caller's to finish.
        ...(request !== undefined && { request }),
      },
      { $set: { version: CURRENT_REDACTION_VERSION, doneAt: new Date() } },
      { writeConcern: { w: 'majority' } },
    );
  }

  async listUnfinishedRedactions(
    orgId: string,
    after: string | null,
    limit: number,
    opts: { finished?: boolean } = {},
  ): Promise<{ recordIds: string[]; next: string | null }> {
    if (!validIds(orgId) || limit <= 0) return { recordIds: [], next: null };
    const rows = await RedactedRecord.find(
      {
        orgId: oid(orgId),
        ...(after !== null ? { recordId: { $gt: after } } : {}),
        ...(opts.finished === true
          ? { version: { $gte: CURRENT_REDACTION_VERSION } }
          : {
              $or: [
                { version: { $exists: false } },
                { version: null },
                { version: { $lt: CURRENT_REDACTION_VERSION } },
              ],
            }),
      },
      { recordId: 1 },
    )
      .sort({ recordId: 1 })
      .limit(limit)
      .lean();
    const last = rows[rows.length - 1];
    return {
      recordIds: rows.map((r) => r.recordId),
      next: rows.length === limit && last !== undefined ? last.recordId : null,
    };
  }

  async redactionsSince(orgId: string, sinceMs: number): Promise<boolean> {
    if (!validIds(orgId)) return false;
    const found = await RedactedRecord.exists({
      orgId: oid(orgId),
      // Each branch is one short range of the index on (orgId, version, doneAt); `null` is an absent version too.
      $or: [
        { version: null },
        { version: { $lt: CURRENT_REDACTION_VERSION } },
        {
          version: { $gte: CURRENT_REDACTION_VERSION },
          doneAt: { $gte: new Date(sinceMs) },
        },
      ],
    });
    return found !== null;
  }

  /** The org's rows that carry one of `recordIds` (`rowsCarrying`), outside `exceptSessionId` when given. */
  private async carryingRows(
    orgId: string,
    recordIds: readonly string[],
    ownerOf: ReadonlyMap<string, string>,
    exceptSessionId?: string,
    liveOnly = false,
  ): Promise<CarryingRow[]> {
    const wanted = new Set(recordIds);
    const messages = await ChatSessionMessage.find(
      {
        orgId: oid(orgId),
        'attachments.recordId': { $in: [...wanted] },
        ...(exceptSessionId !== undefined
          ? { sessionId: { $ne: oid(exceptSessionId) } }
          : {}),
      },
      QUESTION_FILE_FIELDS,
    )
      .read('primary')
      .lean<FileMessage[]>();
    if (messages.length === 0) return [];
    const chats = new Map(
      (
        await ChatSession.find(
          {
            orgId: oid(orgId),
            _id: {
              $in: [...new Set(messages.map((m) => String(m.sessionId)))].map(
                oid,
              ),
            },
          },
          { metadata: 1, isDeleted: 1 },
        )
          .read('primary')
          .lean<
            Array<
              Pick<FileSession, 'metadata'> & {
                _id: mongoose.Types.ObjectId;
                isDeleted?: boolean;
              }
            >
          >()
      ).map((chat) => [String(chat._id), chat]),
    );
    const rows = messages.flatMap((message): CarryingRow[] => {
      const sessionId = String(message.sessionId);
      const chat = chats.get(sessionId);
      if (liveOnly && (!chat || chat.isDeleted === true)) return [];
      return (message.attachments ?? [])
        .filter(({ recordId }) => wanted.has(recordId))
        .map(({ recordId }) => carryingRow(message, sessionId, recordId, chat));
    });
    return rowsCarrying(rows, ownerOf);
  }

  async findAttachmentCarriers(
    orgId: string,
    recordIds: readonly string[],
    ownerOf: ReadonlyMap<string, string> = new Map(),
  ): Promise<Map<string, string>> {
    if (!validIds(orgId) || recordIds.length === 0) return new Map();
    const rows = await this.carryingRows(orgId, recordIds, ownerOf);
    return new Map(rows.map((row) => [row.recordId, row.sessionId]));
  }

  async listOwnedChatsHolding(
    orgId: string,
    files: readonly ChatFileRef[],
  ): Promise<ChatHoldingFiles[]> {
    if (!validIds(orgId) || files.length === 0) return [];
    const wanted = new Set(files.map((file) => file.recordId));
    const rows: FileRow[] = [];
    const attaching = await ChatSessionMessage.find(
      {
        orgId: oid(orgId),
        'attachments.recordId': { $in: [...wanted] },
        ...NOT_REMOVED,
      },
      QUESTION_FILE_FIELDS,
    )
      .read('primary')
      .lean<FileMessage[]>();
    for (const message of attaching) {
      for (const { recordId } of message.attachments ?? [])
        if (wanted.has(recordId))
          rows.push(attachingRow(message, String(message.sessionId), recordId));
    }
    const citations = await Citation.find(
      { 'metadata.orgId': orgId, 'metadata.recordId': { $in: [...wanted] } },
      { 'metadata.recordId': 1, 'metadata.connector': 1 },
    )
      .read('primary')
      .lean<
        Array<{
          _id: unknown;
          metadata: { recordId: string; connector?: string };
        }>
      >();
    const cited = new Map(
      citations
        .filter(
          (c) =>
            c.metadata.connector?.toUpperCase() === CHAT_ATTACHMENT_CONNECTOR,
        )
        .map((c) => [String(c._id), c.metadata.recordId]),
    );
    for (const page of redactPages([...cited.keys()])) {
      const citing = await ChatSessionMessage.find(
        { orgId: oid(orgId), 'citations.citationId': { $in: page } },
        { ...FILE_ROW_FIELDS, 'citations.citationId': 1 },
      )
        .read('primary')
        .lean<FileMessage[]>();
      for (const message of citing)
        for (const { citationId } of message.citations ?? []) {
          const recordId = cited.get(String(citationId));
          if (recordId !== undefined)
            rows.push({
              sessionId: String(message.sessionId),
              recordId,
              seq: message.seq,
              author: writerOf(message),
              cited: true,
            });
        }
    }
    const named = new Set([
      ...rows.map((row) => row.sessionId),
      ...files.flatMap(({ conversationId: id }) =>
        id !== undefined && validIds(id) ? [id] : [],
      ),
    ]);
    if (named.size === 0) return [];
    const chats = await ChatSession.find(
      {
        _id: { $in: [...named].map(oid) },
        orgId: oid(orgId),
        isDeleted: false,
      },
      { agentKey: 1, userId: 1, metadata: 1 },
    )
      .sort({ _id: -1 })
      .read('primary')
      .lean<
        Array<{
          _id: unknown;
          agentKey?: string | null;
          userId: unknown;
          metadata?: Record<string, unknown> | null;
        }>
      >();
    return chatsHolding(
      files,
      rows,
      chats.map((chat) => ({
        sessionId: String(chat._id),
        agentKey: chat.agentKey,
        ownerId: String(chat.userId),
        handedOver: chat.metadata?.[HANDED_OVER],
        metadata: chat.metadata,
      })),
    );
  }

  async listTitles(
    orgId: string,
    ids: readonly string[],
  ): Promise<Map<string, string>> {
    const wanted = [
      ...new Set(ids.filter((id) => mongoose.Types.ObjectId.isValid(id))),
    ];
    const found = new Map<string, string>();
    if (wanted.length === 0 || !validIds(orgId)) return found;
    const sessions = await ChatSession.find({
      _id: { $in: wanted },
      orgId,
      isDeleted: false,
    })
      .select('title')
      .lean<Array<{ _id: unknown; title?: string }>>();
    for (const session of sessions)
      found.set(String(session._id), shownTitle(session.title) ?? '');
    return found;
  }

  async listOwnedForHandover(
    orgId: string,
    userId: string,
    tx?: Tx,
  ): Promise<OwnedForHandover[]> {
    if (!validIds(orgId, userId)) return [];
    const owned = await ChatSession.find(
      { orgId: oid(orgId), userId: oid(userId), isDeleted: { $ne: true } },
      {
        _id: 1,
        isShared: 1,
        sharedWith: 1,
        projectId: 1,
        projectVisibility: 1,
      },
      opts(tx),
    )
      .sort({ _id: 1 })
      // The whole list is read, so one reply rather than the driver's default first batch of 101 and a getMore.
      .batchSize(HANDOVER_BATCH)
      .read('primary')
      .lean<
        Array<{
          _id: unknown;
          isShared?: boolean;
          sharedWith?: unknown[];
          projectId?: mongoose.Types.ObjectId;
          projectVisibility?: string;
        }>
      >();
    return owned.map((session) => ({
      sessionId: String(session._id),
      shared:
        session.isShared === true && (session.sharedWith ?? []).length > 0,
      ...(session.projectId && session.projectVisibility === 'project'
        ? { projectId: String(session.projectId) }
        : {}),
    }));
  }

  async closeToProjects(
    orgId: string,
    userId: string,
    projectIds: readonly string[],
    tx?: Tx,
  ): Promise<number> {
    const projects = projectIds.filter((id) =>
      mongoose.Types.ObjectId.isValid(id),
    );
    if (projects.length === 0 || !validIds(orgId, userId)) return 0;
    return inChangeUnit(tx, async (unit) => {
      const open = {
        orgId: oid(orgId),
        userId: oid(userId),
        projectId: { $in: oids(projects) },
        projectVisibility: 'project' as const,
      };
      const ids = (
        await ChatSession.find(open, { _id: 1 }, opts(unit))
          .batchSize(HANDOVER_BATCH)
          .lean()
      ).map((r) => String(r._id));
      if (ids.length === 0) return 0;
      const { modifiedCount } = await ChatSession.updateMany(
        { ...open, _id: { $in: oids(ids) } },
        {
          $set: { projectVisibility: 'private' },
          $unset: { projectVisibleAt: '' },
        },
        opts(unit),
      );
      await this.sessionsChanged(orgId, 'session.visibility', ids, unit);
      return modifiedCount;
    });
  }

  async unlinkTakenFrom(
    orgId: string,
    userId: string,
    projectId: string,
  ): Promise<string[]> {
    if (!validIds(orgId, userId, projectId)) return [];
    return inChangeUnit(undefined, async (unit) => {
      const taken = {
        orgId: oid(orgId),
        userId: { $ne: oid(userId) },
        projectId: oid(projectId),
        isDeleted: { $ne: true },
        [`metadata.${HANDED_OVER}.from`]: userId,
      };
      const ids = (
        await ChatSession.find(taken, { _id: 1 }, opts(unit))
          .batchSize(HANDOVER_BATCH)
          .lean()
      ).map((r) => String(r._id));
      // One conditional write each, so an id is returned only for a chat this call took out.
      const out: string[] = [];
      for (const id of ids) {
        const { modifiedCount } = await ChatSession.updateOne(
          { ...taken, _id: oid(id) },
          {
            $unset: {
              projectId: '',
              projectVisibility: '',
              projectVisibleAt: '',
            },
          },
          opts(unit),
        );
        if (modifiedCount === 1) out.push(id);
      }
      if (out.length > 0)
        await this.sessionsChanged(orgId, 'session.project', out, unit);
      return out;
    });
  }

  async listTakenFrom(
    orgId: string,
    userId: string,
    limit: number,
  ): Promise<string[]> {
    if (!validIds(orgId, userId)) return [];
    const taken = await ChatSession.find(
      {
        orgId: oid(orgId),
        userId: { $ne: oid(userId) },
        isDeleted: false,
        [`metadata.${HANDED_OVER}.from`]: userId,
      },
      { _id: 1 },
    )
      .sort({ _id: 1 })
      .limit(limit)
      .read('primary')
      .lean<Array<{ _id: unknown }>>();
    return taken.map((session) => String(session._id));
  }

  async transferOwners(
    orgId: string,
    ids: readonly string[],
    fromUserId: string,
    toUserId: string,
    tx?: Tx,
  ): Promise<string[]> {
    const valid = ids.filter((id) => mongoose.Types.ObjectId.isValid(id));
    if (valid.length === 0 || !validIds(orgId, fromUserId, toUserId)) return [];
    const to = oid(toUserId);
    return inChangeUnit(tx, async (unit) => {
      const owned = {
        _id: { $in: oids(valid) },
        orgId: oid(orgId),
        userId: oid(fromUserId),
      };
      // One reply for the whole list (a batch larger than it closes the cursor), as the write after it is one command.
      const ids = (
        await ChatSession.find(owned, { _id: 1 }, opts(unit))
          .batchSize(valid.length + 1)
          .lean()
      ).map((r) => String(r._id));
      if (ids.length === 0) return [];
      // row-writer-exempt: who wrote the turns that name no author, kept for the memory parts registry only (their text, revision and readers do not change); before the owner moves, so a standalone retry still finds the old owner
      await ChatSessionMessage.collection.updateMany(
        {
          orgId: oid(orgId),
          sessionId: { $in: oids(ids) },
          senderId: null,
          // An older copy that names nobody: whose words it holds is not known, so not the leaving owner's either.
          copied: { $ne: true },
          'metadata.partAuthorId': null,
          $or: [
            { messageType: 'user_query', authorUserId: null },
            { messageType: 'bot_response', requestedBy: null },
          ],
        },
        [
          {
            $set: {
              metadata: {
                $mergeObjects: [
                  { $ifNull: ['$metadata', {}] },
                  { [PART_AUTHOR_FIELD]: fromUserId },
                ],
              },
            },
          },
        ],
        opts(unit) ?? {},
      );
      // Moved by the ids read in the same unit: a transfer of one of them that commits first fails this write, so the
      // ids returned are the ones this call moved.
      await ChatSession.updateMany(
        { ...owned, _id: { $in: oids(ids) } },
        [
          {
            $set: {
              userId: to,
              initiator: to,
              // An archive of the owner it leaves is the next owner's, as the chat is; anyone else's stays theirs.
              archivedBy: {
                $cond: [
                  { $eq: ['$archivedBy', oid(fromUserId)] },
                  to,
                  '$archivedBy',
                ],
              },
              sharedWith: {
                $filter: {
                  input: { $ifNull: ['$sharedWith', []] },
                  as: 'share',
                  cond: { $ne: ['$$share.userId', to] },
                },
              },
              metadata: {
                $mergeObjects: [
                  '$metadata',
                  {
                    [HANDED_OVER]: {
                      $concatArrays: [
                        { $ifNull: [`$metadata.${HANDED_OVER}`, []] },
                        [
                          {
                            from: fromUserId,
                            seq: { $ifNull: ['$nextSeq', 0] },
                          },
                        ],
                      ],
                    },
                  },
                ],
              },
            },
          },
          // The repository the chat works on is each owner's own choice.
          { $unset: 'repository' },
        ],
        { ...opts(unit), updatePipeline: true },
      );
      await this.sessionsChanged(orgId, 'session.owner', ids, unit);
      return ids;
    });
  }

  async markDeletedForErasure(
    orgId: string,
    ids: readonly string[],
    at: number,
    tx?: Tx,
  ): Promise<number> {
    const valid = ids.filter((id) => mongoose.Types.ObjectId.isValid(id));
    if (valid.length === 0 || !validIds(orgId)) return 0;
    return inChangeUnit(tx, async (unit) => {
      const ids =
        // Only the ones not deleted yet: a second erasure request changes nothing a reader sees.
        (
          await ChatSession.find(
            {
              _id: { $in: oids(valid) },
              orgId: oid(orgId),
              isDeleted: { $ne: true },
            },
            { _id: 1 },
            opts(unit),
          )
            .batchSize(valid.length + 1)
            .lean()
        ).map((r) => String(r._id));
      // The marker first: without a replica set there is no transaction, and a row must not announce what failed.
      const marked = await this.markDeletedForErasureIn(orgId, valid, at, unit);
      await this.sessionsChanged(orgId, 'session.deleted', ids, unit);
      return marked;
    });
  }

  private async markDeletedForErasureIn(
    orgId: string,
    valid: readonly string[],
    at: number,
    tx: Tx | undefined,
  ): Promise<number> {
    const result = await ChatSession.updateMany(
      { _id: { $in: oids([...valid]) }, orgId: oid(orgId) },
      [
        {
          $set: {
            isDeleted: true,
            erasureRequestedAt: { $ifNull: ['$erasureRequestedAt', at] },
          },
        },
      ],
      { ...opts(tx), updatePipeline: true },
    );
    return result.matchedCount;
  }

  async listSessionIdsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]> {
    if (!validIds(orgId) || limit <= 0) return [];
    if (after !== null && !mongoose.Types.ObjectId.isValid(after)) return [];
    const sessions = await ChatSession.find(
      {
        orgId: oid(orgId),
        ...(after !== null ? { _id: { $gt: oid(after) } } : {}),
      },
      { _id: 1 },
    )
      .sort({ _id: 1 })
      .limit(limit)
      .read('primary')
      .lean<Array<{ _id: unknown }>>();
    return sessions.map((session) => String(session._id));
  }

  async deleteOrgCitations(orgId: string, limit: number): Promise<number> {
    if (limit <= 0) return 0;
    const batch = await Citation.find({ 'metadata.orgId': orgId }, { _id: 1 })
      .limit(limit)
      .lean<Array<{ _id: mongoose.Types.ObjectId }>>();
    if (batch.length === 0) return 0;
    const deleted = await Citation.deleteMany({
      _id: { $in: batch.map((c) => c._id) },
      'metadata.orgId': orgId,
    });
    return deleted.deletedCount;
  }

  // ---- chat lifecycle
  async markAccessRevoked(
    orgId: string,
    id: string,
    at: number,
  ): Promise<void> {
    if (!validIds(orgId, id)) return;
    await ChatSession.updateOne(
      { _id: oid(id), orgId: oid(orgId), isDeleted: true },
      { $set: { accessRevokedAt: at } },
      { timestamps: false },
    );
  }

  async markEphemeral(
    orgId: string,
    id: string,
    userId: string,
  ): Promise<boolean> {
    if (!validIds(orgId, id, userId)) return false;
    return inChangeUnit(undefined, async (unit) => {
      const result = await ChatSession.updateOne(
        { _id: oid(id), orgId: oid(orgId), userId: oid(userId) },
        {
          $set: {
            isDeleted: true,
            deletedBy: oid(userId),
            deletedAt: 0,
            accessRevokedAt: Date.now(),
          },
        },
        opts(unit),
      );
      if (result.matchedCount === 0) return false;
      await this.sessionsChanged(orgId, 'session.deleted', [id], unit);
      return true;
    });
  }

  listRevocationOwed(
    after: DeletedSessionCursor | null,
    limit: number,
    handedOverBefore?: number,
  ): Promise<DeletedSessionDto[]> {
    return this.listDeleted(
      { deletedAt: { $type: 'number' }, accessRevokedAt: { $exists: false } },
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
      { deletedAt: { $lte: cutoffMs } },
      after,
      limit,
      handedOverBefore,
    );
  }

  // A session whose harness erasure was asked for belongs to that erasure job, which deletes it on its own schedule,
  // unless it was asked for at or before `handedOverBefore`.
  private async listDeleted(
    filter: Record<string, unknown>,
    after: DeletedSessionCursor | null,
    limit: number,
    handedOverBefore?: number,
  ): Promise<DeletedSessionDto[]> {
    if (limit <= 0 || (after !== null && !validIds(after.id))) return [];
    const rows = await ChatSession.find(
      {
        isDeleted: true,
        ...(handedOverBefore === undefined
          ? { erasureRequestedAt: { $exists: false } }
          : {
              $and: [
                {
                  $or: [
                    { erasureRequestedAt: { $exists: false } },
                    { erasureRequestedAt: { $lte: handedOverBefore } },
                  ],
                },
              ],
            }),
        ...filter,
        ...(after !== null
          ? {
              $or: [
                { deletedAt: { $gt: after.deletedAt } },
                { deletedAt: after.deletedAt, _id: { $gt: oid(after.id) } },
              ],
            }
          : {}),
      },
      {
        _id: 1,
        orgId: 1,
        userId: 1,
        sharedWith: 1,
        deletedAt: 1,
        accessRevokedAt: 1,
        erasureRequestedAt: 1,
      },
    )
      .sort({ deletedAt: 1, _id: 1 })
      .limit(limit)
      .read('primary')
      .lean<
        Array<{
          _id: mongoose.Types.ObjectId;
          orgId: mongoose.Types.ObjectId;
          userId: mongoose.Types.ObjectId;
          sharedWith?: Array<{ userId?: mongoose.Types.ObjectId }>;
          deletedAt: number;
          accessRevokedAt?: number;
          erasureRequestedAt?: number;
        }>
      >();
    return rows.map((row) => {
      const owner = String(row.userId);
      return {
        orgId: String(row.orgId),
        id: String(row._id),
        ownerId: owner,
        sharedWithUserIds: [
          ...new Set(
            (row.sharedWith ?? [])
              .map((share) => (share.userId ? String(share.userId) : ''))
              .filter((user) => user !== '' && user !== owner),
          ),
        ],
        deletedAt: row.deletedAt,
        ...(typeof row.accessRevokedAt === 'number'
          ? { accessRevokedAt: row.accessRevokedAt }
          : {}),
        ...(typeof row.erasureRequestedAt === 'number'
          ? { erasureRequestedAt: row.erasureRequestedAt }
          : {}),
      };
    });
  }

  async listSessionAttachmentRefs(
    orgId: string,
    id: string,
  ): Promise<SessionAttachmentRef[]> {
    if (!validIds(orgId, id)) return [];
    const messages = await ChatSessionMessage.find(
      {
        sessionId: oid(id),
        orgId: oid(orgId),
        'attachments.recordId': { $exists: true },
      },
      { 'attachments.recordId': 1, 'attachments.virtualRecordId': 1 },
    )
      .read('primary')
      .lean<
        Array<{
          attachments?: Array<{ recordId?: string; virtualRecordId?: string }>;
        }>
      >();
    return uniqueAttachmentRefs(
      messages.flatMap((message) => message.attachments ?? []),
    );
  }

  async listCarriedAttachments(
    orgId: string,
    recordIds: readonly string[],
    exceptSessionId?: string,
    {
      liveOnly = false,
      ownerOf = new Map(),
    }: { liveOnly?: boolean; ownerOf?: ReadonlyMap<string, string> } = {},
  ): Promise<string[]> {
    if (!validIds(orgId) || recordIds.length === 0) return [];
    if (exceptSessionId !== undefined && !validIds(exceptSessionId)) return [];
    const wanted = new Set(recordIds);
    const rows = await this.carryingRows(
      orgId,
      recordIds,
      ownerOf,
      exceptSessionId,
      liveOnly,
    );
    // A chat not migrated yet carries its attachments only in its legacy copy.
    // shortcut: no index on the legacy attachment path, so this reads the org's unmigrated chats; fine while they drain.
    const legacyFilter = {
      orgId: oid(orgId),
      isMigrated: { $ne: true },
      ...(liveOnly ? { isDeleted: { $ne: true } } : {}),
      'messages.attachments.recordId': { $in: [...wanted] },
      ...(exceptSessionId !== undefined
        ? { _id: { $ne: oid(exceptSessionId) } }
        : {}),
    };
    const legacy = await Promise.all(
      [Conversation, AgentConversation].map((model) =>
        (model as unknown as mongoose.Model<Record<string, unknown>>)
          .find(legacyFilter, { 'messages.attachments.recordId': 1 })
          .read('primary')
          .lean<
            Array<{
              messages?: Array<{ attachments?: Array<{ recordId?: string }> }>;
            }>
          >(),
      ),
    );
    const carried = new Set(rows.map((row) => row.recordId));
    for (const message of legacy
      .flat()
      .flatMap((chat) => chat.messages ?? [])) {
      for (const attachment of message.attachments ?? []) {
        if (attachment.recordId && wanted.has(attachment.recordId))
          carried.add(attachment.recordId);
      }
    }
    return [...carried];
  }

  async listUndatedDeleted(
    after: string | null,
    limit: number,
  ): Promise<UndatedDeletedSession[]> {
    if (limit <= 0 || (after !== null && !validIds(after))) return [];
    const rows = await ChatSession.find(
      {
        isDeleted: true,
        deletedAt: { $exists: false },
        ...(after !== null ? { _id: { $gt: oid(after) } } : {}),
      },
      { _id: 1, orgId: 1, lastActivityAt: 1, updatedAt: 1 },
    )
      .sort({ _id: 1 })
      .limit(limit)
      .read('primary')
      .lean<
        Array<{
          _id: mongoose.Types.ObjectId;
          orgId: mongoose.Types.ObjectId;
          lastActivityAt?: number;
          updatedAt?: Date;
        }>
      >();
    return rows.map((row) => ({
      orgId: String(row.orgId),
      id: String(row._id),
      ...(typeof row.lastActivityAt === 'number'
        ? { lastActivityAt: row.lastActivityAt }
        : {}),
      ...(row.updatedAt instanceof Date
        ? { updatedAt: row.updatedAt.getTime() }
        : {}),
    }));
  }

  async setDeletedAtIfUndated(
    dates: ReadonlyArray<{ orgId: string; id: string; deletedAt: number }>,
  ): Promise<number> {
    const valid = dates.filter((d) => validIds(d.id, d.orgId));
    if (valid.length === 0) return 0;
    const result = await ChatSession.bulkWrite(
      valid.map((d) => ({
        updateOne: {
          filter: {
            _id: oid(d.id),
            orgId: oid(d.orgId),
            isDeleted: true,
            deletedAt: { $exists: false },
          },
          update: { $set: { deletedAt: d.deletedAt } },
          timestamps: false,
        },
      })),
      { ordered: false },
    );
    return result.modifiedCount;
  }

  async listAgentSessionsInProjects(
    after: string | null,
    limit: number,
  ): Promise<AgentSessionInProject[]> {
    if (limit <= 0 || (after !== null && !validIds(after))) return [];
    const rows = await ChatSession.find(
      {
        ...AGENT_IN_PROJECT,
        ...(after !== null ? { _id: { $gt: oid(after) } } : {}),
      },
      AGENT_IN_PROJECT_FIELDS,
    )
      .sort({ _id: 1 })
      .limit(limit)
      .read('primary')
      .lean<AgentInProjectRow[]>();
    return rows.map(agentInProjectOf);
  }

  async findAgentSessionInProject(
    orgId: string,
    id: string,
  ): Promise<AgentSessionInProject | null> {
    if (!validIds(orgId, id)) return null;
    const row = await ChatSession.findOne(
      { ...AGENT_IN_PROJECT, _id: oid(id), orgId: oid(orgId) },
      AGENT_IN_PROJECT_FIELDS,
    )
      .read('primary')
      .lean<AgentInProjectRow>();
    return row ? agentInProjectOf(row) : null;
  }

  async moveAgentSessionOutOfProject(
    session: { orgId: string; id: string; projectId: string },
    accessUpdate: Record<string, unknown>,
  ): Promise<boolean> {
    if (!validIds(session.id, session.orgId, session.projectId)) return false;
    const accessUnset = accessUpdate.$unset as
      Record<string, unknown> | undefined;
    const accessInc = accessUpdate.$inc as Record<string, unknown> | undefined;
    const update = {
      ...accessUpdate,
      $unset: { ...accessUnset, projectId: '', projectVisibility: '' },
      // Merged with the access policy's own `$inc`, never in place of it: both counters move.
      $inc: { ...accessInc, rev: 1 },
    };
    return inChangeUnit(undefined, async (unit) => {
      const result = await ChatSession.updateOne(
        {
          _id: oid(session.id),
          orgId: oid(session.orgId),
          sessionType: 'agent',
          isDeleted: false,
          projectId: oid(session.projectId),
        },
        update,
        { runValidators: true, session: sessionOf(unit) },
      );
      if (result.modifiedCount === 0) return false;
      await this.sessionsChanged(
        session.orgId,
        'session.project',
        [session.id],
        unit,
      );
      return true;
    });
  }

  async dropMigratedLegacyCopies(
    kind: 'chat' | 'agent',
    after: string | null,
    limit: number,
    dryRun: boolean,
  ): Promise<{
    scanned: number;
    matched: number;
    deleted: number;
    next: string | null;
  }> {
    if (limit <= 0 || (after !== null && !validIds(after)))
      return { scanned: 0, matched: 0, deleted: 0, next: null };
    const legacy = (kind === 'chat'
      ? Conversation
      : AgentConversation) as unknown as mongoose.Model<{
      _id: mongoose.Types.ObjectId;
      isMigrated?: boolean;
    }>;
    const page = await legacy
      .find(
        {
          isMigrated: true,
          ...(after !== null ? { _id: { $gt: oid(after) } } : {}),
        },
        { _id: 1 },
      )
      .sort({ _id: 1 })
      .limit(limit)
      .read('primary')
      .lean<Array<{ _id: mongoose.Types.ObjectId }>>();
    const ids = page.map((doc) => doc._id);
    const twins =
      ids.length > 0
        ? await ChatSession.find({ _id: { $in: ids } }, { _id: 1 })
            .read('primary')
            .lean<Array<{ _id: mongoose.Types.ObjectId }>>()
        : [];
    let deleted = 0;
    if (!dryRun && twins.length > 0) {
      const result = await legacy.deleteMany({
        _id: { $in: twins.map((twin) => twin._id) },
        isMigrated: true,
      });
      deleted = result.deletedCount;
    }
    const last = page[page.length - 1];
    return {
      scanned: page.length,
      matched: twins.length,
      deleted,
      next: page.length === limit && last ? String(last._id) : null,
    };
  }
}

/** When a session without `deletedAt` was deleted: its delete set `lastActivityAt` to its own time. */
const uniqueAttachmentRefs = (
  attachments: ReadonlyArray<{ recordId?: string; virtualRecordId?: string }>,
): SessionAttachmentRef[] => {
  const refs = new Map<string, SessionAttachmentRef>();
  for (const attachment of attachments) {
    if (!attachment.recordId) continue;
    const seen = refs.get(attachment.recordId);
    // a ref with a virtual record id wins: the purge removes the vectors through it
    if (seen && (seen.virtualRecordId || !attachment.virtualRecordId)) continue;
    refs.set(attachment.recordId, {
      recordId: attachment.recordId,
      ...(attachment.virtualRecordId
        ? { virtualRecordId: attachment.virtualRecordId }
        : {}),
    });
  }
  return [...refs.values()];
};

const validIds = (...ids: string[]): boolean =>
  ids.every((id) => mongoose.Types.ObjectId.isValid(id));

/** A user id as a field name of the seen map: never a path separator or an operator. */
const SEEN_KEY = /^[A-Za-z0-9_-]{1,128}$/;

interface DeletionRow {
  _id: mongoose.Types.ObjectId;
  orgId: mongoose.Types.ObjectId;
  isDeleted?: boolean;
  deletedBy?: mongoose.Types.ObjectId | null;
  erasureRequestedAt?: number | null;
  updatedAt?: Date;
}

const DELETION_PROJECTION = {
  _id: 1,
  orgId: 1,
  isDeleted: 1,
  deletedBy: 1,
  erasureRequestedAt: 1,
  updatedAt: 1,
} as const;

/** The rows with their message and citation-link counts, in one aggregate. */
async function deletionStates(
  rows: readonly DeletionRow[],
): Promise<SessionDeletionDto[]> {
  if (rows.length === 0) return [];
  const counts = await ChatSessionMessage.aggregate<{
    _id: mongoose.Types.ObjectId;
    messages: number;
    citations: number;
  }>([
    { $match: { sessionId: { $in: rows.map((row) => row._id) } } },
    {
      $group: {
        _id: '$sessionId',
        messages: { $sum: 1 },
        citations: { $sum: { $size: { $ifNull: ['$citations', []] } } },
      },
    },
  ]).read('primary');
  const by = new Map(counts.map((row) => [String(row._id), row]));
  return rows.map((row) => {
    const sessionId = String(row._id);
    return {
      orgId: String(row.orgId),
      sessionId,
      isDeleted: row.isDeleted === true,
      ...(row.deletedBy !== undefined && row.deletedBy !== null
        ? { deletedBy: String(row.deletedBy) }
        : {}),
      ...(typeof row.erasureRequestedAt === 'number'
        ? { erasureRequestedAt: row.erasureRequestedAt }
        : {}),
      ...(row.updatedAt instanceof Date ? { updatedAt: row.updatedAt } : {}),
      messages: by.get(sessionId)?.messages ?? 0,
      citations: by.get(sessionId)?.citations ?? 0,
    };
  });
}
