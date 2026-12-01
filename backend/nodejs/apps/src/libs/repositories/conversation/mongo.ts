/**
 * Mongo implementation of the conversation repository. The queries are the
 * ones the controllers used to run, moved here unchanged (same filters,
 * projections, sorts, lean/populate, options, call order). Ids come in as
 * strings and go out as strings; Mongoose casts them the way it always did.
 */
import { randomUUID } from 'crypto';
import mongoose from 'mongoose';
import { ChatSession } from '../../../modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../modules/enterprise_search/schema/chat.session.message.schema';
import { ChatAnswerClosure } from '../../../modules/enterprise_search/schema/chat.answer.closure.schema';
import Citation from '../../../modules/enterprise_search/schema/citation.schema';
import { Conversation } from '../../../modules/enterprise_search/schema/conversation.schema';
import { AgentConversation } from '../../../modules/enterprise_search/schema/agent.conversation.schema';
import { CONVERSATION_STATUS } from '../../../modules/enterprise_search/constants/constants';
import { ConflictError, NotFoundError } from '../errors';
import { InternalServerError } from '../../errors/http.errors';
import { Logger } from '../../services/logger.service';
import { toPlain } from '../plain';
import { sessionOf } from '../mongo';
import {
  replacedLabelHistory,
  sealAnswerForStorage,
  withoutLabelFields,
  type StoredLabelFields,
} from '../../../modules/enterprise_search/services/conversation/privacy/label';
import { asQueryFilter } from '../../utils/mongo-filter';
import type {
  IChatAttachmentRef,
  IChatSessionDocument,
  IChatSessionMessageDocument,
} from '../../../modules/enterprise_search/types/conversation.interfaces';
import type { Tx } from '../uow';
import { withTiebreak } from '../sort';
import { MESSAGE_LABEL_FIELDS } from './message-label-fields';
import * as answerShares from './answer-shares/mongo';
import { unusedCitationIds } from './citations';
import type {
  AgentArchiveGroup,
  AnswerClosureDoc,
  AnswerConsentDto,
  AnswerRowRef,
  ArchivedSearchResult,
  AttachmentsAndCitedRecords,
  ChatSessionDto,
  CitationDto,
  ClosedShareRequestState,
  ConversationRepository,
  AnswerConsentChange,
  EndedAnswerShare,
  NewAnswerShare,
  ShareRequestDto,
  MessageDto,
  MessageLabelRow,
  MessageRow,
  NewCitation,
  NewMessage,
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
  HarnessVersionDto,
  HarnessLedgerDto,
  ErasureRequestDto,
  SessionDeletionDto,
  UserSessionDto,
  ShareMarkRow,
  DeletedSessionCursor,
  DeletedSessionDto,
  UndatedDeletedSession,
  SessionAttachmentRef,
} from './types';
import { MAX_ANSWER_LOOKUP, SessionExistsError } from './types';

const DUPLICATE_KEY = 11000;

const logger = new Logger({ service: 'conversation-repository' });

const oid = (id: string): mongoose.Types.ObjectId =>
  new mongoose.Types.ObjectId(id);
const oids = (ids: string[]): mongoose.Types.ObjectId[] => ids.map(oid);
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
          { title: { $regex: q.search, $options: 'i' } },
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
  modelInfo: 1,
  projectId: 1,
  projectVisibility: 1,
  metadata: 1,
  agentKey: 1,
};

/** A message row as it leaves the repository: never with its label, which no caller returns to a client. */
const msgOf = (doc: unknown): MessageDto =>
  withoutLabelFields(toPlain<MessageDto>(doc));

/** How often a replacement reads the row again after another write moved its version; then it writes anyway. */
const LABEL_WRITE_ATTEMPTS = 3;

const toRow = (dto: MessageDto): MessageRow => ({ dto });

export class MongoConversationRepository implements ConversationRepository {
  isConnected(): boolean {
    return (
      (mongoose.connection as mongoose.Connection | undefined)?.readyState ===
      mongoose.ConnectionStates.connected
    );
  }

  async findById(id: string): Promise<ChatSessionDto | null> {
    const doc = await ChatSession.findById(id);
    return doc ? toPlain<ChatSessionDto>(doc) : null;
  }

  // ---- sessions: create and read
  async openSession(
    fields: NewSession,
    firstMessage: NewMessage,
    tx?: Tx,
  ): Promise<ChatSessionDto> {
    const saved = await this.createSession(fields, tx);
    await this.appendMessages(saved._id, fields.orgId, [firstMessage], tx);
    return saved;
  }

  async createSession(fields: NewSession, tx?: Tx): Promise<ChatSessionDto> {
    const { id, metadata, ...rest } = fields;
    let saved;
    try {
      saved = await new ChatSession({
        ...rest,
        ...(id && { _id: id }),
        ...(metadata && { metadata: new Map(Object.entries(metadata)) }),
      }).save(opts(tx));
    } catch (error) {
      if (id && (error as { code?: unknown }).code === DUPLICATE_KEY) {
        throw new SessionExistsError(id);
      }
      throw error;
    }
    return toPlain<ChatSessionDto>(saved);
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
    return doc ? toPlain<ChatSessionDto>(doc) : null;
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
      return doc ? toPlain<ChatSessionDto>(doc) : null;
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
    return doc ? toPlain<ChatSessionDto>(doc) : null;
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
    return doc ? toPlain<ChatSessionDto>(doc) : null;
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
    return docs.map((d) => toPlain<ChatSessionDto>(d));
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
    return doc ? toPlain<ChatSessionDto>(doc) : null;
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
    return doc ? toPlain<ChatSessionDto>(doc) : null;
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
    return doc ? toPlain<ChatSessionDto>(doc) : null;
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
      return doc ? toPlain<ChatSessionDto>(doc) : null;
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
    return doc ? toPlain<ChatSessionDto>(doc) : null;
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
    return doc ? toPlain<ChatSessionDto>(doc) : null;
  }

  async findVisibleSummary(
    q: SessionListQuery,
  ): Promise<SessionSummary | null> {
    const row = await ChatSession.findOne(buildSessionFilter(q))
      .select(SUMMARY_FIELDS)
      .lean()
      .exec();
    return row ? toPlain<SessionSummary>(row) : null;
  }

  async listSessions(q: SessionListQuery): Promise<SessionPage> {
    const filter = buildSessionFilter(q);
    let selection = ChatSession.find(filter)
      .sort(withTiebreak(q.sort))
      .skip(q.skip)
      .limit(q.limit)
      .select('-__v');
    if (q.omitSharedWith)
      selection = selection.select('-sharedWith -isPinned') as typeof selection;
    const [rows, total] = await Promise.all([
      selection.lean().exec(),
      ChatSession.countDocuments(asQueryFilter<IChatSessionDocument>(filter)),
    ]);
    return { rows: toPlain<ChatSessionDto[]>(rows), total };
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
    const rows = await ChatSession.find(filter)
      .sort(withTiebreak(q.sort))
      .skip(q.skip)
      .limit(q.limit)
      .select('-__v')
      .select('-sharedWith')
      .lean()
      .exec();
    return toPlain<ChatSessionDto[]>(rows);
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
        { title: { $regex: q.escapedSearch, $options: 'i' } },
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
    return { rows: toPlain(rows), assistantCount, agentCount };
  }

  async listArchivedAgentGroups(q: {
    orgId: string;
    userId: string;
    deletedAgentKeys: string[] | null;
    agentSkip: number;
    agentLimit: number;
    chatsPerAgent: number;
  }): Promise<{ groups: AgentArchiveGroup[]; totalAgents: number }> {
    const filter: Record<string, unknown> = {
      orgId: oid(q.orgId),
      $or: [{ userId: oid(q.userId) }],
      isArchived: true,
      archivedBy: { $exists: true },
      isDeleted: false,
      sessionType: 'agent',
    };
    if (q.deletedAgentKeys !== null)
      filter.agentKey = { $nin: q.deletedAgentKeys };
    const [countRows, rawGroups] = await Promise.all([
      ChatSession.aggregate<{ totalAgentCount: number }>([
        { $match: filter },
        { $group: { _id: '$agentKey' } },
        { $count: 'totalAgentCount' },
      ]),
      ChatSession.aggregate([
        { $match: filter },
        { $sort: { lastActivityAt: -1 as const, _id: -1 as const } },
        { $project: { __v: 0, messages: 0, nextSeq: 0, sessionType: 0 } },
        {
          $group: {
            _id: '$agentKey',
            conversations: { $push: '$$ROOT' },
            totalCount: { $sum: 1 },
            latestActivity: { $first: '$lastActivityAt' },
          },
        },
        { $sort: { latestActivity: -1 as const, _id: 1 as const } },
        { $skip: q.agentSkip },
        { $limit: q.agentLimit },
        {
          $project: {
            agentKey: '$_id',
            conversations: { $slice: ['$conversations', q.chatsPerAgent] },
            totalCount: 1,
          },
        },
      ]),
    ]);
    return {
      groups: toPlain<AgentArchiveGroup[]>(rawGroups),
      totalAgents: countRows[0]?.totalAgentCount ?? 0,
    };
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
    const rows = await ChatSessionMessage.aggregate<{
      _id: mongoose.Types.ObjectId;
    }>([
      {
        $match: {
          orgId: oid(orgId),
          sessionId: { $in: own.slice(0, limit).map((row) => row._id) },
          // A row with no author is the owner's: only the owner added turns before authorship was stored.
          authorUserId: { $in: [owner, null] },
          requestedBy: { $in: [owner, null] },
          messageType: { $ne: 'tool_call' },
          content: { $regex: escapedSearch, $options: 'i' },
        },
      },
      { $group: { _id: '$sessionId' } },
      // One more than asked for tells whether the search was cut short.
      { $limit: limit + 1 },
    ]);
    return {
      ids: rows.slice(0, limit).map((r) => String(r._id)),
      truncated: rows.length > limit || own.length > limit,
    };
  }

  async listVisibleSummaries(
    orgId: string,
    userId: string,
    ids: string[],
    accessibleProjectIds: string[],
  ): Promise<VisibleSummaryRow[]> {
    const userObjectId = oid(userId);
    const sessions = await ChatSession.find(
      {
        _id: { $in: oids(ids) },
        orgId: oid(orgId),
        isDeleted: { $ne: true },
        compareOf: { $exists: false },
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
    return { rows: toPlain<ChatSessionDto[]>(rows), total };
  }

  async countByProject(
    orgId: string,
    userId: string,
    projectIds: string[],
  ): Promise<Map<string, number>> {
    if (projectIds.length === 0) return new Map();
    const counts = await ChatSession.aggregate<{
      _id: mongoose.Types.ObjectId;
      count: number;
    }>([
      {
        $match: {
          orgId: oid(orgId),
          projectId: { $in: oids(projectIds) },
          isDeleted: false,
          compareOf: { $exists: false },
          $or: [{ userId: oid(userId) }, { projectVisibility: 'project' }],
        },
      },
      { $group: { _id: '$projectId', count: { $sum: 1 } } },
    ]);
    return new Map(counts.map((c) => [c._id.toString(), c.count]));
  }

  async listBranches(
    orgId: string,
    parentId: string,
    userId: string,
    tx?: Tx,
  ): Promise<ChatSessionDto[]> {
    const rows = await ChatSession.find(
      {
        compareOf: oid(parentId),
        orgId: oid(orgId),
        userId: oid(userId),
        isDeleted: false,
      },
      null,
      opts(tx),
    )
      .sort({ _id: 1 })
      .lean()
      .exec();
    return toPlain<ChatSessionDto[]>(rows);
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
    return toPlain<ChatSessionDto[]>(rows);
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

  async unlinkProject(projectId: string, tx?: Tx): Promise<void> {
    await ChatSession.updateMany(
      { projectId: oid(projectId) },
      { $unset: { projectId: '', projectVisibility: '' } },
      opts(tx),
    );
  }

  async unlinkFromProject(
    orgId: string,
    sessionId: string,
    projectId: string,
  ): Promise<void> {
    await ChatSession.updateOne(
      { _id: oid(sessionId), orgId: oid(orgId), projectId: oid(projectId) },
      { $unset: { projectId: '', projectVisibility: '' } },
    );
  }

  // ---- sessions: change
  async recordRunState(
    id: string,
    change: RunStateChange,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const conversation = await ChatSession.findOne({ _id: id }, null, opts(tx));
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
        messageId: change.appendError.messageId as never,
        stack: change.appendError.stack,
        metadata: change.appendError.metadata,
      });
    }
    const saved = await conversation.save(opts(tx));
    return toPlain<ChatSessionDto>(saved);
  }

  async setTitle(
    id: string,
    title: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const conv = await ChatSession.findOne(
      { _id: id },
      null,
      tx ? opts(tx) : {},
    );
    if (!conv) return null;
    conv.title = title;
    await conv.save(tx ? (opts(tx) ?? {}) : {});
    return toPlain<ChatSessionDto>(conv);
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
    },
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const updateObject: Record<string, unknown> = {};
    if (patch.isShared !== undefined) updateObject.isShared = patch.isShared;
    updateObject.sharedWith = patch.sharedWith;
    // An undefined value is dropped from an update, so the link is unset explicitly.
    if (patch.clearShareLink) updateObject.$unset = { shareLink: 1 };
    const updated = await ChatSession.findOneAndUpdate(
      { _id: id, ...kindFilter(scope) },
      updateObject,
      {
        returnDocument: 'after',
        session: sessionOf(tx),
        runValidators: true,
      },
    );
    return updated ? toPlain<ChatSessionDto>(updated) : null;
  }

  async setArchived(
    scope: SessionScope,
    id: string,
    archived: { by: string } | null,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const set = archived
      ? {
          isArchived: true,
          archivedBy: archived.by,
          lastActivityAt: Date.now(),
        }
      : { isArchived: false, archivedBy: null, lastActivityAt: Date.now() };
    const updated = await ChatSession.findOneAndUpdate(
      { _id: id, ...kindFilter(scope) },
      // An archived chat is out of the list; restoring it must not bring back a pin the owner no longer remembers.
      archived && scope.kind === 'chat'
        ? { $set: set, $unset: { isPinned: 1 } }
        : { $set: set },
      { returnDocument: 'after', session: sessionOf(tx), runValidators: true },
    ).exec();
    if (updated && archived) {
      await this.discardBranchesQuietly(String(updated.orgId), id, tx);
    }
    return updated ? toPlain<ChatSessionDto>(updated) : null;
  }

  async discardSession(
    id: string,
    orgId: string,
    tx?: Tx,
    { onlyDeleted = false }: { onlyDeleted?: boolean } = {},
  ): Promise<{ sessions: number; messages: number }> {
    // row-writer-exempt: removes a fork that failed half-way, or an erased chat; nobody reads it again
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
    return updated ? toPlain<ChatSessionDto>(updated) : null;
  }

  async softDelete(
    id: string,
    actor: SessionActor,
    tx?: Tx,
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
    await this.discardBranchesQuietly(actor.orgId, id, tx);

    const sessionMessages = await ChatSessionMessage.find(
      { sessionId: id },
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
      session: toPlain<ChatSessionDto>(updatedConversation),
      citationIds: citationIds.map(String),
    };
  }

  async softDeleteAgent(
    id: string,
    userId: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null> {
    const session = sessionOf(tx);
    const conversation = await ChatSession.findOne({ _id: id }, null, {
      session,
    });
    if (!conversation) return null;
    const now = Date.now();
    conversation.isDeleted = true;
    conversation.deletedBy = userId as never;
    conversation.lastActivityAt = now;
    conversation.deletedAt = now;
    const updated = await conversation.save({ session });
    // Deletion bookkeeping is not part of the session's response shape (the PostgreSQL store never returns it).
    const { deletedAt: _deletedAt, ...saved } = toPlain<
      ChatSessionDto & { deletedAt?: number }
    >(updated, { json: true });
    return saved;
  }

  async softDeleteByAgent(
    orgId: string,
    agentKey: string,
    deletedBy: string | null,
    tx?: Tx,
  ): Promise<number> {
    if (!agentKey) return 0;
    return this.softDeleteWhere({ orgId: oid(orgId), agentKey }, deletedBy, tx);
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
  ): Promise<number> {
    if (!validIds(orgId, userId)) return 0;
    return this.softDeleteWhere(
      { orgId: oid(orgId), userId: oid(userId) },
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
    const now = Date.now();
    const result = await ChatSession.updateMany(
      { ...filter, isDeleted: { $ne: true } },
      {
        $set: {
          isDeleted: true,
          ...(deletedBy ? { deletedBy: oid(deletedBy) } : {}),
          lastActivityAt: now,
          deletedAt: deletedAt ?? now,
        },
      },
      opts(tx),
    );
    return result.modifiedCount;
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
    const updated = await ChatSession.findOneAndUpdate(
      { _id: id, ...scopeFilter(scope) },
      update,
      { returnDocument: 'after' },
    );
    return updated ? toPlain<ChatSessionDto>(updated) : null;
  }

  async setProjectVisibility(
    scope: SessionScope,
    id: string,
    visibility: 'private' | 'project',
  ): Promise<ChatSessionDto | null> {
    const updated = await ChatSession.findOneAndUpdate(
      { _id: id, ...scopeFilter(scope) },
      { $set: { projectVisibility: visibility } },
      { returnDocument: 'after' },
    );
    return updated ? toPlain<ChatSessionDto>(updated) : null;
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
  ): Promise<RunReservation | null> {
    const filter = {
      _id: id,
      orgId: actor.orgId,
      isDeleted: false,
      ...scopeFilter(scope),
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
        status: CONVERSATION_STATUS.INPROGRESS,
        activeRunId: r.runId,
      },
      { $set: { status: r.previousStatus } },
    ).lean();
  }

  async touchRun(id: string, runId?: string): Promise<void> {
    await ChatSession.updateOne(
      {
        _id: id,
        status: CONVERSATION_STATUS.INPROGRESS,
        ...(runId ? { activeRunId: runId } : {}),
      },
      { $set: { lastActivityAt: Date.now() } },
      { timestamps: false },
    );
  }

  // ---- messages
  /**
   * Allocates a contiguous block of `seq` numbers with an atomic `$inc` on the
   * session's counter, then inserts. Race-free; the unique `{sessionId, seq}`
   * index is the backstop. `seq` is a sort key only: gaps are legal.
   */
  private async allocateSeq(
    sessionId: string,
    n: number,
    tx?: Tx,
  ): Promise<number> {
    // A deleted session takes no new rows: one landing during its purge would be left for no purge to find.
    const updated = await ChatSession.findOneAndUpdate(
      { _id: sessionId, isDeleted: { $ne: true } },
      { $inc: { nextSeq: n } },
      {
        returnDocument: 'after',
        projection: { nextSeq: 1 }, // overrides the schema's `select: false` for this one read
        session: sessionOf(tx),
      },
    );
    if (!updated)
      throw new NotFoundError(
        'Chat session not found while allocating message sequence',
      );
    return updated.nextSeq as number;
  }

  async appendMessages(
    sessionId: string,
    orgId: string,
    messages: NewMessage[],
    tx?: Tx,
  ): Promise<MessageDto[]> {
    if (messages.length === 0) return [];
    const endSeq = await this.allocateSeq(sessionId, messages.length, tx);
    const startSeq = endSeq - messages.length + 1;
    // row-writer-exempt: fork copies into a new chat, or a compare adopt in the owner's own chat (refused in shared chats); the owner's view reloads after either
    const inserted = await ChatSessionMessage.insertMany(
      messages.map((message, i) => ({
        ...sealAnswerForStorage(message),
        sessionId,
        orgId,
        seq: startSeq + i,
      })),
      { ordered: true, session: sessionOf(tx) },
    );
    return inserted.map(msgOf);
  }

  /**
   * Wholesale replace, preserving `_id`/`sessionId`/`orgId`/`seq` (regeneration discards the old content). The
   * label of the version it replaces is archived whole in the same write.
   */
  async replaceMessage(
    messageId: string,
    orgId: string,
    newContent: NewMessage,
    tx?: Tx,
  ): Promise<MessageDto | null> {
    // The history comes from the stored row, never from the new content.
    const { labelHistory: _carried, ...next } =
      sealAnswerForStorage(newContent);
    for (let attempt = 1; ; attempt += 1) {
      const existing = (await ChatSessionMessage.findOne(
        { _id: messageId, orgId },
        '+provenance +labelHistory +consentTo',
        { session: sessionOf(tx), lean: true },
      )) as
        | (StoredLabelFields & {
            sessionId: unknown;
            orgId: unknown;
            seq: number;
          })
        | null;
      if (!existing) return null;
      const keep = new Set(citationIdsOf([newContent as never]));
      const dropped = citationIdsOf([existing as never]).filter(
        (id) => !keep.has(id),
      );
      const labelHistory = replacedLabelHistory(existing);
      const sameVersion =
        typeof existing.labelVer === 'string'
          ? { labelVer: existing.labelVer }
          : { labelVer: { $exists: false } };
      // row-writer-exempt: not called: utils.ts writes and stamps these rows; kept for the store interface
      const replaced = await ChatSessionMessage.findOneAndReplace(
        {
          _id: messageId,
          orgId,
          ...(attempt < LABEL_WRITE_ATTEMPTS && sameVersion),
        },
        {
          ...next,
          ...(labelHistory && { labelHistory }),
          sessionId: existing.sessionId,
          orgId: existing.orgId,
          seq: existing.seq,
        },
        {
          returnDocument: 'after',
          session: sessionOf(tx),
          runValidators: true,
        },
      );
      if (replaced) {
        await this.dropCitations(orgId, dropped, tx);
        return msgOf(replaced);
      }
      if (attempt >= LABEL_WRITE_ATTEMPTS) return null;
    }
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
  }

  async deleteMessages(
    messageIds: string[],
    orgId: string,
    tx?: Tx,
    sessionId?: string,
  ): Promise<number> {
    if (messageIds.length === 0) return 0;
    // row-writer-exempt: a compare adopt removes the owner's own later rows in their own chat (refused in shared chats)
    const result = await ChatSessionMessage.deleteMany(
      { _id: { $in: messageIds }, orgId, ...(sessionId ? { sessionId } : {}) },
    const filter = {
      _id: { $in: messageIds },
      orgId,
      ...(sessionId ? { sessionId } : {}),
    };
    const cited = await ChatSessionMessage.find(
      { ...filter, 'citations.0': { $exists: true } },
      { citations: 1 },
      opts(tx),
    ).lean();
    const result = await ChatSessionMessage.deleteMany(filter, opts(tx));
    await this.dropCitations(orgId, citationIdsOf(cited), tx);
    return result.deletedCount;
  }

  async updateUserQueryContent(
    messageId: string,
    orgId: string,
    sessionId: string,
    content: string,
    attachments?: IChatAttachmentRef[],
    tx?: Tx,
  ): Promise<MessageDto | null> {
    // row-writer-exempt: not called: utils.ts updateUserQueryContent writes and stamps the row; kept for the store interface
    const updated = await ChatSessionMessage.findOneAndUpdate(
      { _id: messageId, orgId, sessionId, messageType: 'user_query' },
      { $set: { content, ...(attachments ? { attachments } : {}) } },
      { returnDocument: 'after', session: sessionOf(tx) },
    );
    return updated ? msgOf(updated) : null;
  }

  async appendFeedback(
    messageId: string,
    orgId: string,
    feedback: unknown,
    tx?: Tx,
  ): Promise<MessageDto | null> {
    // row-writer-exempt: not called: utils.ts writes and stamps feedback; kept for the store interface
    const updated = await ChatSessionMessage.findOneAndUpdate(
      { _id: messageId, orgId },
      { $push: { feedback } },
      { returnDocument: 'after', session: sessionOf(tx), runValidators: true },
    );
    return updated ? msgOf(updated) : null;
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
      .select(MESSAGE_LABEL_FIELDS.join(' '))
      .lean()
      .exec();
    for (const row of rows) {
      const plain = toPlain<MessageLabelRow>(row);
      out.set(plain._id, plain);
    }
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
        ],
      }),
    )
      .select(MESSAGE_LABEL_FIELDS.join(' '))
      .lean()
      .exec();
    return rows.map((row) => toPlain<MessageLabelRow>(row));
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
  ): Promise<MessageDto | null> {
    const doc = await ChatSessionMessage.findOne(
      { _id: messageId, sessionId, orgId },
      null,
      opts(tx),
    );
    return doc ? msgOf(doc) : null;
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
      afterSeq?: number;
      maxSeq?: number;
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
      afterSeq,
      maxSeq,
    } = q;
    if (limit !== undefined && limit <= 0) return [];
    let query = ChatSessionMessage.find({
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
    }).sort({
      seq: order === 'desc' ? -1 : 1,
    });
    if (withLabels) query = query.select('+label') as typeof query;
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
    return rows.map((row) => toRow(msgOf(row)));
  }

  async listMessagesOfSessions(
    sessionIds: string[],
    q: { orgId: string; withCitations?: boolean },
  ): Promise<Map<string, MessageRow[]>> {
    const out = new Map<string, MessageRow[]>();
    if (sessionIds.length === 0) return out;
    let query = ChatSessionMessage.find({
      sessionId: { $in: sessionIds },
      orgId: q.orgId,
    }).sort({ seq: 1 });
    if (q.withCitations) {
      query = query.populate({
        path: 'citations.citationId',
        model: 'citation',
        select: '-__v',
      });
    }
    for (const row of await query.lean().exec()) {
      const dto = msgOf(row);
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
  ): Promise<string[]> {
    const rows = await ChatSessionMessage.find(
      {
        sessionId,
        orgId,
        seq: { $lte: lastSeq },
        content: { $regex: '::artifact\\[' },
      },
      { content: 1 },
    ).lean();
    return rows.map((row) => {
      const { content } = row as { content?: unknown };
      return typeof content === 'string' ? content : '';
    });
  }

  async countMessages(sessionId: string, orgId: string): Promise<number> {
    return ChatSessionMessage.countDocuments({ sessionId, orgId });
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
      { sessionId },
      { attachments: 1, citations: 1 },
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
    const session = sessionOf(tx);
    const saved = await Promise.all(
      cs.map((c) => {
        const doc = new Citation(c);
        return session ? doc.save({ session }) : doc.save();
      }),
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
    return deleted.deletedCount;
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
      '+sessionType +nextSeq +harnessVersion +harnessLedger +erasureRequestedAt',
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
      ...rest
    } = toPlain<
      ChatSessionDto & {
        harnessVersion?: HarnessVersionDto;
        harnessLedger?: HarnessLedgerDto | null;
        erasureRequestedAt?: number | null;
      }
    >(row);
    return {
      session: rest,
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
    };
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
      Object.keys($set).length > 0 ? { $set } : {},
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
    const expired = await ChatSession.updateOne(
      {
        _id: oid(id),
        orgId: oid(orgId),
        isDeleted: false,
        lastActivityAt: { $lt: before },
      },
      { $set: { isDeleted: true, erasureRequestedAt: at } },
      opts(tx),
    );
    return expired.modifiedCount === 1;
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

  async findAttachmentCarriers(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<Map<string, string>> {
    const carried = new Map<string, string>();
    if (!validIds(orgId) || recordIds.length === 0) return carried;
    const wanted = new Set(recordIds);
    const messages = await ChatSessionMessage.find(
      { orgId: oid(orgId), 'attachments.recordId': { $in: [...wanted] } },
      { sessionId: 1, 'attachments.recordId': 1 },
    )
      .read('primary')
      .lean<
        Array<{
          sessionId: mongoose.Types.ObjectId;
          attachments?: Array<{ recordId: string }>;
        }>
      >();
    for (const message of messages) {
      for (const attachment of message.attachments ?? []) {
        const id = attachment.recordId;
        if (wanted.has(id) && !carried.has(id))
          carried.set(id, String(message.sessionId));
      }
    }
    return carried;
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
      found.set(String(session._id), session.title ?? '');
    return found;
  }

  async listOwnedForHandover(
    orgId: string,
    userId: string,
  ): Promise<Array<{ sessionId: string; shared: boolean }>> {
    if (!validIds(orgId, userId)) return [];
    const owned = await ChatSession.find(
      { orgId: oid(orgId), userId: oid(userId), isDeleted: { $ne: true } },
      { _id: 1, isShared: 1, sharedWith: 1 },
    )
      .sort({ _id: 1 })
      .read('primary')
      .lean<
        Array<{ _id: unknown; isShared?: boolean; sharedWith?: unknown[] }>
      >();
    return owned.map((session) => ({
      sessionId: String(session._id),
      shared:
        session.isShared === true && (session.sharedWith ?? []).length > 0,
    }));
  }

  async transferOwners(
    orgId: string,
    ids: readonly string[],
    fromUserId: string,
    toUserId: string,
    tx?: Tx,
  ): Promise<number> {
    const valid = ids.filter((id) => mongoose.Types.ObjectId.isValid(id));
    if (valid.length === 0 || !validIds(orgId, fromUserId, toUserId)) return 0;
    const to = oid(toUserId);
    const result = await ChatSession.updateMany(
      { _id: { $in: oids(valid) }, orgId: oid(orgId), userId: oid(fromUserId) },
      {
        $set: { userId: to, initiator: to },
        $pull: { sharedWith: { userId: to } },
      },
      opts(tx),
    );
    return result.matchedCount;
  }

  async markDeletedForErasure(
    orgId: string,
    ids: readonly string[],
    at: number,
    tx?: Tx,
  ): Promise<number> {
    const valid = ids.filter((id) => mongoose.Types.ObjectId.isValid(id));
    if (valid.length === 0 || !validIds(orgId)) return 0;
    const result = await ChatSession.updateMany(
      { _id: { $in: oids(valid) }, orgId: oid(orgId) },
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
    );
    return result.matchedCount > 0;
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
    { liveOnly = false }: { liveOnly?: boolean } = {},
  ): Promise<string[]> {
    if (!validIds(orgId) || recordIds.length === 0) return [];
    if (exceptSessionId !== undefined && !validIds(exceptSessionId)) return [];
    const wanted = new Set(recordIds);
    const messages = await ChatSessionMessage.find(
      {
        orgId: oid(orgId),
        'attachments.recordId': { $in: [...wanted] },
        ...(exceptSessionId !== undefined
          ? { sessionId: { $ne: oid(exceptSessionId) } }
          : {}),
      },
      { sessionId: 1, 'attachments.recordId': 1 },
    )
      .read('primary')
      .lean<
        Array<{
          sessionId?: unknown;
          attachments?: Array<{ recordId?: string }>;
        }>
      >();
    const live = liveOnly
      ? new Set(
          (
            await ChatSession.find(
              {
                orgId: oid(orgId),
                _id: {
                  $in: [...new Set(messages.map((m) => m.sessionId))] as never,
                },
                isDeleted: { $ne: true },
              },
              { _id: 1 },
            )
              .read('primary')
              .lean()
          ).map((s) => String(s._id)),
        )
      : null;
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
    const carried = new Set<string>();
    for (const message of [
      ...messages.filter(
        (m) =>
          live === null ||
          live.has(String(m.sessionId as { toString(): string })),
      ),
      ...legacy.flat().flatMap((chat) => chat.messages ?? []),
    ]) {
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
