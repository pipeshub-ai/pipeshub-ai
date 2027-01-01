/**
 * Conversation repository: chat and agent sessions, their messages and the
 * citations messages point at.
 *
 * Rows leave the repository as plain objects with every id as a string and keep
 * the shape the Mongo query returned (`.lean()` rows stay lean, `toObject()`
 * results stay `toObject()` results), so a response built from them serialises
 * exactly as before. No driver type appears here: no ObjectId, ClientSession,
 * FilterQuery or Document.
 *
 * Methods are use cases, not filters. Who may do what (owner, shared member, project-visible) is decided inside the implementation.
 */
import type {
  FilePutBy,
  IAIModel,
  IAppliedFilters,
  IChatAttachmentRef,
  IFeedback,
  IFollowUpQuestion,
  IMessage,
  IMessagePart,
  IReasoningTurn,
  IReferenceDataItem,
  IToolCallItem,
} from '../../../modules/enterprise_search/types/conversation.interfaces';
import type { Tx } from '../uow';
import type { SettledApproval } from './record-redaction';

/** Plain chats and agent chats share one collection; an agent scope may name the agent. */
export type SessionScope =
  { kind: 'chat' } | { kind: 'agent'; agentKey?: string };

/** The connector name of a file someone attached to a chat, as records and citations carry it. */
export const CHAT_ATTACHMENT_CONNECTOR = 'ATTACHMENTS';

/** A chat attachment or a file made in a chat, as `listOwnedChatsHolding` is asked about it. */
export interface ChatFileRef {
  recordId: string;
  ownerId: string;
  /** The chat a made file was made in. */
  conversationId?: string;
}

/** A chat that holds some of the files asked about (`listOwnedChatsHolding`). */
export interface ChatHoldingFiles {
  sessionId: string;
  /** Set for an agent's chat. */
  agentKey?: string;
  recordIds: string[];
  /** Those of `recordIds` their owner attached to this very chat: neither only made or cited there, nor copied into it. */
  attached: string[];
}

export type AccessLevel = 'read' | 'write';

export interface SessionShareDto {
  _id?: string;
  userId: string;
  accessLevel: AccessLevel;
}

export interface SessionErrorDto {
  message: string;
  errorType?: string;
  timestamp?: Date;
  messageId?: string;
  stack?: string;
  metadata?: Map<string, unknown> | Record<string, unknown>;
  /** Who asked the run that failed; absent on failures saved before it was recorded. */
  requestedBy?: string;
}

/** A session row. `sessionType`, `nextSeq` and `activeRunId` are internal and never read through here except where noted. */
export interface ChatSessionDto {
  /** The session's change counter: every row write, rename and share change moves it. */
  rev?: number;
  _id: string;
  orgId: string;
  userId: string;
  initiator: string;
  title?: string;
  isShared?: boolean;
  shareLink?: string;
  sharedWith?: SessionShareDto[];
  isDeleted?: boolean;
  deletedBy?: string;
  isArchived?: boolean;
  archivedBy?: string;
  /** The owner's pin: `true` when pinned, absent otherwise (never `false`). */
  isPinned?: boolean;
  /**
   * Hidden from history. Absent or false on a normal chat. A temporary chat
   * is deleted when the user leaves, and again if `expiresAt` has passed.
   */
  isTemporary?: boolean;
  expiresAt?: Date;
  lastActivityAt?: number;
  status?: string;
  failReason?: string;
  modelInfo?: Partial<IAIModel>;
  conversationErrors?: SessionErrorDto[];
  metadata?: Map<string, unknown> | Record<string, unknown>;
  agentKey?: string;
  conversationSource?: 'agent_chat';
  compactedSummary?: string;
  compactedAtTurnIndex?: number;
  compactedAtTimestamp?: number;
  projectId?: string;
  projectVisibility?: 'private' | 'project';
  /** Compare models: present only on a hidden branch, the id of the chat it branched from. */
  compareOf?: string;
  compareFromMessageId?: string;
  createdAt?: Date;
  updatedAt?: Date;
  __v?: number;
  /** Present on a freshly created row only (schema defaults), stripped before any response. */
  sessionType?: 'chat' | 'agent';
  nextSeq?: number;
}

/** Everything a new session is created with. */
export interface NewSession {
  /** Allocated by the caller when something outside the store (a fork's artifacts) is filed under it first. */
  id?: string;
  /** Free-form notes kept on the session (a fork records where it was copied from). */
  metadata?: Record<string, unknown>;
  orgId: string;
  userId: string;
  initiator: string;
  title?: string;
  lastActivityAt: number;
  status: string;
  modelInfo?: Partial<IAIModel>;
  sessionType: 'chat' | 'agent';
  agentKey?: string;
  conversationSource?: 'agent_chat';
  projectId?: string;
  projectVisibility?: 'private' | 'project';
  compareOf?: string;
  compareFromMessageId?: string;
  /** The agent harness's executor pin and import ledger, for a session it creates (a durable chat, a fork). */
  harnessVersion?: HarnessVersionDto;
  harnessLedger?: HarnessLedgerDto;
  isTemporary?: boolean;
  expiresAt?: Date;
  /** False: the person turned memory off for this conversation. Absent: on (unless `copyOf` says otherwise). */
  memoryOn?: boolean;
  /**
   * The conversation of the org this one is a copy of (a fork, a Compare branch). The copy takes the settings that follow
   * a conversation's content from it, in the same write: today its memory switch, so a copy of a conversation kept out
   * of memory stays out of it. Every path that copies a conversation names its source here.
   */
  copyOf?: string;
}

export interface MessageCitationDto {
  citationId?: string;
  relevanceScore?: number;
  excerpt?: string;
  context?: string;
  /** Only when citations were populated: the citation row. */
  citationData?: CitationDto;
}

/** A message row as stored (`.lean()` shape). */
export interface MessageDto {
  _id: string;
  sessionId: string;
  orgId: string;
  seq: number;
  messageType: IMessage['messageType'];
  content: string;
  contentFormat?: IMessage['contentFormat'];
  status?: 'stopped';
  citations?: MessageCitationDto[];
  confidence?: string;
  followUpQuestions?: IFollowUpQuestion[];
  feedback?: IFeedback[];
  metadata?: IMessage['metadata'];
  modelInfo?: IAIModel;
  appliedFilters?: IAppliedFilters;
  attachments?: IChatAttachmentRef[];
  referenceData?: IReferenceDataItem[];
  tools?: IToolCallItem[];
  reasoning?: IReasoningTurn[];
  parts?: IMessagePart[];
  unavailableTools?: IMessage['unavailableTools'];
  /** The version of the stored content (an answer or error row); its label is never returned. */
  labelVer?: string;
  createdAt?: Date;
  updatedAt?: Date;
  /** The agent harness's fields (WP109-FU-2); `label` only when read `withLabels`. */
  senderId?: string;
  foreignTurn?: boolean;
  copied?: boolean;
  runId?: string;
  errorCode?: string;
  errorDetail?: string;
  errorServers?: string[];
  errorStop?: IMessage['errorStop'];
  truncatedBy?: IMessage['truncatedBy'];
  budgetScope?: IMessage['budgetScope'];
  runOutcome?: IMessage['runOutcome'];
  notFound?: IMessage['notFound'];
  limits?: IMessage['limits'];
  sourceRemoved?: IMessage['sourceRemoved'];
  command?: IMessage['command'];
  earlierResults?: IMessage['earlierResults'];
  sourcesRead?: IMessage['sourcesRead'];
  sourcesGiven?: IMessage['sourcesGiven'];
  carriedThread?: IMessage['carriedThread'];
  label?: IMessage['label'];
  /** Who asked: a question's author, an answer's (error's, tool call's) requester. Absent: the chat's owner. */
  authorUserId?: string;
  requestedBy?: string;
  /** The question an answer replies to. */
  inReplyTo?: string;
  /** The session `rev` the row was last written at. */
  changeRev?: number;
}

/**
 * More conditions on a chat's rows that an edition adds (`ConversationDetailExtension.rowFilter`), in the document
 * store's terms. Empty: none. A store that cannot read them refuses a non-empty one rather than ignore it.
 */
export type EditionRowFilter = Record<string, unknown>;

/**
 * An access policy's own condition on sessions, in the document store's terms (an edition's guards build it). MongoDB
 * applies it in place of the typed rule it stands for; PostgreSQL refuses one, so a policy that builds them runs on
 * MongoDB only.
 */
export type EditionSessionFilter = Record<string, unknown>;

/** Who a list shows chats to under the default (owner-centred) access policy, for the caller of the list query. */
export interface ListAccess {
  /** Plain chats, agent chats (of one agent when named), or both. */
  kind: 'chat' | 'agent' | 'any';
  agentKey?: string;
  /** The caller's own chats. */
  owned: boolean;
  /** Chats a share row names the caller in, while the chat is shared (an archived agent chat is not shared on). */
  shareRows: boolean;
  /** Chats shared to these projects, which the caller can view (never archived ones). */
  projectIds: readonly string[];
  /** Leaves out the chats in these projects: the sidebar's shared list, for the projects whose own list the caller can open. */
  excludedProjectIds?: readonly string[];
}

/** Who a list shows chats to: the default policy's rule, or a policy's own condition (MongoDB only). */
export type ListScope =
  | { access: ListAccess; editionFilter?: undefined }
  | { editionFilter: EditionSessionFilter; access?: undefined };

/** A section of a list, as the caller sees it (`ConversationListFilter.section`). */
export type ConversationListSection = 'own' | 'shared';

/** The rows of a list beyond who may see them: the request's state, constraints and search, all ANDed. */
export interface ConversationListFilter {
  /** `no`: not archived; `notTrue`: archived flag not true; `only`: archived with an archivist; `any`: either. */
  archived: 'no' | 'notTrue' | 'only' | 'any';
  /** The access policy's own archive condition (an archive for one member), applied in place of `archived` (MongoDB only). */
  editionState?: EditionSessionFilter;
  /** The policy's own extra condition on the caller's own archive (MongoDB only). */
  editionClause?: EditionSessionFilter;
  /** Plain chats only, in a list whose access reaches agent chats too. */
  chatsOnly?: boolean;
  /** One conversation; without it a Compare models branch (opened by its id only) is left out. */
  id?: string;
  /** Agent chats of these agents are left out (agents deleted in the AI service). */
  agentKeysExcluded?: readonly string[];
  status?: string;
  projectFilter?: { kind: 'unassigned' } | { kind: 'project'; id: string };
  startDate?: Date;
  endDate?: Date;
  isSharedFilter?: boolean;
  /**
   * One section of the list, for its caller: `own` is the caller's own chats with nobody else in them and not readable
   * by their project; `shared` is every other row the list shows.
   */
  section?: ConversationListSection;
  /** Title matches, or a session whose content matched (`contentMatchIds`, from `findContentMatches`). */
  search?: { escaped: string; contentMatchIds: readonly string[] };
}

/** One part of a list: the rows of `filter` within `scope`. */
export interface ConversationListPart extends ConversationListFilter {
  scope: ListScope;
}

/** A page of one list: `ConversationListFilter` within `scope`, for the caller `userId`. */
export interface ConversationListQuery extends ConversationListPart {
  orgId: string;
  userId: string;
  sort: Record<string, 1 | -1>;
  skip: number;
  limit: number;
  /** Counts the matches up to this many; no count without it. */
  countCap?: number;
  /** The caller's own pins of chats shared with them (an edition's), which then come first. */
  ownPinIds?: readonly string[];
  /** The policy's `select` of list rows, in the document store's terms (MongoDB only; elsewhere rows have no other fields). */
  editionSelect?: string;
}

/** How much a content search reads: sessions, answers in all, and the newest answers of one session. */
export interface ContentSearchLimits {
  sessions: number;
  answers: number;
  answersPerSession: number;
}

/** An answer whose stored text matches a search, by its place: its text is read for the reader check. */
export interface MatchingAnswer {
  _id: string;
  sessionId: string;
  seq: number;
}

/** Sessions of a list whose owner's own words match a search, and the answers the reader check decides on. */
export interface ContentCandidates {
  /** Sessions where a question or note of the caller's matched, at most the limit. */
  sessionIds: string[];
  /** More sessions matched than the limit: older matches may be missing. */
  truncated: boolean;
  /**
   * The caller's newest matching answers (and failed answers) outside those sessions, newest first and of each session
   * its newest few (`answersPerSession`), for the reader check.
   */
  answers: MatchingAnswer[];
}

/** An access policy's own change to a session (an edition's archive for one member), in the document store's terms. */
export type EditionSessionUpdate = Record<string, unknown>;

/** Who and what a session lookup by id may find, beyond its org and kind. */
export interface SessionLookup {
  /** The access policy's condition, applied in place of the kind (`EditionSessionFilter`). */
  editionFilter?: EditionSessionFilter;
  /** Leave out an archived session. */
  liveOnly?: boolean;
  /** Fields the policy reads beyond a row's default ones, in the document store's projection terms. */
  editionFields?: string;
}

/** What a conversation's detail reads of its session, read before its rows. */
export interface SessionDetailDto {
  _id: string;
  orgId: string;
  title?: string;
  initiator: string;
  createdAt?: Date;
  isShared?: boolean;
  sharedWith?: SessionShareDto[];
  status?: string;
  failReason?: string;
  /** The newest saved failure only: whose run `failReason` is from. Never sent. */
  conversationErrors?: SessionErrorDto[];
  /** Who asked the run that failed. Never sent. */
  failedRunBy?: string;
  modelInfo?: Partial<IAIModel>;
  projectId?: string;
  projectVisibility?: 'private' | 'project';
  metadata?: Map<string, unknown> | Record<string, unknown>;
  agentKey?: string;
  isTemporary?: boolean;
  /** The session's change counter as read before the rows: a change that lands meanwhile moves it past this value. */
  rev: number;
}

/** How a row write treats the rows it is given: `sealed` rows already carry their version and label (`sealAnswerForStorage`). */
export interface RowWriteOptions {
  sealed?: boolean;
  /** An append leaves the session's activity as it is (rows copied into a session that set its own). */
  keepActivity?: boolean;
}

/** A turn's terminal write to its session: only the fields present are written. */
export interface TurnSessionPatch {
  /** Left out by a turn answered beside another run, whose sign of life it is. */
  lastActivityAt?: number;
  /** The edited first question moves the title with it. */
  title?: string;
  status?: string;
  failReason?: string;
  /** With a failed status: who asked the run that failed. */
  failedRunBy?: string;
  /** Writes only while the session is still in progress with no activity after this time (epoch ms). */
  onlyIfIdleSince?: number;
  /** Clears a failure left by an earlier turn. */
  clearFailReason?: boolean;
  /** Only fields that are neither undefined nor null are written. */
  modelInfo?: Partial<IAIModel>;
  /** Appended to `conversationErrors`, which keeps the newest `MAX_CONVERSATION_ERRORS`. */
  appendError?: NewSessionError & { requestedBy?: string };
  /** Written only while this run still holds the session's lease. */
  leaseRunId?: string;
}

/** How many `conversationErrors` a session keeps, newest last. */
export const MAX_CONVERSATION_ERRORS = 50;

/** The first question or note of a session, removed or not: what a title made from the session's first message came from. */
export interface OpeningMessageDto {
  content: string;
  appliedFilters?: IAppliedFilters;
}

/**
 * A message with what the reader check reads of it, its label and archive included. Read by the reader
 * check only; nothing built from it is returned to a client.
 */
export interface MessageLabelRow {
  _id: string;
  sessionId: string;
  orgId: string;
  /** Its place in its chat: where its turn is read from when an answer from before labels is checked. */
  seq?: number;
  messageType: string;
  content: string;
  parts?: unknown[];
  labelVer?: string;
  provenance?: unknown;
  labelHistory?: unknown[];
  /** What its run read (`IMessage.sourcesRead`). */
  sourcesRead?: unknown;
  /** What the earlier answers its run was given used (`IMessage.sourcesGiven`). */
  sourcesGiven?: unknown;
  /** A copy of another chat's row (`IMessage.copied`). */
  copied?: boolean;
  requestedBy?: string;
  authorUserId?: string;
  /** Who sent a collaborator's turn the harness wrote. */
  senderId?: string;
  runId?: string;
  respondingAgentKey?: string;
  sharedFrom?: unknown;
  /** A shared copy taken out of its chat: what it was made from, and the copy that took its place. */
  removedFrom?: unknown;
  again?: unknown;
  consent?: unknown;
  consentTo?: unknown;
  createdAt?: Date;
  removedAt?: Date;
  /** A question that answers a card: the card it was bound to when it was sent. A store that binds none leaves it out. */
  answersCard?: string;
  /** The agents the row is kept to the users of (`IMessage.agentUsersOnly`). A store that keeps none leaves it out. */
  agentUsersOnly?: string[];
}

/** What the rule on an answer's own steps and list reads of it (`turnLabelMayLack`), and nothing else of it. */
export interface RunStepsRow {
  runId: string;
  removed: boolean;
  /** Each step's kind, tool and state, with its sub-steps; no text, arguments or results. */
  parts?: unknown[];
  sourcesRead?: unknown;
}

/** What an answer's stored label names, with the lists kept beside it and its version: no text, step or person. */
export interface LabelledAnswerRow {
  seq: number;
  /** The version of the answer all this is of. */
  labelVer?: string;
  /** Left out for an answer that keeps none, and so are its lists. */
  label?: unknown;
  sourcesRead?: unknown;
  sourcesGiven?: unknown;
}

/**
 * The reader check's closure of one answer version, as stored (`StoredClosure` in `privacy/closure.ts`): keyed
 * `rowId@ver`, of one org, never returned to a client. Every field is named: a store that left one out would keep
 * closures no read can take.
 */
export interface AnswerClosureDoc {
  _id: string;
  orgId: string;
  sessionId?: string;
  rowId: string;
  ver: string;
  rev: number;
  self: unknown;
  add: unknown;
  chain: unknown;
  folded: unknown;
  size: number;
  spans: unknown;
  pub: unknown;
  shares: unknown;
  digest: string;
  at: Date;
}

/** A message that carries a share, on its current version (`consent`) or an archived one (`labelHistory[].consent`). */
export interface ShareMarkRow {
  _id: string;
  sessionId: string;
  labelVer?: string;
  consent?: unknown;
  labelHistory?: Array<{ ver?: unknown; consent?: unknown }>;
}

/** The most question ids one `findAnswers` call takes; a caller with more sends them in batches. */
export const MAX_ANSWER_LOOKUP = 100;

/** A message as the store returns it. */
export interface MessageRow {
  dto: MessageDto;
}

/** An answer (or failed answer) row of one chat, as the answer-share writes address it. */
export interface AnswerRowRef {
  orgId: string;
  sessionId: string;
  messageId: string;
}

/** A member's ask to see one version of an answer. */
export interface ShareRequestDto {
  by: string;
  at: Date;
  /** The answer's `labelVer` asked about. */
  ver: string;
  state: 'open' | 'shared' | 'dismissed' | 'void';
  /** The asking member's membership when they asked: a removal and re-add voids the ask. */
  memberSince?: string;
}

/** How an ask is closed in place: answered by a share is `setAnswerConsent`'s. `void`: its sender is no longer that member. */
export type ClosedShareRequestState = 'dismissed' | 'void';

/** The asker's consent to show one version of an answer to more people than can open what it used. */
export interface AnswerConsentDto {
  by: string;
  at: Date;
  ver: string;
  scope: 'everyone' | 'people';
  how?: 'earlier';
  /** Agents the share stays with (`AnswerConsent.agents`). */
  agents?: string[];
  /** The earlier shares it counts on (`AnswerConsent.on`). */
  on?: Array<{ row: string; ver: string }>;
}

/** One person a share with people covers, in the membership they had when it was made. */
export interface AnswerConsentEntryDto {
  userId: string;
  memberSince: string;
}

export interface NewAnswerShare {
  /** The answer's version as read; absent for a row from before labels. */
  labelVer: string | undefined;
  /** The share as read (null: none): written only over that one. */
  expected: AnswerConsentDto | null;
  consent: AnswerConsentDto;
  /**
   * A share with people names them; a share with everyone stores no one. Those named beside `covers` are kept from the
   * share as read: it is written only while each of them is still named there.
   */
  consentTo?: AnswerConsentEntryDto[];
  /** Whose open asks for `consent.ver` this share answers. */
  covers: 'everyone' | readonly string[];
}

/** A share changed for some people alone, while it is still the one read. */
export interface AnswerConsentChange {
  /** The answer's version as read; absent for a row from before labels. */
  labelVer: string | undefined;
  /** The share as read: changed only while it is still that one. */
  expected: AnswerConsentDto;
  /** Stop: a share with people names them no more, one with everyone leaves them out. Else one with everyone covers them again. */
  stop: boolean;
  people: readonly string[];
}

/** A share that was ended, with whom it covered. */
export interface EndedAnswerShare {
  consent: AnswerConsentDto;
  consentTo: AnswerConsentEntryDto[];
}

export interface NewMessage extends Omit<IMessage, 'citations'> {
  citations?: Array<{
    citationId?: string;
    relevanceScore?: number;
    excerpt?: string;
    context?: string;
  }>;
  /** Who put files on the question when that is not its writer; stored, never read back with the row. */
  filesPutBy?: FilePutBy[];
}

/** The files an edit gives a question. */
export interface QuestionFiles {
  attachments: IChatAttachmentRef[];
  /** Who puts them there; or, to put an earlier version back, who had put each (`whoPutQuestionFiles`). */
  putBy: string | readonly FilePutBy[];
}

/** Whose words an edit gives a question, and what they ask it with. */
export interface QuestionWriter {
  userId: string;
  appliedFilters?: NewMessage['appliedFilters'];
  referenceData?: NewMessage['referenceData'];
  /**
   * Whose words the question holds now, for the memory parts registry only, noted when its text changes or it becomes
   * the writer's. Null: not known, so it names nobody; omitted: as it was, or as its new writer's row says.
   */
  saidBy?: string | null;
}

export interface CitationDto {
  _id: string;
  content: string;
  chunkIndex: number;
  citationType: string;
  metadata: Record<string, unknown>;
  createdAt?: Date;
  updatedAt?: Date;
  __v?: number;
}

/** A citation's block references found by the backfill (MEM-V2-CIT-5). */
export interface CitationBlockFill {
  citationId: string;
  blockId: string;
  blockHash?: string;
}

export interface NewCitation {
  /** Allocated by the caller when a message names the citation before it is stored. */
  id?: string;
  content: string;
  chunkIndex: number;
  citationType: string;
  metadata: Record<string, unknown>;
}

/** Caller identity for a session lookup. The org is explicit until the ambient org context is safe in stream callbacks. */
export interface SessionActor {
  orgId: string;
  userId: string;
}

/** The thread's current run, so release and heartbeat only act on their own. */
export interface RunReservation {
  sessionId: string;
  runId: string;
  previousStatus: string;
}

export interface NewSessionError {
  message: string;
  errorType?: string;
  messageId?: string;
  stack?: string;
  metadata?: Map<string, unknown>;
}

/** The part of a session a run changes. Only the fields present are written. */
export interface RunStateChange {
  status?: string;
  /** A string sets it; `null` clears it. */
  failReason?: string | null;
  lastActivityAt?: number;
  /** The edited first question moves the title with it. */
  title?: string;
  /** Only fields that are neither undefined nor null are written. */
  modelInfo?: Partial<IAIModel>;
  appendError?: NewSessionError;
}

/** Typed list inputs. The query-string parsing and validation stay in the caller. */
export interface SessionListQuery {
  orgId: string;
  userId: string;
  scope: SessionScope;
  /** One conversation instead of a list. */
  id?: string;
  /**
   * Owner reopen of a hidden temporary chat. Only honoured together with `id`;
   * lists stay without temporary rows.
   */
  includeTemporary?: boolean;
  /** Plain chats: own rows, rows shared with the user, or both. */
  owned?: boolean;
  shared?: boolean;
  /** Agent chats: also match rows shared with the user at least at this level. */
  sharedAccess?: AccessLevel;
  /** Rows of projects the user can view, shared to the project. */
  accessibleProjectIds?: string[];
  /** Title or content search: the escaped regex source and the content-matching ids. */
  search?: string;
  contentMatchIds?: string[];
  startDate?: Date;
  endDate?: Date;
  /** `?shared=` filter on `isShared`. */
  isSharedFilter?: boolean;
  /** `?projectId=<id>|unassigned`. */
  projectFilter?: { kind: 'unassigned' } | { kind: 'project'; id: string };
  /** `any`: no archive condition; `no`: not archived; `notTrue`: archived flag not true (agent lists); `only`: archived with an archivist. */
  archived: 'no' | 'notTrue' | 'only' | 'any';
  sort: Record<string, 1 | -1>;
  skip: number;
  limit: number;
  /** Shared-with-me lists drop the member list from each row. */
  omitSharedWith?: boolean;
  /** Chat scope, shared-with-me only: also reach agent chats shared with the user. Owned lists stay plain chats. */
  sharedIncludesAgentChats?: boolean;
}

export interface SessionPage {
  rows: ChatSessionDto[];
  total: number;
}

export type SessionSummary = Pick<
  ChatSessionDto,
  | '_id'
  | 'orgId'
  | 'title'
  | 'initiator'
  | 'createdAt'
  | 'isShared'
  | 'sharedWith'
  | 'status'
  | 'failReason'
  | 'modelInfo'
  | 'projectId'
  | 'projectVisibility'
  | 'metadata'
  | 'agentKey'
>;

export interface AgentArchiveGroup {
  agentKey: string;
  conversations: ChatSessionDto[];
  totalCount: number;
}

export interface ArchivedSearchResult {
  rows: Array<ChatSessionDto & { source: 'agent' | 'assistant' }>;
  assistantCount: number;
  agentCount: number;
}

/**
 * Sessions with a message whose text matches. `truncated`: the search was cut short (more matches than `limit`), so older
 * matches may be missing.
 */
export interface VisibleSummaryRow {
  _id: string;
  title?: string;
  /** The owner, who it is shared with, and any added field: what the title view reads (`displayTitle`). */
  userId?: string;
  sharedWith?: unknown;
  [extension: string]: unknown;
  sessionType?: 'chat' | 'agent';
  agentKey?: string;
  projectId?: string;
  isArchived?: boolean;
}

/** The messages of a session from one place (`seq`) to another, both included. */
export interface SessionPlaces {
  sessionId: string;
  fromSeq: number;
  toSeq: number;
}

export interface ContentMatches {
  ids: string[];
  truncated: boolean;
}

export interface AttachmentsAndCitedRecords {
  messageType?: string;
  senderId?: string;
  authorUserId?: string;
  requestedBy?: string;
  /** Who put each file there, where it was not the message's author: for the server only, never in an answer. */
  filesPutBy?: FilePutBy[];
  attachments?: Array<{ recordId?: string }>;
  citations?: Array<{
    citationId?:
      { metadata?: { recordId?: string; connector?: string } } | string;
  }>;
}

export type HarnessVersionDto = 'legacy' | 'durable-v1';

/** The durable harness's import ledger: the messages it accounted for, up to `seq` (agent-harness session-import). */
export interface HarnessLedgerDto {
  seq: number;
  digest: string;
  diverged?: boolean;
}

/** A session with the agent harness's own fields, which no other read returns (WP109-FU-2). Deleted sessions included. */
export interface HarnessSessionRow {
  /** As a lean read gives it, `sharedWith` included. */
  session: ChatSessionDto;
  sessionType: 'chat' | 'agent';
  nextSeq: number;
  harnessVersion?: HarnessVersionDto;
  harnessLedger?: HarnessLedgerDto;
  erasureRequestedAt?: number;
  /** Present only when the person turned memory off for this conversation. */
  memoryOff?: true;
}

/** The agent harness's fields a write sets, with the session's status and activity when given. Only the fields present are written. */
export interface HarnessSessionPatch {
  harnessVersion?: HarnessVersionDto;
  harnessLedger?: HarnessLedgerDto;
  erasureRequestedAt?: number;
  status?: string;
  lastActivityAt?: number;
}

/** A session as the caller's unit of work already locked, created or bound it: its counter, ledger and, where the store keeps one, its change counter. */
export interface DurableSessionState {
  lastSeq: number;
  ledger: HarnessLedgerDto | null;
  rev?: number;
}

/** The durable session a run may write: its actor's own (any, for a collaborator's run), of the run's kind, live. */
export interface DurableSessionScope {
  actorId: string;
  collaborator: boolean;
  /** An agent chat of this agent; absent, a plain chat. */
  agentKey?: string;
}

/** What a durable run's write sets on its session besides the rows. Only the fields present are written. */
export type DurableRunState = Omit<
  TurnSessionPatch,
  'lastActivityAt' | 'title' | 'clearFailReason' | 'leaseRunId' | 'failReason'
> & {
  lastActivityAt?: number;
  /** A string sets it; `null` clears it. */
  failReason?: string | null;
};

/** The rows of a durable write: as given, or built once their citations have ids (an answer names its citations by id). */
export type DurableRows =
  | ReadonlyArray<NewMessage>
  | {
      citations: NewCitation[];
      build: (citations: CitationDto[]) => ReadonlyArray<NewMessage>;
    };

interface DurableRowsWriteBase {
  /**
   * The session's ledger once the rows are stored, from the ledger it had, its counter before them, and the rows as a
   * read returns them; null leaves it. Called only when the session has a ledger.
   */
  ledgerAfter: (
    ledger: HarnessLedgerDto,
    lastSeq: number,
    rows: ReadonlyArray<IMessage & { seq: number }>,
  ) => HarnessLedgerDto | null;
  /** Kept to the newest `MAX_CONVERSATION_ERRORS` errors on every store; a `failReason` of `null` clears it. */
  state?: DurableRunState;
}

/**
 * Which session takes the rows: the one `scope` admits (absent: the session of that id in the org), read in this unit;
 * or the session as the unit already holds it (`accounted`), whose checks were made when it was locked, created or
 * bound. Counters that are no longer the session's are refused, never written past.
 */
export type DurableRowsWrite = DurableRowsWriteBase &
  (
    | { scope?: DurableSessionScope; accounted?: never }
    | { accounted: DurableSessionState; scope?: never }
  );

/** A deleted session whose erasure was asked for and has not finished (the marker goes with the session). */
export interface ErasureRequestDto {
  orgId: string;
  sessionId: string;
  requestedAt: number;
  deletedBy?: string;
}

/** A record a redaction was asked for, and the request that reached it last. */
export interface RedactionRequestRef {
  recordId: string;
  request: string | null;
}

/** A session's deletion fields and how many messages and citation links it holds (the erasure backfill). */
/** What one `redactRecordText` call changed. */
export interface RecordRedactionDto {
  citations: number;
  messages: number;
  /**
   * The approvals still asking that this call settled as expired in the rows (present when any was). The caller refuses
   * each in its own store too: a saved card is only what the person sees.
   */
  approvals?: SettledApproval[];
}

export interface SessionDeletionDto {
  orgId: string;
  sessionId: string;
  isDeleted: boolean;
  deletedBy?: string;
  erasureRequestedAt?: number;
  updatedAt?: Date;
  messages: number;
  citations: number;
}

/** Keyset position of the chat lifecycle sweeps, which read every org: `(deletedAt, id)`. */
export interface DeletedSessionCursor {
  deletedAt: number;
  id: string;
}

/** Keyset position of the temporary-chat sweep, which reads every org: `(expiresAt in ms, id)`. */
export interface ExpiredTemporaryCursor {
  expiresAt: number;
  id: string;
}

/** An expired temporary chat of any org, with the org and owner its clean-up acts for. */
export interface ExpiredTemporaryDto extends ExpiredTemporaryCursor {
  orgId: string;
  userId: string;
}

/** A deleted session of any org, as the chat lifecycle sweeps list it. */
export interface DeletedSessionDto {
  orgId: string;
  id: string;
  ownerId: string;
  /** The people it was shared with (the owner excluded). */
  sharedWithUserIds: string[];
  deletedAt: number;
  accessRevokedAt?: number;
  /** When its erasure was handed to the agent harness; only set on a handover listed as stalled. */
  erasureRequestedAt?: number;
}

/** A chat attachment a message of the session carries. */
export interface SessionAttachmentRef {
  recordId: string;
  virtualRecordId?: string;
}

/** A person's own conversation, as `listUserSessionsAfter` lists it. */
export interface UserSessionDto {
  _id: string;
  sessionType: 'chat' | 'agent';
  title?: string;
  agentKey?: string;
  createdAt?: Date;
  updatedAt?: Date;
}

/** A caller-allocated session id that a session already holds (`NewSession.id`): nothing was written. */
export class SessionExistsError extends Error {
  constructor(readonly id: string) {
    super('A conversation with this id already exists');
    this.name = 'SessionExistsError';
  }
}

/**
 * `currentPartVersions` on a store that reads the text and the conversation state apart (MongoDB): some rows kept
 * changing across every try, so no version of theirs could be paired with a state. Not an outage: `settled` are the
 * rows that held still, each paired with its state; `unsettledIds` the ones left out. A reader that must not serve a
 * row it could not pin (the serve gate) lets it propagate; one that omits and counts such a row may use both.
 */
export class PartVersionsUnsettledError extends Error {
  constructor(
    readonly settled: PartVersionDto[],
    readonly unsettledIds: string[],
  ) {
    super('Message revisions kept moving while their conversations were read');
    this.name = 'PartVersionsUnsettledError';
  }
}

/** A session in progress and when it last showed a sign of life (epoch ms). */
export interface IdleRunSession {
  orgId: string;
  id: string;
  userId: string;
  lastActivityAt: number;
}

/** A deleted session written before deletes recorded `deletedAt` (epoch ms fields). */
export interface UndatedDeletedSession {
  orgId: string;
  id: string;
  lastActivityAt?: number;
  updatedAt?: number;
}

/** A live agent chat that is in a project, as the move-out of agent chats from projects reads it. */
export interface AgentSessionInProject {
  orgId: string;
  id: string;
  userId: string;
  agentKey?: string;
  projectId: string;
  projectVisibility?: 'private' | 'project';
  /** Whether anyone is named on it (share rows). */
  hasMembers: boolean;
}

/**
 * What a write did to a conversation, as the change row written in the write's own transaction says it (on a
 * standalone MongoDB server, after it: there a row can be missing, and reconciliation repairs that). A row only
 * names what changed: a reader takes the current state from the store (`currentPartVersions`), so rows that arrive late,
 * twice or out of order mislead nobody.
 */
export type ConversationChangeKind =
  /** Rows appended: a turn, a durable run's rows, a fork's copies. */
  | 'messages.added'
  /** A row's text changed in place: a regenerate, an edited question, a redaction. */
  | 'messages.rewritten'
  /** Rows removed: retired to an emptied marker, or deleted. */
  | 'messages.removed'
  /** The conversation was deleted, discarded, expired or erased. */
  | 'session.deleted'
  /** Who it is shared with changed. */
  | 'session.sharing'
  /** It was linked to, moved between or unlinked from a project. */
  | 'session.project'
  /** Who can see it changed with no share change: its visibility within its project, or it was archived or restored. */
  | 'session.visibility'
  /** It was handed to another owner. */
  | 'session.owner'
  /** Its memory switch was turned on or off. */
  | 'session.memory'
  /** An edition's own write of the session. */
  | 'session.updated';

export interface ConversationChange {
  orgId: string;
  sessionId: string;
  kind: ConversationChangeKind;
  /** The rows the change touched; empty for a change of the conversation itself. */
  messageIds: readonly string[];
}

/**
 * Who can read a conversation, as the store says it now: its owner, the people and teams it is shared with, and the
 * project it is open to. A descriptor, never expanded members: no project or team directory is asked.
 */
export interface AudienceDescriptor {
  owner: string;
  /** Sorted, each once. */
  shareUsers: string[];
  /** Sorted, each once. Teams an edition shares with (its `teamId` share rows); none in this edition's own sharing. */
  shareTeams: string[];
  /** The project the conversation is open to; absent when private to its owner (in a project or not). */
  openProject?: string;
}

/** A conversation's state now: whether it is live, its memory switch, where it sits and who can read it. */
export interface ConversationStateDto {
  /** Not deleted. */
  live: boolean;
  temporary: boolean;
  /** The conversation's own memory switch (`setMemoryOn`); on unless the person turned it off. */
  memoryOn: boolean;
  ownerId: string;
  agentKey: string | null;
  projectId: string | null;
  audience: AudienceDescriptor;
}

/** The question an answer answers, at the revision it had when the answer was marked (`markAnswerServable`). */
export interface AnswerQuestionRef {
  messageId: string;
  contentRev: number;
}

/**
 * A fingerprint of the rows of a message's conversation ahead of it (`seq` below its own): how many there are, how many
 * are not removed, and the sum of their content revisions. It moves when and only when a row ahead is rewritten
 * (`contentRev` only rises), retired or deleted, never for a later row, feedback or a mark (memory v2, answer marks).
 */
export interface HistoryRevisions {
  rows: number;
  live: number;
  revs: number;
}

/** A message's `HistoryRevisions`, as `historyRevisions` reads it. */
export interface MessageHistoryRevisions extends HistoryRevisions {
  messageId: string;
}

/** A message's current version and the state of its conversation, as one batched read gives them. */
export interface PartVersionDto {
  messageId: string;
  sessionId: string;
  /** Moves on every write that changes the row's text (`content`, `parts`); 0 for a row never rewritten. */
  contentRev: number;
  /** The row's text as read with `contentRev`, in the same read: a reader registers this text at this revision. */
  content: string;
  parts?: unknown;
  /** The rest of what names the row's words (type, time said, who said them), from the same read. */
  messageType: string;
  createdAt?: number;
  senderId?: string;
  authorUserId?: string;
  requestedBy?: string;
  foreignTurn?: boolean;
  copied?: boolean;
  metadata?: Record<string, unknown>;
  /** An answer's turn label as stored with it, unparsed; absent on a row that stores none. */
  label?: unknown;
  /** An answer's `markAnswerServable` mark, unparsed; absent on a row never marked. */
  memoryServable?: unknown;
  /** Retired: the row stays only as an emptied marker. */
  removed: boolean;
  session: ConversationStateDto;
}

/** A conversation's state with the session fields a reader takes in the same read, so all of them are one snapshot. */
export interface SessionStateDto extends ConversationStateDto {
  sessionId: string;
  /** Null when the conversation is in no project. */
  projectVisibility: 'private' | 'project' | null;
  /** The session's change counter. */
  rev: number;
  /** Null on an older row that records none. */
  sessionType: 'chat' | 'agent' | null;
}

/** A session of a person who leaves. */
export interface OwnedForHandover {
  sessionId: string;
  /** Someone else holds a share of it. */
  shared: boolean;
  /** The project whose people it is open to. */
  projectId?: string;
}

export interface ConversationRepository {
  /** False when the store is not connected (unit tests); callers skip optional reads then. */
  isConnected(): boolean;
  /** Fields a session row may carry that no response holds (internal bookkeeping a read never selects). */
  internalSessionFields(): ReadonlySet<string>;
  /** A session by id alone, for reloading a row the caller already authorised. */
  findById(id: string): Promise<ChatSessionDto | null>;
  // ---- sessions: create and read
  /**
   * Creates the session and its first message together (one `Tx` when given). A `fields.id` some session already
   * holds is refused `SessionExistsError` and writes nothing, so a caller-derived id makes a create happen once.
   */
  openSession(
    fields: NewSession,
    firstMessage: NewMessage,
    tx?: Tx,
  ): Promise<ChatSessionDto>;
  /** Creates an empty session; its messages are appended after. */
  createSession(fields: NewSession, tx?: Tx): Promise<ChatSessionDto>;
  /**
   * A live (not deleted) session of the org and kind by id, whoever owns it: for a guard that decides access itself,
   * and for reloading the row a guard authorised. A malformed id finds nothing.
   */
  findLive(
    scope: SessionScope,
    id: string,
    orgId: string,
    tx?: Tx,
    lookup?: SessionLookup,
  ): Promise<ChatSessionDto | null>;
  /** A live session's detail fields, for the conversation page; `lookup` as `findLive` takes it. */
  findDetail(
    scope: SessionScope,
    id: string,
    orgId: string,
    lookup?: SessionLookup,
  ): Promise<SessionDetailDto | null>;
  /**
   * Renames a live session and moves its change counter (readers learn of a rename by `rev`); the guard decided who
   * may. Null when there is no such session.
   */
  renameSession(
    scope: SessionScope,
    id: string,
    orgId: string,
    title: string,
    tx?: Tx,
    lookup?: SessionLookup,
  ): Promise<ChatSessionDto | null>;
  /**
   * Soft-deletes a live plain chat the guard authorised, with the citations its messages carry: the deleted chat and
   * those citations' ids. Null when there is no such chat. `bumpAcl` also moves its access version, in the same write.
   */
  softDeleteGranted(
    id: string,
    orgId: string,
    by: string,
    opts: { bumpAcl?: boolean },
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null>;
  /**
   * Applies an access policy's own change to a live session (`EditionSessionUpdate`); the session after it, or null
   * when there is none. A store that keeps no such fields refuses it.
   */
  applyEditionUpdate(
    scope: SessionScope,
    id: string,
    orgId: string,
    update: EditionSessionUpdate,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /** The owner only; the row a new turn is added to. A member a chat is shared with, write level included, can read it but not continue it. */
  findForTurn(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /** Agent chats: owner or member (write level when asked); a malformed id finds nothing. */
  findAgentWithAccess(
    id: string,
    agentKey: string,
    actor: SessionActor,
    level: AccessLevel,
  ): Promise<ChatSessionDto | null>;
  /** Owner-only (also the initiator) lookups for title, project link and visibility changes. */
  findOwnedByInitiator(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
  ): Promise<ChatSessionDto | null>;
  /** The caller's own conversation by user id, for retitling. */
  findOwned(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /** The caller's own live, unarchived chats copied from `sourceId`, oldest first, so the original can link to its forks. */
  listForksOf(
    scope: SessionScope,
    sourceId: string,
    actor: SessionActor,
  ): Promise<ChatSessionDto[]>;
  /** Initiator of a conversation the caller may share. Plain chats unless a scope says otherwise. */
  findForShare(
    id: string,
    actor: SessionActor,
    scope?: SessionScope,
  ): Promise<ChatSessionDto | null>;
  findForUnshare(
    id: string,
    actor: SessionActor,
    scope?: SessionScope,
  ): Promise<ChatSessionDto | null>;
  /**
   * A live conversation of the org and of the scope's kind, whoever asks: for a route whose guard has granted the caller.
   * Given `tx`, the row is held until the unit ends, so a read-modify-write of its members loses no concurrent change.
   */
  findGranted(
    scope: SessionScope,
    id: string,
    orgId: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /** The conversation the owner may delete. */
  findDeletable(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /** The owner; the row to (un)archive. */
  findArchivable(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /** Chats: initiator or a member; agent chats: the owner. The row feedback is left on. */
  findForFeedback(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /** One page of a conversation list (`ConversationListQuery`), with the count of matches when asked for. */
  listConversations(
    q: ConversationListQuery,
  ): Promise<{ rows: ChatSessionDto[]; total: number }>;
  /**
   * The caller's own sessions within the list's parts whose questions or notes of
   * theirs match `escapedSearch` (never tool output), and their newest matching answers in other sessions for the
   * reader check to decide on. A row with no author is the owner's: only the owner added turns before authorship.
   */
  findContentCandidates(
    q: {
      orgId: string;
      userId: string;
      /** The list's parts, their searches left out; a session in any of them counts. */
      parts: readonly ConversationListPart[];
    },
    escapedSearch: string,
    limits: ContentSearchLimits,
  ): Promise<ContentCandidates>;
  /** The projection the conversation page needs, for what the user can see. */
  findVisibleSummary(q: SessionListQuery): Promise<SessionSummary | null>;
  listSessions(q: SessionListQuery): Promise<SessionPage>;
  /** Rows shared with the user for one agent. */
  listAgentSharedWithMe(q: {
    orgId: string;
    userId: string;
    agentKey: string;
    status?: string;
    sort: Record<string, 1 | -1>;
    skip: number;
    limit: number;
  }): Promise<ChatSessionDto[]>;
  /** Archived chats and agent chats matching a title or content search, merged. */
  searchArchived(q: {
    orgId: string;
    userId: string;
    escapedSearch: string;
    contentMatchIds: string[];
    deletedAgentKeys: string[] | null;
    skip: number;
    limit: number;
  }): Promise<ArchivedSearchResult>;
  /** The user's archived agent chats grouped by agent. */
  listArchivedAgentGroups(q: {
    orgId: string;
    userId: string;
    deletedAgentKeys: string[] | null;
    agentSkip: number;
    agentLimit: number;
    chatsPerAgent: number;
    /** The access policy's own archive condition, in place of the conversation-wide one (MongoDB only). */
    editionState?: EditionSessionFilter;
    /** The policy's own extra condition on the caller's archive (MongoDB only). */
    editionClause?: EditionSessionFilter;
    /** The fields a row carries, when the policy names them; else a row's default fields. */
    rowFields?: readonly string[];
    /** The policy's own session fields stay on the rows. */
    editionFieldsShown?: boolean;
  }): Promise<{ groups: AgentArchiveGroup[]; totalAgents: number }>;
  /**
   * Several list parts as one page, newest activity first, each row tagged `agent` or `assistant` by its kind, with the
   * count of each part: the archive search across plain and agent chats.
   */
  listConversationUnion(q: {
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
  }>;
  /**
   * Ids of `userId`'s own sessions with a message of theirs whose text matches:
   * their questions and answers, never tool output. A chat shared with them or
   * visible through a project matches by title alone (`listSessions` with
   * `search`): a message there can be an answer hidden from them, and a match on
   * its text would tell whether it holds the words searched for.
   */
  findIdsByContent(
    orgId: string,
    userId: string,
    escapedSearch: string,
    limit?: number,
  ): Promise<ContentMatches>;
  /**
   * Title, agent and project of the sessions the user may see, for display only.
   * An archived chat is returned only where the archive can open it: to its
   * owner, and to people it is shared with when it is an assistant chat.
   */
  listVisibleSummaries(
    orgId: string,
    userId: string,
    ids: string[],
    accessibleProjectIds: string[],
    /** The caller's list rule as the guard gave it, in place of the default one; the archive rule still applies. */
    scope?: ListScope,
  ): Promise<VisibleSummaryRow[]>;
  /** Project conversation list (owner's rows, or project-visible ones). */
  listByProject(q: {
    orgId: string;
    projectId: string;
    userId: string;
    skip: number;
    limit: number;
  }): Promise<SessionPage>;
  /**
   * Live chats per project that this person can open: their own, and the ones
   * shared to the project. Another member's private chat is not counted.
   * `scope` is the project chat list's, when the guard gave one, so the count matches that list.
   */
  countByProject(
    orgId: string,
    userId: string,
    projectIds: string[],
    scope?: ListScope,
  ): Promise<Map<string, number>>;
  /** Compare models: the hidden branches of a chat that `userId` started, or anyone when not given, oldest first. */
  listBranches(
    orgId: string,
    parentId: string,
    userId: string | undefined,
    tx?: Tx,
  ): Promise<ChatSessionDto[]>;
  /** Compare models: every branch the user started, in any chat, last touched before `beforeMs`. */
  listStaleBranches(
    orgId: string,
    userId: string,
    beforeMs: number,
  ): Promise<ChatSessionDto[]>;
  /** Compare models: removes branches of a chat for good, with their messages. Every branch when `ids` is omitted. */
  discardBranches(
    orgId: string,
    parentId: string,
    ids?: string[],
    tx?: Tx,
  ): Promise<void>;
  /** Clears the project link of every session of a project; returns the ids of those sessions. */
  unlinkProject(projectId: string, tx?: Tx): Promise<string[]>;
  /**
   * Moves the access version of the sessions, which cached access decisions are keyed on. Only an access policy that keeps
   * access versions calls it.
   */
  bumpAclVersion(orgId: string, ids: string[], tx?: Tx): Promise<void>;
  /** Clears one session's project link, only while it still points at `projectId`. */
  unlinkFromProject(
    orgId: string,
    sessionId: string,
    projectId: string,
  ): Promise<void>;

  // ---- sessions: change
  /** Applies a run's outcome to the session and returns it as saved; null when the session is gone. */
  recordRunState(
    id: string,
    change: RunStateChange,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  setTitle(id: string, title: string, tx?: Tx): Promise<ChatSessionDto | null>;
  /**
   * Sets the title only while it is still `expected`, so a rename made meanwhile is never overwritten, and moves the
   * session's change marker where the store keeps one. Not an edit of the chat: `updatedAt` stays. False when the
   * title changed or the session is gone.
   */
  replaceTitle(
    sessionId: string,
    orgId: string,
    expected: string,
    title: string,
    tx?: Tx,
  ): Promise<boolean>;
  /**
   * Replaces the member list. `clearShareLink` also clears the link when nobody is left. `aclBump` is the edition's
   * access-version update (`acl.versionBump()`), merged into the write; a store that keeps no access version refuses a
   * non-empty one, so no cached access decision outlives the change.
   */
  /**
   * Writes a live session's share state. With `expectedRev` (the counter the caller read) the write lands only while the
   * session is still at it and moves it, so two changes made from one read cannot both land; with `orgId` it is bound
   * to that org. Null when nothing was written.
   */
  setSharing(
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
  ): Promise<ChatSessionDto | null>;
  /** Archives or restores a live session of the org; null when there is none. */
  /** Archives or restores a live session; null when there is none, or it is already in that state. */
  setArchived(
    scope: SessionScope,
    id: string,
    orgId: string,
    archived: { by: string } | null,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /**
   * Removes a session and its messages outright: for a copy that failed half-way, never shown to anyone, and for
   * erasure. `onlyDeleted`: nothing goes unless the session is still deleted. That guards the rows this call removes
   * only: an erasure removes citations and attachments before it, so a chat restore (there is none) would have to refuse
   * a session whose erasure was asked for.
   */
  discardSession(
    id: string,
    orgId: string,
    tx?: Tx,
    opts?: { onlyDeleted?: boolean },
  ): Promise<{ sessions: number; messages: number }>;
  /**
   * Hard-deletes a temporary chat the actor owns: session, messages, and the
   * citations no other chat names (with their verification rows); `citationIds`
   * are all its messages named. Null when the row is missing, not theirs, or not temporary.
   */
  hardDeleteTemporary(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null>;
  /**
   * Temporary chats of every org past their expiry, by (expiresAt, id) after `after`. A deleted one is left out: it
   * belongs to the deleted-chat purge or the erasure it was handed to, and `hardDeleteTemporary` never removes it.
   */
  listExpiredTemporary(
    now: Date,
    after: ExpiredTemporaryCursor | null,
    limit: number,
  ): Promise<ExpiredTemporaryDto[]>;
  /**
   * The owner pins or unpins their own chat. Pinning an archived chat finds nothing; unpinning always works so a stale pin can be
   * cleared. Neither changes `updatedAt`. Repeating either is a no-op that still returns the row.
   */
  setPinned(
    id: string,
    actor: SessionActor,
    pinned: boolean,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /** Soft delete of a chat with the soft delete of the citations its messages carry. */
  softDelete(
    id: string,
    actor: SessionActor,
    tx?: Tx,
  ): Promise<{ session: ChatSessionDto; citationIds: string[] } | null>;
  /**
   * Soft delete of a live agent chat of the org and the agent, in one conditional write: null when there is none (another
   * org's, another agent's, a plain chat, or one already deleted), so only one of two concurrent deletes writes.
   */
  softDeleteAgent(
    id: string,
    orgId: string,
    userId: string,
    agentKey: string,
    tx?: Tx,
  ): Promise<ChatSessionDto | null>;
  /**
   * Soft-deletes every live session of an agent in the org, whoever started it, but those whose ids are in `keep`.
   * Returns how many changed. A null `deletedBy` (a background job) leaves the field as it was.
   */
  softDeleteByAgent(
    orgId: string,
    agentKey: string,
    deletedBy: string | null,
    tx?: Tx,
    keep?: readonly string[],
  ): Promise<number>;
  /**
   * Soft-deletes every live session linked to a project as by `deletedBy`, private ones of every member included. Returns
   * the ids this call deleted: never one deleted before it, nor one moved out of the project before its write.
   */
  softDeleteProjectSessions(
    orgId: string,
    projectId: string,
    deletedBy: string,
    tx?: Tx,
  ): Promise<string[]>;
  /** Soft-deletes every live session linked to a project, private ones of every member included. Returns how many changed. */
  softDeleteByProject(
    orgId: string,
    projectId: string,
    deletedBy: string | null,
    tx?: Tx,
  ): Promise<number>;
  /**
   * Soft-deletes every live session the person owns, dated `deletedAt` (epoch ms), so the chat purge takes them once that
   * is past the grace window; those in `keep` stay. Returns how many changed.
   */
  softDeleteByOwner(
    orgId: string,
    userId: string,
    deletedAt: number,
    keep?: readonly string[],
  ): Promise<number>;
  setProjectLink(
    scope: SessionScope,
    id: string,
    link: {
      projectId: string;
      projectVisibility: 'private' | 'project';
    } | null,
  ): Promise<ChatSessionDto | null>;
  setProjectVisibility(
    scope: SessionScope,
    id: string,
    visibility: 'private' | 'project',
  ): Promise<ChatSessionDto | null>;

  // ---- run lease (never inside a turn transaction)
  /** `lookup`: the condition the chat was read with, applied in place of the kind as there. Only the owner's chat still. */
  reserveRun(
    scope: SessionScope,
    id: string,
    actor: SessionActor,
    settleMs?: number,
    lookup?: Pick<SessionLookup, 'editionFilter'>,
  ): Promise<RunReservation | null>;
  releaseRun(r: RunReservation): Promise<void>;
  touchRun(id: string, runId?: string): Promise<void>;
  /**
   * Whether no run has taken the chat since this reservation did, and holds it to the end of the unit: a run that takes
   * it waits, so what the unit writes beside this is written by the run that has the chat. Not so on a standalone
   * MongoDB, which has no transactions.
   */
  holdRun(
    r: Pick<RunReservation, 'sessionId' | 'runId'>,
    tx?: Tx,
  ): Promise<boolean>;
  /**
   * Sessions of every org still in progress whose last activity is between the two times (epoch ms), oldest first. Left
   * out: a durable session, which waits on a person for as long as they take and is closed by its own engine, and a
   * session whose run holds a lease, which has its own expiry.
   */
  listIdleRuns(
    since: number,
    until: number,
    limit: number,
  ): Promise<IdleRunSession[]>;

  /**
   * A turn's terminal write: only the fields `patch` names, while the session is not deleted (and, with
   * `leaseRunId`, while that run still holds its lease). False when nothing matched.
   */
  patchTurnSession(
    id: string,
    orgId: string,
    patch: TurnSessionPatch,
    tx?: Tx,
  ): Promise<boolean>;
  /**
   * Takes `k` change stamps from the session's `rev` for rows changed in place and returns the first; the block is
   * `[first .. first + k - 1]`. Taken in the transaction of the row write, before it.
   */
  reserveChangeRevs(
    sessionId: string,
    orgId: string,
    k: number,
    tx?: Tx,
  ): Promise<number>;

  // ---- messages: every row write takes a change stamp from the session's `rev`
  /**
   * Appends rows after the session's last: their `seq` and change stamps are taken from the session's counters in the
   * same write that moves its `lastActivityAt` forward. Rows come back without their label.
   */
  appendMessages(
    sessionId: string,
    orgId: string,
    msgs: NewMessage[],
    tx?: Tx,
    opts?: RowWriteOptions,
  ): Promise<MessageDto[]>;
  /**
   * Replaces a message wholesale, keeping its id, position and session; stamped. The label of the version it replaces
   * is archived in the same write. Null when the row is gone (or kept changing under the write).
   */
  replaceMessage(
    messageId: string,
    orgId: string,
    msg: NewMessage,
    tx?: Tx,
    opts?: RowWriteOptions,
  ): Promise<MessageDto | null>;
  /**
   * Removes rows of one session: each stays as an emptied, stamped marker that every read skips, an answer's label
   * archived with the time it was retired. How many it removed.
   */
  retireMessages(
    sessionId: string,
    orgId: string,
    messageIds: readonly string[],
    removedBy?: string,
    tx?: Tx,
  ): Promise<number>;
  /** `sessionId` narrows the delete to one session's rows, so an id from elsewhere matches nothing. */
  deleteMessages(
    messageIds: string[],
    orgId: string,
    tx?: Tx,
    sessionId?: string,
  ): Promise<number>;
  /**
   * Rewrites a stored `user_query` row of the session (an edited question): only `content`, and its files when given
   * (omitted keeps the stored ones); stamped. A file the question did not have counts as put there by the editor. Mentions and seq stay. Null when the id is not a live question of that session.
   * With `writer`, somebody else's question in a chat that was handed over becomes theirs in the same write, with what
   * they ask it with; its files stay with whoever put them there. Any other question stays whose it is.
   * `content` null leaves the words as they are stored.
   */
  updateUserQueryContent(
    messageId: string,
    orgId: string,
    sessionId: string,
    content: string | null,
    files?: QuestionFiles,
    tx?: Tx,
    writer?: QuestionWriter,
  ): Promise<MessageDto | null>;
  /** Who put each file on a live question there; none for an id that is no live question of that session. */
  whoPutQuestionFiles(
    orgId: string,
    sessionId: string,
    messageId: string,
    tx?: Tx,
  ): Promise<FilePutBy[]>;
  /**
   * Records one user's feedback, replacing the entry the same `feedbackProvider` gave before; not stamped (a reader
   * only sees their own). The message after the change. A store that projects per row returns it without the fields
   * only its author may see.
   */
  appendFeedback(
    messageId: string,
    orgId: string,
    feedback: unknown,
    tx?: Tx,
  ): Promise<MessageDto | null>;
  /**
   * Records on an answer that stays that a failed try to generate it again carried out an action
   * (`metadata.ranAction`): for as long as the answer is there, unlike the chat's list of failures, which keeps only
   * the newest. Not stamped: neither its text nor who can read it changes.
   */
  markAnswerActed(messageId: string, orgId: string, tx?: Tx): Promise<void>;
  /**
   * Messages of the org by id, in any of its chats and removed ones included, with their labels: for the
   * reader check only. Ids that are not messages of the org are left out.
   */
  listMessageLabels(
    orgId: string,
    messageIds: string[],
  ): Promise<Map<string, MessageLabelRow>>;
  /**
   * The answers and errors of these chats of the org that one of `runIds` wrote, by the run of their current version
   * (`runId`) or of an archived one (`labelHistory[].runId`), read as `listMessageLabels` reads them; removed ones
   * included. For the reader check only: a file a run read takes the label of the version its writing run wrote. A
   * store that keeps no runs on a message finds none, so such a file hides what was built on it.
   */
  listMessagesOfRuns(
    orgId: string,
    sessionIds: string[],
    runIds: string[],
  ): Promise<MessageLabelRow[]>;
  /** The answers and errors these runs wrote in a chat of the org, removed ones included, by their current version. */
  listStepsOfRuns(
    orgId: string,
    sessionId: string,
    runIds: string[],
  ): Promise<RunStepsRow[]>;
  /**
   * The labels of the answers and errors of a chat of the org, oldest first, up to `maxSeq`, removed ones included; one
   * that keeps none comes without. For the reader check only.
   */
  listLabelledAnswers(
    orgId: string,
    sessionId: string,
    maxSeq: number,
  ): Promise<LabelledAnswerRow[]>;
  /**
   * The stored closures of answer versions of the org, by key (`rowId@ver`); a key with none is left out. For the reader
   * check only. A store that keeps no closures finds none, and the reader check makes them on every read.
   */
  listAnswerClosures(
    orgId: string,
    keys: string[],
  ): Promise<Map<string, AnswerClosureDoc>>;
  /** Stores closures of answer versions of the org, each replacing any stored under its key. */
  saveAnswerClosures(
    orgId: string,
    closures: AnswerClosureDoc[],
  ): Promise<void>;
  /**
   * The messages of these chats of the org that carry a share, on their current version or an archived one, with
   * nothing else of them: what the reader check reads to notice a share made after a closure. A store that keeps no
   * shares on a message (it reads them as absent everywhere) finds none.
   */
  listShareMarks(orgId: string, sessionIds: string[]): Promise<ShareMarkRow[]>;
  /** The session's first question or note, removed or not; null when it has none. */
  findOpeningMessage(
    sessionId: string,
    orgId: string,
    tx?: Tx,
  ): Promise<OpeningMessageDto | null>;
  /** One live (not removed) message of a session, under the edition's row conditions when given. */
  findMessage(
    sessionId: string,
    orgId: string,
    messageId: string,
    tx?: Tx,
    rowFilter?: EditionRowFilter,
  ): Promise<MessageDto | null>;
  /**
   * Oldest first unless `order` is 'desc'. Never returns messages for more than one session, nor removed ones. With
   * `maxSeq`, only the messages up to that place in the chat (the turn a message closes, read newest first).
   */
  listMessages(
    sessionId: string,
    q: {
      orgId: string;
      skip?: number;
      limit?: number;
      withCitations?: boolean;
      order?: 'asc' | 'desc';
      /**
       * A durable answer's label (P2.5a), never read unless asked for: it names sources a reader may not see. And
       * whether a question came with what its thread says (`carriedThread`).
       */
      withLabels?: boolean;
      /**
       * In a chat that was handed over, a row someone else than its owner wrote names them as its sender too: a turn's
       * history is read so.
       */
      withSenders?: boolean;
      /** The caller read in this unit that the chat had one owner only: on MongoDB it is not looked up again. */
      neverHandedOver?: boolean;
      /** Only messages after this seq (a keyset page); with `skip` it counts from there. */
      afterSeq?: number;
      maxSeq?: number;
      /** Only rows of these types. */
      messageTypes?: readonly string[];
      rowFilter?: EditionRowFilter;
    },
    tx?: Tx,
  ): Promise<MessageRow[]>;
  /**
   * One page of sessions' messages in a single read, grouped by session, oldest first; with `places`, only the messages
   * at them.
   */
  listMessagesOfSessions(
    sessionIds: string[],
    q: { orgId: string; withCitations?: boolean; places?: SessionPlaces[] },
  ): Promise<Map<string, MessageRow[]>>;
  /**
   * The text of the owner's own live messages up to `lastSeq` that carry an artifact marker (`::artifact[`), for a
   * fork's artifact copy: a collaborator's artifacts are never copied.
   */
  listArtifactMarkerContents(
    sessionId: string,
    orgId: string,
    lastSeq: number,
    rowFilter?: EditionRowFilter,
  ): Promise<string[]>;
  /** The session's live rows (removed ones left out), up to `maxSeq` and under the edition's row conditions when given. */
  countMessages(
    sessionId: string,
    orgId: string,
    opts?: { rowFilter?: EditionRowFilter; maxSeq?: number },
  ): Promise<number>;
  /** The newest question of the session asked at or before `at`, or null. */
  findLatestQuestionBefore(
    sessionId: string,
    orgId: string,
    at: Date,
  ): Promise<string | null>;
  /**
   * The answer to each of these questions of the session: the message right after the question, among questions and
   * answers, when it is an answer. At most `MAX_ANSWER_LOOKUP` ids per call; other ids are skipped.
   */
  findAnswers(
    sessionId: string,
    orgId: string,
    questionIds: string[],
  ): Promise<Map<string, string>>;
  /** Attachment ids and the cited record of each citation, for permission sync. */
  listAttachmentsAndCitedRecords(
    sessionId: string,
  ): Promise<AttachmentsAndCitedRecords[]>;

  // ---- answer shares: one atomic write each, guarded by what must still hold, so concurrent asks never refuse each
  // other or the asker's own share, dismiss or stop; each gives the row a fresh change stamp
  /**
   * Adds a member's ask while the answer is still at `labelVer`: one waiting ask per person per version. A dismissed,
   * answered or void ask of theirs leaves them free to ask again. The write holds the rule: no ask of theirs for the
   * version may be open, and if they asked before, the answer's share must still be `share`, the one the caller read
   * and found does not cover them (none, or one that no longer does: the reader check's `consentCovers` decides that,
   * so this store does not). False when the answer moved on, the row is gone or the rule no longer holds: asks
   * arriving together, a double click included, add one.
   */
  addShareRequest(
    row: AnswerRowRef,
    labelVer: string | undefined,
    request: ShareRequestDto,
    share: AnswerConsentDto | null,
    tx?: Tx,
  ): Promise<boolean>;
  /**
   * Closes the open asks for version `ver` (only those of `by`, when given, and only those made in another membership
   * than `notSince`, when that is) where they are. Whose asks it closed; none when no such ask was open, and then
   * nothing is written.
   */
  closeShareRequests(
    row: AnswerRowRef,
    asks: {
      ver: string;
      state: ClosedShareRequestState;
      by?: readonly string[];
      /** A membership (`ShareRequestDto.memberSince`), or null for one no row dates: an ask with no membership stays. */
      notSince?: string | null;
      /**
       * Write no change stamp: neither the row's `changeRev` nor the chat's `rev` moves, so no reader's feed or live
       * update hears of it. For a close its sender must not be able to tell from an ask still open.
       */
      quiet?: boolean;
    },
    tx?: Tx,
  ): Promise<string[]>;
  /**
   * Shares the answer while it is still at `labelVer` and its share is still `expected`, and answers the open asks it
   * covers where they are. Whose asks it answered; null when the answer or its share changed since they were read.
   */
  setAnswerConsent(
    row: AnswerRowRef,
    share: NewAnswerShare,
    tx?: Tx,
  ): Promise<string[] | null>;
  /** Stops the answer's share for some people alone, or covers them again (`AnswerConsentChange`); false when it changed since. */
  changeAnswerConsent(
    row: AnswerRowRef,
    change: AnswerConsentChange,
    tx?: Tx,
  ): Promise<boolean>;
  /**
   * Ends the answer's share, whatever version it was for (only one `onlyBy` made, when given): the share it ended,
   * with whom it covered; null when there was none.
   */
  clearAnswerConsent(
    row: AnswerRowRef,
    onlyBy?: string,
    tx?: Tx,
  ): Promise<EndedAnswerShare | null>;
  /**
   * Ends the shares of the answer's earlier versions, which its archived labels keep (only one `onlyBy` made, or of
   * version `ver`, when given): those it ended.
   */
  clearArchivedConsents(
    row: AnswerRowRef,
    only?: { by?: string; ver?: string },
    tx?: Tx,
  ): Promise<AnswerConsentDto[]>;

  // ---- citations
  createCitations(cs: NewCitation[], tx?: Tx): Promise<CitationDto[]>;
  getCitations(ids: string[], orgId: string): Promise<CitationDto[]>;
  /** Removes citations of the org outright (erasure); the count removed. */
  deleteCitations(ids: string[], orgId: string, tx?: Tx): Promise<number>;
  /** The org's citations in id order after `page.after`, at most `page.limit` (the citation backfill's resumable page). */
  citationsAfter(
    orgId: string,
    page: { after?: string; limit: number },
  ): Promise<CitationDto[]>;
  /**
   * Sets `blockId` and `blockHash` on citations of the org that have no `blockId` (MEM-V2-CIT-5): never a chat or a
   * redacted citation, never anything else. A malformed block id refuses its fill; a malformed hash is left out.
   * Counts the citations written.
   */
  fillCitationBlocks(
    orgId: string,
    fills: readonly CitationBlockFill[],
  ): Promise<number>;
  /** Which of `ids` a message of the org still names, the messages of `exceptSession` aside. */
  citationIdsInUse(
    orgId: string,
    ids: string[],
    opts?: { exceptSession?: string },
    tx?: Tx,
  ): Promise<string[]>;

  // ---- the agent harness's fields and sweeps (WP109-FU-2)
  /** `forUpdate`: the session row stays locked to the end of `tx` (PostgreSQL), so a check of it holds for the write after. */
  findHarnessSession(
    id: string,
    orgId: string,
    opts?: { forUpdate?: boolean },
    tx?: Tx,
  ): Promise<HarnessSessionRow | null>;
  /**
   * A durable run's rows appended to its session, with `write.state` and the session's ledger, in one unit of work:
   * the rows' seq and change stamps follow the session's counters. The rows as stored; null when no session matches,
   * and then nothing is written, citations included.
   */
  appendDurableRows(
    ref: { sessionId: string; orgId: string },
    rows: DurableRows,
    write: DurableRowsWrite,
    tx: Tx,
  ): Promise<MessageDto[] | null>;
  /**
   * The current version of each of `messageIds` that the org holds, with its conversation's state, in a constant
   * number of reads whatever the count. A message the org does not hold (deleted with its conversation, another org's,
   * a malformed id) is left out. Read from the primary, never from a cache: it is the authority on what exists now.
   */
  currentPartVersions(
    orgId: string,
    messageIds: readonly string[],
  ): Promise<PartVersionDto[]>;
  /**
   * Whether any message of the session, removed ones included, was sent with what its Slack thread says: a question so
   * marked (`carriedThread`) or stored with the words themselves, or a message added to a run with them.
   */
  threadTextReached(orgId: string, sessionId: string): Promise<boolean>;
  /**
   * Memory v2, answer passages: marks the live answer `answer.messageId` of `runId` in `sessionId` as one memory may
   * serve as the assistant's words, pinned to its content revision now (a later rewrite leaves the mark naming an
   * older text), to the question it answers, and to `answer.history` as the caller read it (never recomputed here: a
   * change between that read and this write must make the mark differ from the present). False when no live answer of
   * that run has that id.
   */
  markAnswerServable(
    orgId: string,
    sessionId: string,
    runId: string,
    question: AnswerQuestionRef,
    answer: { messageId: string; history: HistoryRevisions },
  ): Promise<boolean>;
  /**
   * Each message's `HistoryRevisions`, in one batched read from the primary (counts only, never text). A message the
   * org does not hold, a malformed id, one with no `seq`, or one whose conversation holds a row with no `seq` (its place
   * in the order is unknown) is left out: the caller reads it as unknown. `tx`: inside
   * the caller's unit, which sees its own writes (admission reads the question it just stored).
   */
  historyRevisions(
    orgId: string,
    messageIds: readonly string[],
    tx?: Tx,
  ): Promise<MessageHistoryRevisions[]>;
  /**
   * The state `currentPartVersions` gives with each message, for conversations by id: so a conversation with no live
   * message still says who can read it. A conversation the org does not hold is left out. Read from the primary.
   */
  currentSessionStates(
    orgId: string,
    sessionIds: readonly string[],
  ): Promise<SessionStateDto[]>;
  /**
   * Turns the conversation's memory switch on or off, with its change row. Its owner only; false when no such
   * conversation of the org is theirs (a deleted one included), and then nothing is written.
   */
  setMemoryOn(
    id: string,
    actor: SessionActor,
    on: boolean,
    tx?: Tx,
  ): Promise<boolean>;
  /** False when the session does not exist. */
  setHarnessFields(
    id: string,
    orgId: string,
    patch: HarnessSessionPatch,
    tx?: Tx,
  ): Promise<boolean>;
  /**
   * ADR-UI-01 D2: moves `userId`'s "seen up to" mark on the session to `at` unless it already is later, without
   * touching the session's own times; the mark held, or null when there is no such session.
   */
  markHarnessSeen(
    id: string,
    orgId: string,
    userId: string,
    at: number,
    tx?: Tx,
  ): Promise<number | null>;
  /** ADR-UI-01 D2: `userId`'s marks on these sessions of the org; a session they never marked is left out. */
  harnessSeenMarks(
    orgId: string,
    userId: string,
    ids: readonly string[],
  ): Promise<Map<string, number>>;
  /** Live sessions of the org last active before `before`, least recently active first. */
  listIdleSessions(
    orgId: string,
    before: number,
    limit: number,
  ): Promise<string[]>;
  /** Deletes a live session still idle since before `before`, marked for erasure at `at`; false when it no longer is. */
  expireIdleSession(
    orgId: string,
    id: string,
    before: number,
    at: number,
    tx?: Tx,
  ): Promise<boolean>;
  /** Deleted sessions of every org marked for erasure, by (requestedAt, id) after `after`. */
  listErasureRequests(
    after: { requestedAt: number; sessionId: string } | null,
    limit: number,
  ): Promise<ErasureRequestDto[]>;
  /** Deleted sessions by id after `after`, of one org or (null) of every org. */
  listDeletedSessions(
    after: string | null,
    limit: number,
    orgId: string | null,
  ): Promise<SessionDeletionDto[]>;
  /** The named sessions of the org, deleted or not, by id. */
  sessionDeletionStates(
    orgId: string,
    ids: readonly string[],
  ): Promise<SessionDeletionDto[]>;
  /** The user's own sessions that are not deleted (archived included), chats and agent chats, by id after `after`. */
  listUserSessionsAfter(
    orgId: string,
    userId: string,
    after: string | null,
    limit: number,
  ): Promise<UserSessionDto[]>;
  /** Marks the attachments naming `recordIds` removed in the org's messages outside one session; the messages changed. */
  markAttachmentsRemoved(
    orgId: string,
    exceptSessionId: string,
    recordIds: readonly string[],
  ): Promise<number>;
  /**
   * Deleted records' text leaves the org's conversations (`record-redaction.ts`): the tool results of the rows that
   * cite or read them, then their citations' text. It first records the ids as redacted (`listRedactedRecordIds`).
   * Idempotent; a second call changes nothing. How many citations and rows it changed.
   */
  redactRecordText(
    orgId: string,
    recordIds: readonly string[],
    opts?: {
      /** Runs after the rows are cleared and before the citations are marked (the caller's other stores of the text). */
      beforeMarking?: () => Promise<void>;
      /**
       * The request the caller recorded first (`requestRedaction`), stored only with a record nobody requested yet, so a
       * later caller's request that reached the record meanwhile stays the one `finishRedaction` matches. When absent,
       * one is made and recorded as a new request. `finishRedaction` with it marks the records finished only while no
       * later request replaced it.
       */
      request?: string;
      /**
       * A redaction run again (`reopenRedactions`): it records no request, and leaves out a record whose request was
       * taken back meanwhile (`withdrawRedactions`).
       */
      stillRequested?: boolean;
    },
  ): Promise<RecordRedactionDto>;
  /**
   * The answer rows of the org that name any of these records, and their sessions, for the stores that kept what a run
   * read of them (run histories): rows that cite them (redacted citations too), rows whose `sourcesRead` lists them,
   * and rows from before `sourcesRead` in a session with a row citing them (they cannot say what their tools read).
   * Read only.
   */
  rowsNamingRecords(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<{ rowIds: string[]; sessionIds: string[] }>;
  /**
   * The record ids that unredacted citations of the org name, those of graph records only (`namesGraphRecord`), in
   * order after `after`, from at most `limit` citations; `next` is where the following page starts, null at the end.
   * `among`: only those of these records.
   */
  listCitedRecordIds(
    orgId: string,
    after: string | null,
    limit: number,
    among?: readonly string[],
  ): Promise<{ recordIds: string[]; next: string | null }>;
  /**
   * The record ids the org's answers say their tools read (`sourcesRead`, live items left out), from at most `limit`
   * rows in id order after the row `after`; `next` is the row the following page starts after, null at the end. An
   * answer can read a record it never cites, so a sweep that only follows citations misses its tool results.
   */
  listReadRecordIds(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<{ recordIds: string[]; next: string | null }>;
  /**
   * Which of `recordIds` a redaction of the org was asked for (`redactRecordText`), whether or not the org held their
   * text then: the deleted-record sweep redacts again only these in an org whose graph holds no record any more.
   */
  listRedactedRecordIds(
    orgId: string,
    recordIds: readonly string[],
    /** `finished`: only those whose redaction is finished at `CURRENT_REDACTION_VERSION` (`finishRedaction`). */
    opts?: { finished?: boolean },
  ): Promise<string[]>;
  /** Those of `recordIds` a redaction of the org was asked for, each with the request that reached it last (null: from before requests had one). */
  listRedactionRequests(
    orgId: string,
    recordIds: readonly string[],
  ): Promise<RedactionRequestRef[]>;
  /**
   * Takes back redaction requests made for something never deleted (a record group or an app that still exists), finished
   * or not: a row naming it is no longer redacted when a run is admitted or a chat is copied. One a later request
   * reached stays. How many were taken back; text already cleared stays cleared.
   */
  withdrawRedactions(
    orgId: string,
    requests: readonly RedactionRequestRef[],
  ): Promise<number>;
  /**
   * Records the redaction request of the records (committed on its own): from here they are requested and unfinished
   * for `request`. A record delete records it before any step reads a store, so a concurrent delete and a run admitted
   * meanwhile see the records as requested. `redactRecordText` given that `request` does not record it again.
   */
  requestRedaction(
    orgId: string,
    recordIds: readonly string[],
    request: string,
  ): Promise<void>;
  /**
   * For a redaction run again because it was asked for before: as `requestRedaction`, but each record only while its
   * request still exists, in one atomic step, so it never brings back one `withdrawRedactions` took back. The records
   * that are still requested.
   */
  reopenRedactions(
    orgId: string,
    recordIds: readonly string[],
    request: string,
  ): Promise<string[]>;
  /**
   * Marks the records' redaction finished at `CURRENT_REDACTION_VERSION`: every step of the record delete ran (the
   * caller's, around `redactRecordText`). A new request of the record makes it unfinished again: with `request` (the one
   * `redactRecordText` was given), a record a later request reached stays unfinished for that request's caller.
   */
  finishRedaction(
    orgId: string,
    recordIds: readonly string[],
    request?: string,
  ): Promise<void>;
  /**
   * A page of the org's requested records whose redaction is unfinished: requested and not yet finished, or finished at
   * an older `CURRENT_REDACTION_VERSION`. In record id order after `after`; `next` is the cursor of the following page.
   */
  listUnfinishedRedactions(
    orgId: string,
    after: string | null,
    limit: number,
    /** `finished`: the other requested records instead, those finished at the current version. */
    opts?: { finished?: boolean },
  ): Promise<{ recordIds: string[]; next: string | null }>;
  /** Whether a redaction of the org is unfinished, or finished at or after `sinceMs`. */
  redactionsSince(orgId: string, sinceMs: number): Promise<boolean>;
  /**
   * For each record id some message of the org carries, one session whose message does. With the file's owner in
   * `ownerOf`, one that someone else is noted to have put it on carries it only as a copy (`rowsCarrying`).
   */
  findAttachmentCarriers(
    orgId: string,
    recordIds: readonly string[],
    ownerOf?: ReadonlyMap<string, string>,
  ): Promise<Map<string, string>>;
  /**
   * The chats, not deleted, that hold one of `files` for its owner now, each with the ones it holds: the owner sent a
   * message that attaches the file, or an answer in a chat of theirs cites it as a chat attachment (their own copy of a
   * chat keeps the citation alone), or it was made in a chat of theirs. A chat handed over from them (`transferOwners`)
   * counts for what it held by then. A row anyone else sent opens nothing, whatever id it names.
   */
  listOwnedChatsHolding(
    orgId: string,
    files: readonly ChatFileRef[],
  ): Promise<ChatHoldingFiles[]>;
  /** The titles of the org's chats among `ids` (plain and agent chats alike) that are not deleted, by id; for display only. */
  listTitles(
    orgId: string,
    ids: readonly string[],
  ): Promise<Map<string, string>>;

  // ---- an org's or a person's deletion (ORGDEL, CLEANUP-G1, G2)
  /** The person's own sessions that are not deleted, by id. In `tx`, they are held until it ends. */
  listOwnedForHandover(
    orgId: string,
    userId: string,
    tx?: Tx,
  ): Promise<OwnedForHandover[]>;
  /** The person's own sessions open to one of these projects are private from now on (deleted ones too); how many. Their named shares stay. */
  closeToProjects(
    orgId: string,
    userId: string,
    projectIds: readonly string[],
    tx?: Tx,
  ): Promise<number>;
  /**
   * Takes the sessions, not deleted, that were `userId`'s and are someone else's now (`transferOwners`) out of the
   * project; returns their ids. Who a session is shared with stays.
   */
  unlinkTakenFrom(
    orgId: string,
    userId: string,
    projectId: string,
  ): Promise<string[]>;
  /** Up to `limit` sessions, not deleted, that were `userId`'s and are someone else's now (`transferOwners`), by id. */
  listTakenFrom(
    orgId: string,
    userId: string,
    limit: number,
  ): Promise<string[]>;
  /**
   * The sessions `fromUserId` owns among `ids` become `toUserId`'s (owner and initiator) and `toUserId` no longer
   * holds a share of them; the ids moved. In a transaction, a session another transfer moved first is not among them.
   * The repository each works on is cleared: the next owner chooses their own. Each keeps whose it was and up to which
   * row, for its files (`listOwnedChatsHolding`).
   */
  transferOwners(
    orgId: string,
    ids: readonly string[],
    fromUserId: string,
    toUserId: string,
    tx?: Tx,
  ): Promise<string[]>;
  /** Marks the sessions deleted with their erasure asked for at `at` (an earlier request's time stands); how many there were. */
  markDeletedForErasure(
    orgId: string,
    ids: readonly string[],
    at: number,
    tx?: Tx,
  ): Promise<number>;
  /** Every session id of the org, deleted or not, after `after` in id order. */
  listSessionIdsAfter(
    orgId: string,
    after: string | null,
    limit: number,
  ): Promise<string[]>;
  /** Removes up to `limit` of the org's citations (its erasure); how many it removed. */
  deleteOrgCitations(orgId: string, limit: number): Promise<number>;

  // ---- chat lifecycle: revoke at delete, purge after the grace window
  /** Records that the chat's sharees lost access to its files; a no-op on a session that is not deleted. */
  markAccessRevoked(orgId: string, id: string, at: number): Promise<void>;
  /**
   * Deletes a chat the caller asked not to keep (`store: false`), dated at the epoch so the next purge takes it
   * without a grace window. It was never shared, so no access is owed. False when the session is not the user's.
   */
  markEphemeral(orgId: string, id: string, userId: string): Promise<boolean>;
  /**
   * Deleted sessions of every org whose sharees still hold access, by (deletedAt, id) after `after`. A session whose
   * erasure was handed to the agent harness is left to that erasure, unless it was handed over at or before
   * `handedOverBefore` (the erasure stalled).
   */
  listRevocationOwed(
    after: DeletedSessionCursor | null,
    limit: number,
    handedOverBefore?: number,
  ): Promise<DeletedSessionDto[]>;
  /**
   * Deleted sessions of every org deleted at or before `cutoffMs`, by (deletedAt, id) after `after`; a handed-over
   * session as in `listRevocationOwed`.
   */
  listPurgeable(
    cutoffMs: number,
    after: DeletedSessionCursor | null,
    limit: number,
    handedOverBefore?: number,
  ): Promise<DeletedSessionDto[]>;
  /** The chat attachments the session's messages carry, each once. */
  listSessionAttachmentRefs(
    orgId: string,
    id: string,
  ): Promise<SessionAttachmentRef[]>;
  /**
   * Which of `recordIds` a message of the org carries, deleted sessions (unless `liveOnly`) and unmigrated legacy
   * chats included, outside `exceptSessionId` when given. `ownerOf` as in `findAttachmentCarriers`.
   */
  listCarriedAttachments(
    orgId: string,
    recordIds: readonly string[],
    exceptSessionId?: string,
    opts?: { liveOnly?: boolean; ownerOf?: ReadonlyMap<string, string> },
  ): Promise<string[]>;
  /** Deleted sessions of every org that carry no `deletedAt`, by id after `after`. */
  listUndatedDeleted(
    after: string | null,
    limit: number,
  ): Promise<UndatedDeletedSession[]>;
  /** Sets `deletedAt` on each session that is still deleted and undated; how many it set. */
  setDeletedAtIfUndated(
    dates: ReadonlyArray<{ orgId: string; id: string; deletedAt: number }>,
  ): Promise<number>;
  /** Live agent chats of every org that are in a project, by id after `after`. */
  listAgentSessionsInProjects(
    after: string | null,
    limit: number,
  ): Promise<AgentSessionInProject[]>;
  /** The chat as `listAgentSessionsInProjects` lists it, read again: null unless it is still a live agent chat in a project. */
  findAgentSessionInProject(
    orgId: string,
    id: string,
  ): Promise<AgentSessionInProject | null>;
  /**
   * Takes an agent chat out of its project as an unlink does: clears `projectId` and `projectVisibility`, applies
   * `accessUpdate` (the access policy's own placement and access-version change, as a document-store update; a store that
   * keeps none refuses a non-empty one) and moves `rev`. Only while it is still a live agent chat of `orgId` in
   * `projectId`, so running it again writes nothing. True when it wrote.
   */
  moveAgentSessionOutOfProject(
    session: { orgId: string; id: string; projectId: string },
    accessUpdate: Record<string, unknown>,
  ): Promise<boolean>;
  /**
   * The pre-migration copies (MongoDB's `conversations` or `agentconversations`) the chat sessions migration flagged,
   * by id after `after`: the ones whose session exists are deleted unless `dryRun`. Copies without a session are left.
   * PostgreSQL never held them.
   */
  dropMigratedLegacyCopies(
    kind: 'chat' | 'agent',
    after: string | null,
    limit: number,
    dryRun: boolean,
  ): Promise<{
    scanned: number;
    matched: number;
    deleted: number;
    next: string | null;
  }>;
}
