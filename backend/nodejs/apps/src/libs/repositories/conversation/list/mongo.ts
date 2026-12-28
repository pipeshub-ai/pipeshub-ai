/**
 * Conversation lists on MongoDB: who a list shows (`ListScope`: the default policy's rule, or an access policy's own
 * condition), what of them (`ConversationListFilter`), and the page, count and content search of one list.
 *
 * Every list filter is composed so that MongoDB reads an access `$or` branch by branch in index order
 * (`composeListFilter`), never one `$or` under an `$and`, which it reads in full and sorts in memory.
 */
import mongoose, { QueryFilter, type QueryOptions } from 'mongoose';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import {
  ChatSessionMessage,
  NOT_REMOVED,
} from '../../../../modules/enterprise_search/schema/chat.session.message.schema';
import type {
  IChatSessionDocument,
  IChatSessionMessageDocument,
} from '../../../../modules/enterprise_search/types/conversation.interfaces';
import { asQueryFilter } from '../../../utils/mongo-filter';
import { THREAD_TITLE, UNTITLED_CHAT } from '../../../utils/quoted-selection';
import { THREAD_FORMS } from '../../../utils/thread-text';
import { schemaExtensions } from '../../../../edition-schemas';
import { defaultListSelect } from '../../../../modules/enterprise_search/schema/schema-extensions';
import { toPlain } from '../../plain';
import { withoutHandOvers } from '../chat-files';
import { handedOverChats, notAnEarlierOwners } from '../hand-overs/mongo';
import { withoutOthersTurns } from '../hand-overs/rows';
import { UNNAMED_FAILURE } from '../hand-overs/turn-writer';
import {
  PROJECT_LIST_ORDER,
  type ListIndex,
  ownSectionClause,
  projectSectionIndexes,
  readWithHint,
  sharedSectionClauses,
} from './mongo-hints';
import type {
  AgentArchiveGroup,
  ChatSessionDto,
  ContentCandidates,
  ContentSearchLimits,
  MatchingAnswer,
  ConversationListFilter,
  ConversationListPart,
  ConversationListQuery,
  EditionSessionFilter,
  ListAccess,
  ListScope,
} from '../types';

type Filter = QueryFilter<IChatSessionDocument>;

const oid = (id: string): mongoose.Types.ObjectId =>
  new mongoose.Types.ObjectId(id);

const NO_MATCH: Filter = { $and: [{ _id: { $in: [] } }] };

/** The rows an answer is stored as, which the reader check shows or not. */
const ANSWER_ROW_TYPES = ['bot_response', 'error'];

function kindClause(access: ListAccess): Filter {
  if (access.kind === 'any') return {};
  if (access.kind === 'chat') return { sessionType: 'chat' };
  return {
    sessionType: 'agent',
    ...(access.agentKey !== undefined && { agentKey: access.agentKey }),
  };
}

/**
 * The default policy's rule: always `{ $and: [clause] }`, so conditions added after it cannot overwrite its `$or`.
 * Without `archiveRules` the ways keep no archive rule of their own, for a caller that applies one across them.
 */
export function accessFilter(
  orgId: string,
  userId: string,
  access: ListAccess,
  archiveRules = true,
): Filter {
  const branches: Filter[] = [];
  if (access.owned) {
    branches.push({ userId: oid(userId) });
  }
  // Each branch keeps its own archive rule (as `accessPaths` reads it), whatever archive state the list asks for.
  if (access.shareRows) {
    branches.push({
      isShared: true,
      sharedWith: { $elemMatch: { userId: oid(userId) } },
      // the owner archiving an agent chat takes it away from the people it was shared with
      ...(archiveRules && {
        $nor: [
          { isArchived: true, sessionType: 'agent' },
          { isArchived: true, agentKey: { $exists: true } },
        ],
      }),
    });
  }
  if (access.projectIds.length > 0) {
    branches.push({
      projectVisibility: 'project',
      projectId: { $in: access.projectIds.map(oid) },
      ...(archiveRules && { isArchived: { $ne: true } }),
    });
  }
  if (branches.length === 0) {
    return NO_MATCH;
  }
  return {
    $and: [
      {
        orgId: oid(orgId),
        isDeleted: false,
        // A temporary chat is reached by its id alone, never through a list or a search.
        isTemporary: { $ne: true },
        ...kindClause(access),
        ...(access.excludedProjectIds?.length && {
          projectId: { $nin: access.excludedProjectIds.map(oid) },
        }),
        $or: branches,
      },
    ],
  };
}

export const scopeFilter = (
  orgId: string,
  userId: string,
  scope: ListScope,
  archiveRules = true,
): Filter =>
  scope.editionFilter
    ? { $and: [scope.editionFilter, { isTemporary: { $ne: true } }] }
    : accessFilter(orgId, userId, scope.access, archiveRules);

const ARCHIVED: Record<ConversationListFilter['archived'], Filter> = {
  no: { isArchived: false },
  notTrue: { isArchived: { $ne: true } },
  only: { isArchived: true, archivedBy: { $exists: true } },
  any: {},
};

function stateFilter(f: ConversationListFilter): Filter {
  return {
    ...(f.editionState ?? ARCHIVED[f.archived]),
    ...(f.chatsOnly && { sessionType: 'chat' }),
    ...(f.status !== undefined && { status: f.status }),
    ...(f.agentKeysExcluded && {
      agentKey: { $nin: [...f.agentKeysExcluded] },
    }),
    // A Compare models branch is opened by its id, never listed.
    ...(f.id !== undefined
      ? { _id: oid(f.id) }
      : { compareOf: { $exists: false } }),
  };
}

/** The request's project, date range and `shared` constraints as one clause. */
function constraintFilter(f: ConversationListFilter): Filter {
  const out: Filter = {};
  if (f.projectFilter?.kind === 'unassigned')
    out.projectId = { $exists: false };
  else if (f.projectFilter) out.projectId = oid(f.projectFilter.id);
  if (f.startDate || f.endDate) {
    out.createdAt = {
      ...(f.startDate && { $gte: f.startDate }),
      ...(f.endDate && { $lte: f.endDate }),
    };
  }
  if (f.isSharedFilter !== undefined) out.isShared = f.isSharedFilter;
  return out;
}

/**
 * The caller's section of a list, as alternatives: `own` is their chats with nobody else in them and not readable by
 * the project; `shared` everything else the list shows (someone else's, shared, or readable by the project), stated
 * so that each alternative can be read through the shared section's partial index.
 */
function sectionClauses(
  userId: string,
  section: NonNullable<ConversationListFilter['section']>,
): Filter[] {
  return section === 'own'
    ? [ownSectionClause(oid(userId))]
    : sharedSectionClauses(oid(userId));
}

/** A title that holds the words searched, as it is shown (`shownTitle`): one that is a Slack thread's words reads "Untitled". */
export const titleMatch = (escaped: string): Filter => {
  const asStored = {
    title: {
      $regex: escaped,
      $options: 'i',
      $not: { $regex: THREAD_TITLE },
    },
  };
  return new RegExp(escaped, 'i').test(UNTITLED_CHAT)
    ? { $or: [asStored, { title: { $regex: THREAD_TITLE } }] }
    : asStored;
};

/** A row whose words hold those searched; of a question kept with what its thread said, the typed ones (`asTyped`). */
export const wordsMatch = (escaped: string): Filter => ({
  content: { $regex: escaped, $options: 'i' },
  $and: [
    {
      $or: [
        {
          content: {
            $not: {
              $regex: `^(${THREAD_FORMS.map(({ open }) => open).join('|')})`,
            },
          },
        },
        // After the last mark of the form the question opens with, as `typedQuestion` reads it: found once, never sought again.
        ...THREAD_FORMS.map(({ open, mark }) => ({
          content: {
            $regex: `^(?=${open})(?>[\\s\\S]*${mark})[\\s\\S]*(?i:${escaped})`,
          },
        })),
      ],
    },
  ],
});

/**
 * Rows `skip` to `skip + limit` of `filter` in `sort` order; by title, in the order of the titles as they are shown
 * (`shownTitle`), which `find` can't sort by.
 */
export async function rowsInOrder(
  filter: Filter,
  sort: Record<string, 1 | -1>,
  { skip = 0, limit }: { skip?: number; limit: number },
  select: string,
  options?: QueryOptions<IChatSessionDocument>,
): Promise<object[]> {
  if (!('title' in sort))
    return ChatSession.find(filter, null, options)
      .sort(sort)
      .skip(skip)
      .limit(limit)
      .select(select)
      .lean()
      .exec();
  const page = await ChatSession.aggregate<{ _id: mongoose.Types.ObjectId }>([
    { $match: ChatSession.find(filter).cast(ChatSession) as Filter },
    // The sort's own keys alone: a whole row can be large.
    {
      $project: {
        ...Object.fromEntries(Object.keys(sort).map((key) => [key, 1])),
        title: {
          $cond: [
            {
              $regexMatch: {
                input: { $ifNull: ['$title', ''] },
                regex: THREAD_TITLE,
              },
            },
            UNTITLED_CHAT,
            '$title',
          ],
        },
      },
    },
    { $sort: sort },
    { $skip: skip },
    ...(limit > 0 ? [{ $limit: limit }] : []),
    { $project: { _id: 1 } },
  ]);
  const rows = await ChatSession.find({
    $and: [filter, { _id: { $in: page.map((row) => row._id) } }],
  })
    .select(select)
    .lean()
    .exec();
  const byId = new Map(rows.map((row) => [String(row._id), row]));
  return page.flatMap((row) => byId.get(String(row._id)) ?? []);
}

const searchFilter = (
  search: NonNullable<ConversationListFilter['search']>,
): Filter => ({
  $or: [
    titleMatch(search.escaped),
    ...(search.contentMatchIds.length > 0
      ? [{ _id: { $in: search.contentMatchIds.map(oid) } }]
      : []),
  ],
});

/**
 * Access, state and search stay separate `$and` members so none can overwrite another's `$or`. An access `$or`
 * (`{ $and: [{ ...scope, $or }, ...rest] }`) becomes the top-level `$or`, with every other member repeated in each
 * branch: MongoDB then reads each branch in index order and merges them.
 */
export function composeListFilter(
  listFilter: Filter,
  ...parts: Array<Filter | undefined>
): Filter {
  const members = [
    listFilter,
    ...parts.filter(
      (part): part is Filter =>
        part !== undefined && Object.keys(part).length > 0,
    ),
  ];
  const [access, ...rest] =
    Object.keys(listFilter).length === 1
      ? ((listFilter.$and as Filter[] | undefined) ?? [])
      : [];
  if (!Array.isArray(access?.$or)) {
    return { $and: members };
  }
  const { $or: branches, ...scope } = access;
  const others = [...rest, ...members.slice(1)];
  return {
    $or: (branches as Filter[]).map((branch) => ({
      $and: [scope, branch, ...others],
    })),
  };
}

/** The branches of a composed list filter: those of its top-level `$or`, or the filter itself. */
function branchesOf(filter: Filter): Filter[] {
  const branches = (filter as { $or?: unknown }).$or;
  return Object.keys(filter).length === 1 && Array.isArray(branches)
    ? (branches as Filter[])
    : [filter];
}

/**
 * The filter of one list part: its scope, state, constraints, section, the policy's own clause and its search. A
 * section with several alternatives is one top-level `$or` with each alternative in every access branch, so that
 * MongoDB reads each through an index whose partial filter it states, in index order.
 */
export const partFilter = (
  orgId: string,
  userId: string,
  part: ConversationListPart,
  withSearch = true,
): Filter => {
  const composed = (section: Filter | undefined): Filter =>
    composeListFilter(
      scopeFilter(orgId, userId, part.scope),
      stateFilter(part),
      constraintFilter(part),
      section,
      part.editionClause,
      withSearch && part.search ? searchFilter(part.search) : undefined,
    );
  if (part.section === undefined) return composed(undefined);
  const clauses = sectionClauses(userId, part.section);
  if (clauses.length === 1) return composed(clauses[0]);
  return { $or: clauses.flatMap((clause) => branchesOf(composed(clause))) };
};

/**
 * `filter` and `clause`, with `clause` added to each branch when `filter` is one top-level `$or` (as
 * `composeListFilter` builds a list's): an `$or` under an `$and` is read in full and sorted in memory.
 */
function andInEachBranch(filter: Filter, clause: Filter): Filter {
  const branches = (filter as { $or?: unknown }).$or;
  if (Object.keys(filter).length !== 1 || !Array.isArray(branches)) {
    return { $and: [filter, clause] };
  }
  return {
    $or: branches.map((branch: Filter) =>
      Object.keys(branch).length === 1 && Array.isArray(branch.$and)
        ? { $and: [...(branch.$and as Filter[]), clause] }
        : { $and: [branch, clause] },
    ),
  };
}

/** How many pinned rows a pinned-first page reads at most before the rest. */
const PINNED_READ_CAP = 1000;

/**
 * Rows `skip` to `skip + count` of `filter` with the `pinned` ones first, each part in `sort` order: what one sort
 * with the pin as its first key returns, for a pin `find` can't sort by.
 */
async function pinnedFirstRows(
  filter: Filter,
  pinned: Filter,
  sort: Record<string, 1 | -1>,
  skip: number,
  count: number,
  select: string,
): Promise<object[]> {
  const pinnedRows = (await rowsInOrder(
    { $and: [filter, pinned] },
    sort,
    { limit: PINNED_READ_CAP },
    select,
  )) as Array<{ _id: mongoose.Types.ObjectId }>;
  const head = pinnedRows.slice(skip, skip + count);
  if (head.length === count) return head;
  const pinnedIds = pinnedRows.map((row) => row._id);
  const rest = await rowsInOrder(
    pinnedIds.length === 0
      ? filter
      : andInEachBranch(filter, { _id: { $nin: pinnedIds } }),
    sort,
    {
      skip: Math.max(0, skip - pinnedRows.length),
      limit: count - head.length,
    },
    select,
  );
  return [...head, ...rest];
}

/** Whether `sort` is the order the project list's indexes keep (newest activity first, then newest id). */
const inListOrder = (sort: Record<string, 1 | -1>): boolean =>
  JSON.stringify(sort) === JSON.stringify(PROJECT_LIST_ORDER);

export async function listConversations(
  q: ConversationListQuery,
): Promise<{ rows: ChatSessionDto[]; total: number }> {
  const filter = partFilter(q.orgId, q.userId, q);
  const select = q.editionSelect ?? defaultListSelect(schemaExtensions);
  const project =
    q.projectFilter?.kind === 'project' ? q.projectFilter.id : undefined;
  // One project's list, newest first (the project route's), through the index of its section or, whole, the project's.
  const indexes: { page?: ListIndex; count?: ListIndex } =
    project !== undefined && inListOrder(q.sort)
      ? projectSectionIndexes(q.section)
      : {};
  const ids = {
    orgId: q.orgId,
    ...(project !== undefined && { projectId: project }),
  };
  const rowsRead =
    q.ownPinIds === undefined
      ? readWithHint(
          indexes.page,
          (options) => rowsInOrder(filter, q.sort, q, select, options),
          ids,
        )
      : pinnedFirstRows(
          filter,
          {
            $or: [
              { isPinned: true, userId: oid(q.userId) },
              { _id: { $in: q.ownPinIds.map(oid) } },
            ],
          },
          q.sort,
          q.skip,
          q.limit,
          select,
        );
  const { countCap } = q;
  const counted = (f: Filter, hint: ListIndex | undefined): Promise<number> =>
    readWithHint(
      hint,
      (options) =>
        ChatSession.countDocuments(f, {
          ...(countCap !== undefined && countCap > 0 && { limit: countCap }),
          ...options,
        }),
      ids,
    );
  let totalRead: Promise<number>;
  if (countCap === undefined) {
    totalRead = Promise.resolve(0);
  } else if (
    project !== undefined &&
    q.section === 'shared' &&
    countCap === 0
  ) {
    // The whole list less the caller's own chats: the same number, the whole list counted as it is without sections.
    // On MongoDB 7 the shared filter costs more per chat than the whole list's plan.
    const { section: _shared, ...whole } = q;
    totalRead = Promise.all([
      counted(
        partFilter(q.orgId, q.userId, whole),
        projectSectionIndexes(undefined).count,
      ),
      counted(
        partFilter(q.orgId, q.userId, { ...whole, section: 'own' }),
        projectSectionIndexes('own').count,
      ),
    ]).then(([all, own]) => Math.max(0, all - own));
  } else {
    totalRead = counted(filter, indexes.count);
  }
  const [rows, total] = await Promise.all([rowsRead, totalRead]);
  return { rows: toPlain<ChatSessionDto[]>(rows).map(withoutHandOvers), total };
}

/**
 * The newest answers `filter` matches, newest first: at most `answersPerSession` of a session and `answers` in all.
 * Read in batches of what is still wanted, each without the sessions that gave theirs, so one chat full of matches is
 * not read to its end: a batch that finds less than it asked for has filled another session, or is the last.
 */
export async function newestMatchingAnswers(
  filter: QueryFilter<IChatSessionMessageDocument>,
  limits: Pick<ContentSearchLimits, 'answers' | 'answersPerSession'>,
): Promise<MatchingAnswer[]> {
  const out: MatchingAnswer[] = [];
  if (limits.answersPerSession <= 0) return out;
  const taken = new Map<string, number>();
  const full: unknown[] = [];
  let before: unknown;
  while (out.length < limits.answers) {
    const wanted = limits.answers - out.length;
    const rest = [
      ...(filter.$and ?? []),
      ...(full.length > 0 ? [{ sessionId: { $nin: full } }] : []),
      ...(before !== undefined ? [{ _id: { $lt: before } }] : []),
    ];
    const rows = await ChatSessionMessage.find(
      asQueryFilter<IChatSessionMessageDocument>({
        ...filter,
        ...(rest.length > 0 && { $and: rest }),
      }),
    )
      .sort({ _id: -1 })
      .limit(wanted)
      .select('_id sessionId seq')
      .lean()
      .exec();
    for (const row of rows) {
      const sessionId = String(row.sessionId);
      const n = (taken.get(sessionId) ?? 0) + 1;
      if (n > limits.answersPerSession) continue;
      taken.set(sessionId, n);
      if (n === limits.answersPerSession) full.push(row.sessionId);
      out.push({ _id: String(row._id), sessionId, seq: row.seq });
    }
    if (rows.length < wanted) break;
    before = rows[rows.length - 1]?._id;
  }
  return out;
}

export async function findContentCandidates(
  q: { orgId: string; userId: string; parts: readonly ConversationListPart[] },
  escapedSearch: string,
  limits: ContentSearchLimits,
): Promise<ContentCandidates> {
  const none: ContentCandidates = {
    sessionIds: [],
    truncated: false,
    answers: [],
  };
  if (!mongoose.isValidObjectId(q.userId) || q.parts.length === 0) return none;
  const owner = oid(q.userId);
  const ownChats: Filter = { orgId: oid(q.orgId), userId: owner };
  const scopes = q.parts.map((part) =>
    partFilter(q.orgId, q.userId, part, false),
  );
  const sessionFilter: Filter =
    scopes.length === 1 ? (scopes[0] as Filter) : { $or: scopes };
  const own = (
    await ChatSession.find(
      asQueryFilter<IChatSessionDocument>({ $and: [sessionFilter, ownChats] }),
    )
      .sort({ lastActivityAt: -1, _id: -1 })
      // one more than the cap, to tell whether the scan was cut short
      .limit(limits.sessions + 1)
      .select('_id')
      .lean()
      .exec()
  ).map((row) => (row as { _id: mongoose.Types.ObjectId })._id);
  if (own.length === 0) return none;
  const scanCut = own.length > limits.sessions;
  own.splice(limits.sessions);
  const handed = await handedOverChats(own, q.orgId);
  const matching = {
    orgId: oid(q.orgId),
    sessionId: { $in: own },
    // A row with no author is the owner's of its time (`notAnEarlierOwners`).
    authorUserId: { $in: [owner, null] },
    requestedBy: { $in: [owner, null] },
    // A participant's harness turn names them by `senderId` alone: theirs, never the owner's words (NB-16).
    senderId: { $in: [owner, null] },
    ...wordsMatch(escapedSearch),
    ...notAnEarlierOwners(owner, handed),
    ...NOT_REMOVED,
  };
  // The caller's own words match as they are; their own answers only while the reader check shows them.
  const rows = await ChatSessionMessage.aggregate<{
    _id: mongoose.Types.ObjectId;
  }>([
    {
      $match: {
        ...matching,
        messageType: { $nin: ['tool_call', ...ANSWER_ROW_TYPES] },
      },
    },
    { $group: { _id: '$sessionId' } },
    // One more than the cap, to tell whether the search was cut short.
    { $limit: limits.sessions + 1 },
  ]);
  const sessionIds = rows.slice(0, limits.sessions).map((r) => String(r._id));
  // A chat its question already matched needs no answer: the answer cap is spent on the other chats only.
  const matched = new Set(sessionIds);
  const answers = await newestMatchingAnswers(
    asQueryFilter<IChatSessionMessageDocument>({
      ...matching,
      sessionId: { $in: own.filter((id) => !matched.has(String(id))) },
      messageType: { $in: ANSWER_ROW_TYPES },
    }),
    limits,
  );
  // A failed run that names no one is its turn's: only one that is the owner's stays.
  const failed = await ChatSessionMessage.find(
    asQueryFilter<IChatSessionMessageDocument>({
      _id: { $in: answers.map((a) => oid(a._id)) },
      orgId: matching.orgId,
      ...UNNAMED_FAILURE,
    }),
    { sessionId: 1, seq: 1, messageType: 1 },
  )
    .lean()
    .exec();
  const unnamed = new Set(failed.map((row) => String(row._id)));
  const owned = new Set(
    (await withoutOthersTurns(failed, owner, q.orgId, handed)).map((row) =>
      String(row._id),
    ),
  );
  return {
    sessionIds,
    truncated: scanCut || rows.length > limits.sessions,
    answers: answers.filter((a) => !unnamed.has(a._id) || owned.has(a._id)),
  };
}

/** The projection of an archive aggregate: the fields the policy names, else a row's default fields. */
export function archiveProjection(
  rowFields: readonly string[] | undefined,
  computed: readonly string[],
  editionFieldsShown: boolean,
  hidden: Record<string, 0> = {},
): Record<string, 0 | 1> {
  if (rowFields) {
    return Object.fromEntries(
      [...rowFields, ...computed].map((f) => [f, 1 as const]),
    );
  }
  const out: Record<string, 0> = { __v: 0 };
  ChatSession.schema.eachPath((path, type) => {
    if ((type as { options?: { select?: unknown } }).options?.select === false)
      out[path] = 0;
  });
  return {
    ...out,
    ...hidden,
    ...(editionFieldsShown
      ? {}
      : Object.fromEntries(
          schemaExtensions.editionSessionFields.map((f) => [f, 0 as const]),
        )),
  };
}

/** Several list parts as one page, newest activity first, each row tagged `agent` or `assistant` by its kind. */
export async function listConversationUnion(q: {
  orgId: string;
  userId: string;
  parts: readonly ConversationListPart[];
  skip: number;
  limit: number;
  rowFields?: readonly string[];
  editionFieldsShown: boolean;
}): Promise<{
  rows: Array<ChatSessionDto & { source: 'agent' | 'assistant' }>;
  counts: number[];
}> {
  const filters = q.parts.map((part) => partFilter(q.orgId, q.userId, part));
  const [rows, ...counts] = await Promise.all([
    ChatSession.aggregate([
      // `$match` skips the casting `find` and `countDocuments` do, so a policy's filter is cast here as the counts are.
      {
        $match: ChatSession.where({ $or: filters }).cast() as Record<
          string,
          unknown
        >,
      },
      {
        $addFields: {
          source: {
            $cond: [{ $eq: ['$sessionType', 'agent'] }, 'agent', 'assistant'],
          },
        },
      },
      // `_id` breaks ties, so equal activity times never move a chat between pages
      { $sort: { lastActivityAt: -1, _id: -1 } },
      { $skip: q.skip },
      { $limit: q.limit },
      {
        $project: archiveProjection(
          q.rowFields,
          ['source'],
          q.editionFieldsShown,
        ),
      },
    ]),
    ...filters.map((f) => ChatSession.countDocuments(f)),
  ]);
  return {
    rows: toPlain<Array<ChatSessionDto & { source: 'agent' | 'assistant' }>>(
      rows,
    ).map(withoutHandOvers),
    counts: counts,
  };
}

/** The caller's own archived agent chats grouped by agent, newest group first. */
export async function archivedAgentGroups(q: {
  orgId: string;
  userId: string;
  deletedAgentKeys: string[] | null;
  agentSkip: number;
  agentLimit: number;
  chatsPerAgent: number;
  editionState?: EditionSessionFilter;
  editionClause?: EditionSessionFilter;
  rowFields?: readonly string[];
  editionFieldsShown?: boolean;
}): Promise<{ groups: AgentArchiveGroup[]; totalAgents: number }> {
  const owned: Filter = {
    orgId: oid(q.orgId),
    userId: oid(q.userId),
    ...(q.editionState ?? ARCHIVED.only),
    isDeleted: false,
    isTemporary: { $ne: true },
    sessionType: 'agent',
    ...(q.deletedAgentKeys !== null && {
      agentKey: { $nin: q.deletedAgentKeys },
    }),
  };
  const filter: Filter = q.editionClause
    ? { $and: [owned, q.editionClause] }
    : owned;
  // Amazon DocumentDB does not support `$facet`: a cheap count pipeline beside the data pipeline instead.
  const [countRows, rawGroups] = await Promise.all([
    ChatSession.aggregate<{ totalAgentCount: number }>([
      { $match: filter },
      { $group: { _id: '$agentKey' } },
      { $count: 'totalAgentCount' },
    ]),
    ChatSession.aggregate([
      { $match: filter },
      // The per-agent archive list's default order, so a group's first chats are that list's first page.
      { $sort: { lastActivityAt: -1 as const } },
      // Only a row's fields go into the groups (no embedded messages of an older chat, nothing `select: false`).
      {
        $project: archiveProjection(
          q.rowFields,
          [],
          q.editionFieldsShown === true,
          { messages: 0 },
        ),
      },
      {
        $group: {
          _id: '$agentKey',
          conversations: { $push: '$$ROOT' },
          totalCount: { $sum: 1 },
          latestActivity: { $first: '$lastActivityAt' },
        },
      },
      { $sort: { latestActivity: -1 as const } },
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
    groups: toPlain<AgentArchiveGroup[]>(rawGroups).map((group) => ({
      ...group,
      conversations: group.conversations.map(withoutHandOvers),
    })),
    totalAgents: countRows[0]?.totalAgentCount ?? 0,
  };
}
