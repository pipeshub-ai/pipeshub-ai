import { Document, Types, Model } from 'mongoose';
import { ConfidenceLevel, ReasoningEffort } from '../constants/constants';
import { ICitation } from '../schema/citation.schema';
import type { PipeshubTurnLabel } from '../../agent-harness/contracts/generated/ext/pipeshub';
import type { RunCommand } from '../../agent-harness/domain/commands';
import type { SourcesGiven } from '../../agent-harness/domain/sources-given';
import type { SourcesRead } from '../../agent-harness/domain/sources-read';
import type { CutShortReason } from '../../agent-harness/contracts/generated/core/enums';
import type { OutcomeView } from '../../agent-harness/projection/outcome-view';
import type {
  CouldNotDoView,
  NotFoundView,
} from '../../agent-harness/projection/timeline';
import type {
  AnswerProvenance,
  LabelHistoryEntry,
} from '../services/conversation/privacy/label.types';
import type {
  AnswerConsent,
  AnswerConsentEntry,
  ShareRequest,
} from '../schema/answer-share.schema';

export interface AiSearchResponse {
  searchResults: ICitation[];
  records: Record<string, unknown>;
}

export interface IFollowUpQuestion {
  question: string;
  confidence: string;
  reasoning?: string;
}

export interface IMessageCitation {
  citationId?: Types.ObjectId;
  relevanceScore?: number;
  excerpt?: string;
  context?: string;
}

export interface IFeedback {
  isHelpful?: boolean;
  ratings?: {
    accuracy?: number;
    relevance?: number;
    completeness?: number;
    clarity?: number;
  };
  categories?: string[];
  comments?: {
    positive?: string;
    negative?: string;
    suggestions?: string;
  };
  citationFeedback?: Array<{
    citationId?: Types.ObjectId;
    isRelevant?: boolean;
    relevanceScore?: number;
    comment?: string;
  }>;
  followUpQuestionsHelpful?: boolean;
  unusedFollowUpQuestions?: string[];
  source?: 'user' | 'system' | 'admin' | 'auto';
  feedbackProvider?: Types.ObjectId;
  /** G-15: the durable run that wrote the answer, and the agent version it ran. */
  runId?: string;
  agentKey?: string;
  agentVersion?: number;
  timestamp?: Date;
  revisions?: Array<{
    updatedFields?: string[];
    previousValues?: Map<string, any>;
    updatedBy?: Types.ObjectId;
    updatedAt?: Number;
  }>;
  metrics?: {
    timeToFeedback?: number;
    userInteractionTime?: number;
    feedbackSessionId?: string;
    userAgent?: string;
    platform?: string;
  };
}

interface IMessageMetadata {
  processingTimeMs?: number;
  modelVersion?: string;
  aiTransactionId?: string;
  reason?: string;
  /** A turn of another member copied into a fork: who said it, for the memory parts registry only. */
  partAuthorId?: string | null;
  /** An answer copied from another chat: whether it ran an action there. */
  ranAction?: 'yes' | 'unknown';
}

// Reference data item for follow-up queries (stores IDs that were in the response)
export interface IReferenceDataItem {
  name?: string; // Display name shown to user
  id?: string; // Technical ID (numeric ID, UUID, etc.)
  type?: string; // Item type (e.g., "project", "issue", "file", "notebook", "page")
  app?: string; // Application name (jira, confluence, sharepoint, slack, drive, gmail, etc.)
  webUrl?: string; // Web URL to open the item in the browser
  /** App-specific fields (e.g. key for Jira, siteId for SharePoint) — extend without schema churn */
  metadata?: Record<string, string>;
  /** In a copy of another person's question: a reference its copier could not open, with no id and no link. */
  redacted?: boolean;
}

/**
 * One node of a turn's stored scope. The display fields are set when the web app sent the
 * selection; a scope an API caller gave only as ids is stored with the id alone, and the web app
 * looks the names up when it shows it. Either shape is accepted back on a later turn.
 */
export interface IAppliedFilterNode {
  id: string;
  name?: string;
  nodeType?: string;
  connector?: string;
  extension?: string;
  mimeType?: string;
  mentioned?: boolean;
  /** For one named with @: whether it is also part of the chat's own selection. Older rows only say so when it is. */
  picked?: boolean;
  /** In a copy of another person's question: a source its copier could not open, with no id. */
  redacted?: boolean;
  /** Only when read back: its asker can't open it now, whether it is there or not. */
  deleted?: boolean;
}

/** The nodes a user selected for a turn, by the filter key each is sent under. */
export interface IAppliedFilters {
  apps?: IAppliedFilterNode[];
  kb?: IAppliedFilterNode[];
  recordGroups?: IAppliedFilterNode[];
  records?: IAppliedFilterNode[];
  recordsExact?: IAppliedFilterNode[];
  /** In a project chat, whether its sources were narrowed when the question was asked; absent elsewhere and on older rows. */
  narrowed?: boolean;
  /** The question was also limited by people or entity filters that are not stored here, so it can't be asked alike again. */
  limitedFurther?: boolean;
  /** Author clauses as the composer showed them; `labels` are the display names the client chose, for replay chips. */
  people?: { roles: string[]; ids: string[]; labels: string[] }[];
  /** The date bounds the turn ran with ("YYYY-MM-DD" or an ISO 8601 datetime with an offset). */
  createdAfter?: string;
  createdBefore?: string;
  modifiedAfter?: string;
  modifiedBefore?: string;
}

export interface IChatAttachmentRef {
  recordId: string;
  recordName?: string;
  mimeType?: string;
  extension?: string;
  virtualRecordId?: string;
  /**
   * Origin of this attachment ('upload' = user-picked file, 'paste-text' =
   * large clipboard text auto-converted to a .txt attachment on the frontend).
   * Matches the frontend's `UploadedFileSource` vocabulary, where a bare
   * 'paste' means a pasted image/file — a different thing entirely.
   * Not populated by the upload endpoint today — reserved for future
   * analytics/UX once the upload pipeline threads this through explicitly.
   */
  source?: 'upload' | 'paste-text';
  /** The upload was erased with another conversation that carried it (QA-15G); set by the server only. */
  removed?: boolean;
}
/** Who put a file on a question, noted where the question itself does not say it (`filesPutBy`). */
export interface FilePutBy {
  recordId: string;
  userId: string;
  /** Nobody noted it when the file was put there: `userId` is the question's writer. */
  assumed?: true;
}
export interface IToolCallItem {
  toolName: string;
  toolResult: any;
}

/**
 * One model-turn's chain-of-thought, as accumulated by the Python
 * `TerminalAnswerStreamer` and attached to `completion_data.reasoning`
 * (see `reasoning_persistence.py` — additive, gated behind
 * `PIPESHUB_PERSIST_REASONING`, absent entirely when disabled).
 */
export interface IReasoningTurn {
  messageId?: string;
  turnIndex?: number;
  content: string;
}

/**
 * One entry in the ordered agent-activity transcript — text, reasoning,
 * a tool call, or a nested sub-agent's own timeline — assembled by the
 * Python `TranscriptCollector` (`protocol/transcript_collector.py`) and
 * attached to `completion_data.parts`. Mirrors that module's `MessagePart`
 * TypedDict byte-for-byte; kept as one loosely-typed interface (not a
 * discriminated union) since Mongoose persists this as `Schema.Types.Mixed`
 * and every field beyond `type` is optional depending on the part kind.
 *
 * Only ever carries a bounded preview of any external tool result, plus a
 * small view of it within a per-reply budget (see that module's docstring) —
 * never the full tool payload.
 */
export interface IMessagePart {
  /** `user_input`: a message the user sent while the run worked, where the run took it (steering). */
  /**
   * `engine_task`: a durable engine run's progress lines (`frames`), for the task card after a reload;
   * `approval`: a call held for a person's approval and what became of it (U3);
   * `mcp_sign_in`: MCP servers to sign in to again, for more permission;
   * `notice`: what the run went without (`code`, `item`, `reason`).
   */
  type:
    | 'text'
    | 'reasoning'
    | 'tool_call'
    | 'sub_agent'
    | 'user_input'
    | 'engine_task'
    | 'approval'
    | 'mcp_sign_in'
    | 'context_compacted'
    | 'notice';
  /** `notice` `mcp_unavailable`: the server's name, why it was not used, and the instance its action opens. */
  code?: string;
  item?: string;
  reason?: string;
  instance?: string;
  content?: string;
  /** `user_input`: the message's number in its run; `consumed: false` if the run never took it. */
  messageSeq?: number;
  consumed?: boolean;
  /** `user_input` of a copy of another person's answer: who added the message. Stored, never in a response. */
  askedBy?: string;
  /** `askedBy` as a reader is given it: whether someone other than the reader added the message. */
  askedByOther?: boolean;
  /**
   * `text` of a failed or stopped run's row: an answer the run gave before a message it then took. The row has no citations, so
   * its asker reads the text only while they can read what the run read (`sourcesRead`).
   */
  keptAnswer?: true;
  /** `user_input`: the files the message named, as the chat request named them. */
  attachments?: IChatAttachmentRef[];
  toolCallId?: string;
  toolName?: string;
  /** Human-readable past-tense label for this tool call, computed server-side (see `Tool.display_name`); falls back to a generic humanized `toolName` on the frontend when absent (e.g. chats persisted before this field existed). */
  displayName?: string;
  args?: string;
  /** Human-readable summary of `args`, computed server-side (see PipesHubToolSummarizer). */
  argsSummary?: string;
  /** A call a person approved on a card, or one that acts outside the chat and ran without a card. */
  approved?: boolean;
  /** How a call that waited for approval was settled (Python `tool_approvals.Outcome.answer`). */
  approvalAnswer?: 'allowed' | 'declined' | 'expired';
  /** Why an allowed call didn't run, which its card says (Python `tool_approvals.Outcome.reason`). */
  approvalReason?: 'access_lost';
  /** `approval` parts: `pending`, `approved`, `denied`, `closed` or `expired`. */
  status?:
    | 'running'
    | 'completed'
    | 'failed'
    | 'blocked'
    | 'awaiting_approval'
    | 'pending'
    | 'approved'
    | 'denied'
    | 'closed'
    | 'expired';
  resultPreview?: string;
  /** A failed call's `ToolErrorCode`: the web app words it; its detail is never on the part (ERR-UX). */
  errorCode?: string;
  /** A failed write or execute whose outcome is definite: nothing was sent. */
  nothingSent?: boolean;
  /** A call waiting for a person's approval: what the approval card shows (Python `tool_approvals.py`). */
  approval?: Record<string, unknown>;
  /** Human-readable summary of the tool result, computed server-side from the full (untruncated) output. */
  resultSummary?: string;
  /** A small table or field list of the result for the tool card (Python `result_view.py`); the UI checks its shape. */
  resultView?: unknown;
  /** `tool_call`: which page, query, pattern or file the step used, and what came of it (harness `tool-step` contract). */
  step?: Record<string, unknown>;
  /** Blob-backed artifact ID for the full tool result (recoverable on follow-up turns). */
  artifactId?: string;
  runId?: string;
  roleName?: string;
  parts?: IMessagePart[];
  /** `sub_agent` of a durable child: its parent run, and why it did not complete. */
  parentRunId?: string;
  errorType?: string;
  /** `approval`: the interaction the decision route takes. */
  interactionId?: string;
  /** `engine_task`: the task (a durable engine run's id) and its progress lines. */
  taskId?: string;
  frames?: Array<Record<string, unknown>>;
  truncated?: boolean;
  /** On an `mcp_sign_in` part: the MCP servers to sign in to again, for more permission (Python `mcp_sign_in.py`). */
  servers?: Array<{
    instanceId: string;
    serverName: string;
    scopes: string[];
    agentKey?: string;
  }>;
  /** On a `context_compacted` part: the reduction the chat's row shows (today's loop saves it, QAFIX4). */
  compacted?: {
    executor: string;
    outcome: 'compacted' | 'nothing_to_compact' | 'unsupported' | 'failed';
    beforeTokens: number | null;
    afterTokens: number | null;
    userMessagesKept: boolean;
  };
}

/** An agent tool the requester could not use: not set up, not signed in, or removed. Holds no credentials. */
export interface IUnavailableTool {
  kind: 'toolset' | 'mcp';
  instanceId: string;
  displayName: string;
  name?: string | null;
  problem: 'not_configured' | 'not_authenticated' | 'not_found';
  authMode?: string | null;
  /** One credential an administrator enters for everyone. */
  sharedCredential: boolean;
  /** The requester can connect it themselves. */
  userCanConnect: boolean;
  /**
   * An action's instance: the organization's, or one person's own (`personal`), which only they can connect.
   * `unknown`: its owner could not be read, so nobody is offered Connect or sent to an admin.
   */
  scope?: 'org' | 'personal' | 'unknown';
  /** The answer called the tool's stub: it needed the tool. A list saved before stubs has none. */
  needed?: boolean;
}

/** One answer of a card reply by id (`answers` on the add-message request): the question's `uuid` and the options picked. */
export interface ICardAnswer {
  questionUuid: string;
  optionIds: string[];
  text?: string;
}

/** A block of choices under an answer: the label to show and the options by id (`recordId` names a record the option stands for). */
export interface IAnswerChoices {
  id: string;
  label: string;
  options: { id: string; recordId?: string }[];
}

export interface IMessage {
  messageType:
    | 'user_query'
    | 'bot_response'
    | 'error'
    | 'feedback'
    | 'system'
    | 'tool_call'
    | 'note';
  content: string;
  contentFormat?: 'MARKDOWN' | 'JSON' | 'HTML';
  /** Set on a `bot_response` persisted from a cancelled/disconnected run. */
  status?: 'stopped';
  citations?: IMessageCitation[];
  confidence?: string;
  /** Only `Capability Card` (an answer produced by an extension instead of the model) is kept; the UI hides the search chrome for it. */
  answerMatchType?: 'Capability Card';
  followUpQuestions?: IFollowUpQuestion[];
  feedback?: IFeedback[];
  metadata?: IMessageMetadata;
  createdAt?: Date;
  updatedAt?: Date;
  modelInfo?: IAIModel;
  appliedFilters?: IAppliedFilters;
  attachments?: IChatAttachmentRef[];
  /** `user_query`: the /command `content` was expanded from (SLASH1); `content` is what was sent, or what was typed (`storedQuestion`). */
  command?: RunCommand;
  /** `user_query` replying to a question card: the options it picked, by id, beside the `User selections:` text. */
  answers?: ICardAnswer[];
  /**
   * Text typed after a card: whether it answered the card (true) or was a request of its own once the card had expired
   * (false), decided when it was stored (`openCardReply`). Absent on any other message, and on one stored before.
   */
  openCardReply?: boolean;
  /** `bot_response`: choices offered under the answer, as ids and a label (never shown to a reader who does not own the chat). */
  answerChoices?: IAnswerChoices;
  // Reference data for follow-up queries (IDs from tool responses)
  referenceData?: IReferenceDataItem[];
  // Tool call data for tool_call messageType
  tools?: IToolCallItem[];
  /** Persisted chain-of-thought for this bot_response turn (opt-in, see IReasoningTurn). */
  reasoning?: IReasoningTurn[];
  /** Ordered agent-activity transcript for this bot_response turn — see IMessagePart. */
  parts?: IMessagePart[];
  /**
   * Who sent this turn when it was not the conversation's owner (SS2): a
   * collaborator's question and the answer their run wrote. Absent: the owner's.
   */
  senderId?: Types.ObjectId | string;
  /** A private copy's stub for another participant's turn (SS3). */
  foreignTurn?: boolean;
  /** Copied from another conversation by a fork: it names none of that conversation's runs (FORKFIX). */
  copied?: boolean;
  /**
   * The run that wrote the row was given what earlier turns' tools returned, which name no record: the reader check
   * hides such an answer from everyone but its asker. Absent on rows written before it was recorded.
   */
  earlierResults?: boolean;
  /**
   * The records the run that wrote the row read through its tools, cited or not (`SourcesRead`): another person reads
   * the answer only when every one is readable to them. Never leaves the server. An empty, complete list is a run that
   * read no record; absent, what it read is not known.
   */
  sourcesRead?: SourcesRead;
  /**
   * What the earlier answers the row's run was given used (`SourcesGiven`): the row may repeat any of it, so it is read
   * only by those who can still open it, its asker included. Never leaves the server, and no list of sources shows it.
   * Absent on rows written before it was recorded.
   */
  sourcesGiven?: SourcesGiven;
  /**
   * A question sent with what its Slack thread says, of which the row keeps the typed words (`storedQuestion`). Read
   * with a row's label only, and never leaves the server. Absent on rows written before it was recorded.
   */
  carriedThread?: true;
  /**
   * The run that wrote the row: the activity panel finds a durable run after a reload (UX5), the row's archived label
   * keeps it, and a file the run wrote names it.
   */
  runId?: string;
  /** With errorCode `mcp_tool_withdrawn`: the servers' labels the web app's words name (WP-84). */
  errorServers?: string[];
  /** With errorCode `operator_stopped`: the operator control's scope and reason, which the web app words (ADR-OPS-01 D5). */
  errorStop?: { scope: string; reason: string };
  /** An answer a limit cut short: `budget`, `turns` or `time` (BUDGETEND); the web app shows a notice. */
  truncatedBy?: CutShortReason;
  /** With `truncatedBy` `budget`: which shared budget ran out (C9.06), opaque here; absent: the run's own. */
  budgetScope?: string;
  /** WP-89: the run's settled outcome; the content is then only the model's prose (see `OutcomeView`). */
  runOutcome?: OutcomeView;
  /** ANSWER-CONTRACT-FU-2: the subject was not found; the web app words it, the content starts with its `line`. */
  notFound?: NotFoundView;
  /** R32REPO-FU-1: what the run tried and could not do; the web app words it, the content starts with its `line`. */
  limits?: CouldNotDoView;
  /** The answer used a deleted record and was removed whole (`rowWithoutRecords`): the web app words it. */
  sourceRemoved?: true;
  /**
   * A durable run's answer: the turn's confidentiality label (P2.5a). Never
   * read unless selected by name (it names sources a reader may not see).
   */
  label?: PipeshubTurnLabel;
  /** Memory v2: the answer drew on nothing and may be served as the assistant's words (`markAnswerServable`). */
  memoryServable?: unknown;
  /** Tools the agent had but the requester could not use on this turn; the answer ran without them. */
  unavailableTools?: IUnavailableTool[];
  /**
   * `error`: the failure's code. The web app words it in the reader's language (ERR-UX); a refusal only an admin can
   * lift carries its own code, so a reader of the stored row knows trying again cannot help.
   */
  errorCode?: string;
  /** With errorCode: the provider's own reason, which the web app shows beside its words for the code. */
  errorDetail?: string;
  /** `user_query`; absent on legacy rows (author = session owner). */
  authorUserId?: Types.ObjectId | string;
  /** `bot_response` / `error` / `tool_call`: the user whose turn produced the row. */
  requestedBy?: Types.ObjectId | string;
  /** The `user_query` `_id` this row answers, same session. */
  inReplyTo?: Types.ObjectId | string;
  /** `bot_response` / `error`: the version of the stored content, new on every write of it; absent on older rows. */
  labelVer?: string;
  /** `bot_response` / `error`: what the model calls behind the answer were given. Never returned in a response. */
  provenance?: AnswerProvenance;
  /** The labels of earlier versions of this row, newest last. Never returned in a response. */
  labelHistory?: LabelHistoryEntry[];
  /** A `bot_response` only: the asker shared this version in place. */
  consent?: AnswerConsent;
  /** A `bot_response` with a share with people only; never selected by default, never returned. */
  consentTo?: AnswerConsentEntry[];
  /** A `bot_response` only: members' asks to see it; never selected by default, never returned. */
  shareRequests?: ShareRequest[];
  /**
   * The agents whose own work the row's turn is built on: only people who can use every one of them read the row, and
   * its author or asker. An edition writes it; absent, the row is judged as any other.
   */
  agentUsersOnly?: string[];
}

export interface IConversation {
  userId: Types.ObjectId;
  orgId: Types.ObjectId;
  title?: string;
  initiator: Types.ObjectId;
  messages: IMessageDocument[];
  isShared?: boolean;
  shareLink?: string;
  sharedWith?: IChatSessionShareRow[];
  isDeleted?: boolean;
  deletedBy?: Types.ObjectId;
  isArchived?: boolean;
  archivedBy?: Types.ObjectId;
  lastActivityAt?: Number;
  tags?: Types.ObjectId[];
  conversationSource:
    | 'enterprise_search'
    | 'records'
    | 'connectors'
    | 'internet_search'
    | 'personal_kb_search'
    | 'agent';
  conversationSourceRecordId?: Types.ObjectId;
  conversationSourceConnectorIds?: Types.ObjectId[];
  conversationSourceRecordType?: string;
  createdAt?: Date;
  updatedAt?: Date;
  /** Phase 2 migration bookkeeping — see chat_sessions.migration.ts. Legacy schema/model only. */
  isMigrated?: boolean;
  failReason?: String;
  status?: String;
  // Model information used for this conversation
  modelInfo?: IAIModel;
  // Errors array to track errors during conversation
  conversationErrors?: Array<{
    message: string;
    errorType?: string;
    timestamp?: Date;
    messageId?: Types.ObjectId;
    stack?: string;
    metadata?: Map<string, any>;
    /** Who asked the failed run; absent on failures saved before it was recorded. */
    requestedBy?: Types.ObjectId;
  }>;
  // Additional metadata for useful information
  metadata?: Map<string, any>;
}

export interface IAgentConversation extends IConversation {
  agentKey: string;
  compactedSummary?: string;
  compactedAtTurnIndex?: number;
  compactedAtTimestamp?: number;
}

export interface IMessageDocument extends Document, IMessage {
  // Document methods are inherited
}

export interface IConversationDocument extends Document, IConversation {
  // Document methods are inherited
}

export interface IConversationModel extends Model<IConversationDocument> {
  // Static methods go here
}

/**
 * A single row in the `chatSessions` collection — the Phase 1 replacement
 * for the separate `conversations` and `agentConversations` collections.
 * `sessionType` is the discriminator ('chat' | 'agent'); the agent-only
 * fields below are undefined on plain chat sessions. `messages` moved out
 * entirely — see IChatSessionMessage — so this interface intentionally does
 * NOT extend IConversation (which still declares `messages` as required,
 * for the legacy schema/model kept around for the kb-filters migration).
 *
 * `conversationSource` here is deliberately narrower than IConversation's
 * (which conflates a semantic "how was this conversation started" enum with
 * the agent.conversation.schema.ts override `enum: ['agent_chat']`) — this
 * type only ever needs the latter, written on agent sessions.
 */
/**
 * One `chatSessions.sharedWith[]` entry. Rows written by `/share` are `{userId, accessLevel}`
 * only (no `principalType`): readers must infer a user principal from `userId`.
 */
export interface IChatSessionShareRow {
  principalType?: 'user' | 'team';
  /** Present iff the principal is a user. */
  userId?: Types.ObjectId;
  /** Graph team id (UUID or `all_<orgId>`), present iff the principal is a team. */
  teamId?: string;
  accessLevel: 'read' | 'write';
  addedBy?: Types.ObjectId;
  addedAt?: Date;
  updatedAt?: Date;
}

export interface IChatSession {
  userId: Types.ObjectId;
  orgId: Types.ObjectId;
  title?: string;
  initiator: Types.ObjectId;
  isShared?: boolean;
  shareLink?: string;
  sharedWith?: Array<{
    userId: Types.ObjectId;
    accessLevel: 'read' | 'write';
  }>;
  isDeleted?: boolean;
  deletedBy?: Types.ObjectId;
  deletedAt?: number;
  accessRevokedAt?: number;
  /** When a delete of this release asked for erasure (E7B); absent on deletions from before it. */
  erasureRequestedAt?: number;
  /** ADR-UI-01 D2: when each person last opened the session, by user id (ms); never selected with the session. */
  harnessSeen?: Record<string, number>;
  isArchived?: boolean;
  archivedBy?: Types.ObjectId;
  lastActivityAt?: Number;
  /** Owner's pin. `true` when pinned, absent otherwise (never stored as `false`). */
  isPinned?: boolean;
  /** Hidden from history. Default false; old rows without the field read as false. */
  isTemporary?: boolean;
  memoryOn?: boolean;
  /** Bumped by a copy of this conversation in its transaction (MongoDB); nothing reads it. */
  copyFence?: number;
  expiresAt?: Date;
  activeRunId?: string;
  tags?: Types.ObjectId[];
  createdAt?: Date;
  updatedAt?: Date;
  failReason?: String;
  /** Who asked the run that left the session `Failed`. */
  failedRunBy?: Types.ObjectId | string;
  status?: String;
  modelInfo?: IAIModel;
  conversationErrors?: Array<{
    message: string;
    errorType?: string;
    timestamp?: Date;
    messageId?: Types.ObjectId | StoredId;
    stack?: string;
    metadata?: Map<string, any>;
    /** Who asked the failed run; absent on failures saved before it was recorded. */
    requestedBy?: Types.ObjectId | string;
  }>;
  metadata?: Map<string, any>;

  /** Discriminator. Internal (`select: false` in the schema) — never returned in a response. */
  sessionType: 'chat' | 'agent';
  /** Seq allocation counter. Internal (`select: false` in the schema) — never returned in a response. */
  nextSeq?: number;
  /** Execution implementation pinned when the first run is admitted. Internal only. */
  harnessVersion?: 'legacy' | 'durable-v1';
  /** What the durable harness has accounted for of the messages (P1b T3). Internal only. */
  harnessLedger?: { seq: number; digest: string; diverged?: boolean };
  /** This chat's coding engine (SLASH3 `/engine`): a kind or `none`. Internal only. */
  codingEngine?: string;
  /** The engine version (`kind@version`) the chat's engine turns run on (C14.01). Internal only. */
  codingEnginePin?: string;
  /** GIT-FLOW (WP-26): the repository the chat's engine works on. */
  repository?: { url: string; baseRef?: string; toolsetInstanceId: string };
  /** Bumped on every visible change. Absent on legacy rows. */
  rev?: number;

  // ---- Agent-only fields, present only when sessionType === 'agent' ----
  agentKey?: string;
  conversationSource?: 'agent_chat';
  compactedSummary?: string;
  compactedAtTurnIndex?: number;
  compactedAtTimestamp?: number;

  // ---- Project linking (optional on both chat and agent sessions) ----
  /** Reference to `projects` collection — see modules/projects/types/project.interfaces.ts. */
  projectId?: Types.ObjectId;
  /** Per-conversation override of the project's default chat-sharing visibility. */
  projectVisibility?: 'private' | 'project';
  /** When it last became visible to its project; cleared when it is not. */
  projectVisibleAt?: Date;
  /** Compare models: set on a hidden branch, the chat it branched from. */
  compareOf?: Types.ObjectId;
  /** Compare models: the parent's `user_query` the branch re-asks. */
  compareFromMessageId?: Types.ObjectId;
}

export interface IChatSessionDocument extends Document, IChatSession {
  // Document methods are inherited
}

/** An id as a stored row carries it: a string, or an ObjectId on a MongoDB document. */
export type StoredId = { toString(): string } | string;

/**
 * A session as a turn holds it: a row read from either document store, its ids as that store gives them, which the
 * turn changes in memory before its terminal write. Never written back whole: no `save()` or `toObject()`.
 */
export type TurnSession = Omit<
  IChatSession,
  | 'userId'
  | 'orgId'
  | 'initiator'
  | 'sharedWith'
  | 'deletedBy'
  | 'archivedBy'
  | 'projectId'
  | 'compareOf'
  | 'compareFromMessageId'
> & {
  _id: StoredId;
  userId: StoredId;
  orgId: StoredId;
  initiator: StoredId;
  sharedWith?: Array<{ userId: StoredId; accessLevel: 'read' | 'write' }>;
  deletedBy?: StoredId;
  archivedBy?: StoredId;
  projectId?: StoredId;
  compareOf?: StoredId;
  compareFromMessageId?: StoredId;
};

/**
 * A single row in the `chatSessionMessages` collection — the unwound,
 * separately-stored `messages[]` entry that used to live embedded inside a
 * conversation/agentConversation document. `IMessage` remains the shared,
 * response-facing shape (see buildConversationResponse / attachMessages);
 * this adds only the internal addressing fields, all stripped before a
 * message reaches a response.
 */
export interface IChatSessionMessage extends IMessage {
  /** Internal addressing field — never returned in a response. */
  sessionId: Types.ObjectId;
  /** Internal addressing field — never returned in a response. */
  orgId: Types.ObjectId;
  /** Internal sort key — never returned in a response; gaps are legal. */
  seq: number;
  /** The session `rev` the row was last written at; absent on rows older than stamping. */
  changeRev?: number;
  /** Moves on every write of the row's text; absent on a row never rewritten. Not selected by default. */
  contentRev?: number;
  /** Who put files on the question when that is not its writer. Not selected by default. */
  filesPutBy?: FilePutBy[];
  /** Set on a removed row, which stays only as an emptied marker. */
  removedAt?: Date;
  removedBy?: Types.ObjectId;
}

export interface IChatSessionMessageDocument
  extends Document, IChatSessionMessage {
  // Document methods are inherited
}

export interface AIServiceResponse<T> {
  statusCode: number;
  data?: T;
  msg?: string;
  // Only the response headers a caller passes on, such as `retry-after`.
  headers?: Record<string, string>;
}

export type AnswerMatchType =
  'Exact Match' | 'Partial Match' | 'No Match' | 'Capability Card' | 'Error';

export interface IAIResponse {
  answer: string;
  /** What today's loop's turn read (FG2), P2.5a's label; recorded on the answer, absent is unknown. */
  label?: unknown;
  citations: ICitation[];
  confidence?: ConfidenceLevel;
  /** Set by Python's `AnswerFinalizer` cancelled branch (Phase 3) — `RUN_FINISHED`/
   * `complete` payload for a cooperatively-stopped run carries the partial answer.
   * `waiting_input` is an ask_user_question pause: empty answer is expected. */
  status?: 'stopped' | 'waiting_input';
  reason: string;
  answerMatchType: AnswerMatchType;
  documentIndexes: string[];
  followUpQuestions?: IFollowUpQuestion[];
  feedback?: IFeedback[];
  metadata?: {
    processingTimeMs?: number;
    modelVersion?: string;
    aiTransactionId?: string;
    reason?: string;
  };
  modelInfo?: IAIModel;
  /** Set when a search of the run was answered with less than the full search (see `searchDegradedMeta`). */
  searchDegraded?: boolean;
  /** Codes for connectors the search reached that are syncing or updating permissions; the client words them. */
  accessNotices?: {
    code: string;
    connectorId?: string;
    connectorName?: string;
    firstSync?: boolean;
  }[];
  // Reference data for follow-up queries (IDs from tool responses)
  referenceData?: IReferenceDataItem[];
  /** Present only when `PIPESHUB_PERSIST_REASONING=true` on the Python side. */
  reasoning?: IReasoningTurn[];
  /** Ordered agent-activity transcript (`agui` protocol only) — see IMessagePart. */
  parts?: IMessagePart[];
  /** Set by Python `classify_error` on a graceful failure answer (`auth_error`, …). */
  errorCode?: string;
  /** With `errorCode`: the provider's own reason (`Incorrect API key provided`), cleaned by Python's `error_detail`. */
  errorDetail?: string;
  /** Set when a limit cut the run's work short and it answered from what it had gathered (BUDGETEND). */
  truncatedBy?: string;
  /** With `truncatedBy` `budget`: which shared budget ran out (C9.06, WP-51), opaque here. */
  budgetScope?: string;
  /** Choices offered under the answer by the AI service (ids and a label; checked before they are saved). */
  answerChoices?: IAnswerChoices;
  /** WP-89: a durable run's settled outcome, worded by the web app; the answer is then only the prose. */
  runOutcome?: OutcomeView;
  /** ANSWER-CONTRACT-FU-2: a durable run's not-found fact, worded by the web app. */
  notFound?: NotFoundView;
  /** R32REPO-FU-1: a durable run's "could not do" fact, worded by the web app. */
  limits?: CouldNotDoView;
  /** Tools the run left out because the requester has not connected them (AI backend `UnavailableTool`). */
  unavailableTools?: IUnavailableTool[];
  /** Non-streaming routes only: the run's custom events the chat extension asked to keep. Never stored. */
  events?: unknown[];
  /** The answer's label as the AI backend built it; read only through `answerLabelFrom`, never returned. */
  provenance?: unknown;
  /** The records the turn's tools read, cited or not (`SourcesRead`); checked before it is stored. */
  sourcesRead?: unknown;
}

export interface IAIModel {
  modelKey: string;
  modelName: string;
  modelProvider: string;
  chatMode: string;
  modelFriendlyName?: string;
  /** Forwarded to the Python LLM factory. */
  reasoningEffort?: ReasoningEffort;
  /** On an answer, a short note the AI service added about the model that answered. */
  modelNote?: string;
}
