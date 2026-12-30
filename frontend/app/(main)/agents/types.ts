import type { AgentGates } from './agent-gates';
import type { AgentEnvironment } from './agent-environment';
import type {
  Conversation,
  ConversationMessage,
  ConversationPagination,
  ForkChild,
  ForkOrigin,
  ModelInfo,
  ReasoningEffort,
  SharedByInfo,
  SharedWithEntry,
  ConversationsListResponse,
} from '@/chat/types';
import type { ExecutionStatus, RunOutcome } from '@/lib/contracts/harness/generated/ext/pipeshub/enums';

/**
 * GET /api/v1/agents — pagination envelope (`pagination` object).
 */
export interface AgentsListPagination {
  currentPage: number;
  limit: number;
  totalItems: number;
  totalPages: number;
  hasNext: boolean;
  hasPrev: boolean;
}

/**
 * Raw API envelope for GET /api/v1/agents.
 */
export interface AgentsListApiResponse {
  success: boolean;
  agents: AgentListRecord[];
  pagination: AgentsListPagination;
}

/**
 * One row in the `agents` array from GET /api/v1/agents.
 * Several fields are optional because the backend omits them on some records.
 */
export interface AgentListRecord {
  /** Business id (UUID) — use for routes and API paths */
  id: string;
  /** Arango-style document key (matches `id` in practice) */
  _key: string;
  /** Collection-qualified id, e.g. `agentInstances/<uuid>` */
  _id: string;
  name: string;
  /** The agent's @mention handle, where the edition has handles. */
  handle?: string;
  description: string;
  models: string[];
  /** True when `models` is empty; the agent uses the organization's default LLM at chat time. */
  usesOrgDefault?: boolean;
  startMessage: string;
  systemPrompt: string;
  tags: string[];
  isActive: boolean;
  isDeleted: boolean;
  createdAtTimestamp: number;
  updatedAtTimestamp: number;
  /** MongoDB user ID of the agent creator */
  createdBy: string;
  updatedBy?: string;
  /** Omitted on some agents */
  instructions?: string;
  /** Omitted on some agents (e.g. legacy rows) */
  isServiceAccount?: boolean;
  /**
   * The service account this agent searches knowledge as, by `userId`. Absent
   * or null means it searches as its creator, which is how every service agent
   * made before binding existed still behaves.
   */
  serviceAccountUserId?: string | null;
  /** e.g. `INDIVIDUAL` */
  access_type: string;
  /** e.g. `OWNER` */
  user_role: string;
  can_edit: boolean;
  can_delete: boolean;
  can_share: boolean;
  can_view: boolean;
  shareWithOrg: boolean;
}

export interface AgentsListParams {
  page?: number;
  limit?: number;
  search?: string;
  sort?: string;
  order?: 'asc' | 'desc';
}

// ── GET /api/v1/agents/:id (single agent) ─────────────────────────

/**
 * Raw API envelope for GET /api/v1/agents/:agentId.
 * Fields optional where error or legacy payloads omit them.
 */
export interface GetAgentApiResponse {
  status?: string;
  message?: string;
  agent?: AgentDetail;
}

/** LLM model attached to an agent (detail response — not the list `models: string[]`). */
export interface AgentConfiguredModel {
  modelKey: string;
  modelName: string;
  provider: string;
  isReasoning: boolean;
  isMultimodal: boolean;
  isDefault: boolean;
  modelType: string;
  modelFriendlyName: string;
  /** The model's own default effort, when the admin stored one. */
  defaultReasoningEffort?: ReasoningEffort;
  /** An effort the admin typed for the model, in its place. */
  customReasoningEffort?: string;
}

/** A configured model an agent names for a sub-agent role (MA1). */
export interface RoleModelRef {
  modelKey: string;
  modelName: string;
  provider: string;
}

export type RoleModels = Record<string, RoleModelRef>;

/** Tool definition nested under `toolsets[].tools[]`. */
export interface AgentToolDefinition {
  _key: string;
  description: string;
  fullName: string;
  name: string;
  toolsetName: string;
  /** True when the tool's `@tool` has been removed from server code since the agent was last saved. */
  deprecated?: boolean;
}

/** Toolset grouping (connector / app tools) on a single agent. */
export interface AgentToolset {
  _key: string;
  displayName: string;
  /** Optional per-instance label (e.g. sidebar instance name) — distinct from integration `name`. */
  instanceName?: string;
  instanceId: string;
  name: string;
  /** Optional branded icon URL/path from the API (same convention as agent builder). */
  iconPath?: string;
  selectedTools: unknown[] | null;
  tools: AgentToolDefinition[];
  type: string;
}

/** Tool nested under `mcpServers[].tools[]` — the attach-time snapshot, no live schema. */
export interface AgentMcpTool {
  _key?: string;
  name: string;
  fullName: string;
  description?: string;
}

/**
 * Attached MCP server instance on a single agent — mirrors `AgentToolset` but keyed by
 * `instanceId` only (no logical "type" grouping: an agent may attach several distinct
 * instances, never two of the same `typeId`). See `linked_mcp_servers` in
 * `arango_http_provider.py`'s `get_agent`.
 */
export interface AgentMcpServer {
  _key: string;
  name: string;
  displayName?: string;
  typeId?: string | null;
  instanceId: string;
  /** Absent on attachments saved before it existed — those use exactly `tools`. */
  allTools?: boolean;
  tools: AgentMcpTool[];
  /** `false` when the person viewing may not use this server: chat leaves it out, the builder still shows it. */
  usableByViewer?: false;
  /** Why it can't be used here, when the edition says: a short code the edition sets. */
  unusableReason?: string;
}

/**
 * `agent` object from GET /api/v1/agents/:id (success payload).
 * Optional fields are omitted by some API versions or edge records.
 */
export interface AgentDetail {
  models: AgentConfiguredModel[];
  /**
   * True when `models` is empty and the agent falls back to the
   * organization's default LLM at chat time. Derived by the backend from
   * `models.length === 0` — not a separately persisted field.
   */
  usesOrgDefault?: boolean;
  /** Often `""` when unset */
  instructions?: string;
  startMessage: string;
  updatedBy?: string;
  description: string;
  updatedAtTimestamp: number;
  isActive: boolean;
  tags: string[];
  systemPrompt: string;
  createdAtTimestamp: number;
  isDeleted: boolean;
  /** MongoDB user ID of the agent creator */
  createdBy: string;
  name: string;
  id: string;
  isServiceAccount?: boolean;
  serviceAccountUserId?: string | null;
  _key: string;
  _id: string;
  toolsets: AgentToolset[];
  mcpServers?: AgentMcpServer[];
  /** The server couldn't read this agent's MCP servers, so `mcpServers` is empty but not the agent's. */
  mcpServersUnavailable?: boolean;
  /** API toolset operations the agent may call, each `"<toolsetId>:<toolName>"`. */
  apiToolsetTools?: string[];
  knowledge: unknown[];
  /** Skills explicitly assigned to this agent (`AGENT_HAS_SKILL` edges) — see `skills.py`'s `linked_skills`. */
  skills?: AgentSkillReference[];
  /** Optional web-search provider attached to this agent. */
  webSearch?: {
    provider: string;
    providerKey: string;
    providerLabel?: string;
    iconPath?: string;
  } | null;
  shareWithOrg: boolean;
  access_type: string;
  user_role: string;
  can_edit: boolean;
  can_delete: boolean;
  can_share: boolean;
  can_view: boolean;
  /** Agent-level fallback used when a chat request omits its own reasoningEffort. */
  defaultReasoningEffort?: ReasoningEffort | null;
  /** When false, the agent system prompt omits user name/email/org. Defaults to true. */
  sendUserContext?: boolean;
  /** Present when the agent runs on an engine (E4a): its narrowing of the org's engine profile. */
  engineProfile?: Record<string, unknown> | null;
  /** MA1: the model a sub-agent runs on, by role key; `default` is every role without its own. */
  roleModels?: RoleModels;
  /** Sub-agents a run of the agent may start (P6.1); absent: its mode decides. 0: it starts none, and a Deep turn runs as an ordinary one. */
  maxChildren?: number;
  /** G-04/G-05: the agent's own plan approval and checks, held to every run of it ("Safety and checks"). */
  gates?: AgentGates | null;
  /** C20.18: the agent's environment for its coding-engine work ("Environment"). */
  environment?: AgentEnvironment | null;
  /** OWD-14: the agent's published versions; absent when they could not be read. The agent itself is the draft. */
  versioning?: AgentVersioning;
}

// ── Published versions (OWD-14) ─────────────────────────────────

export interface AgentVersioning {
  /** The version chats run. */
  latestVersion: number;
  latestDigest: string;
  /** The saved draft differs from the latest version. */
  unpublishedChanges: boolean;
}

/** `migration`: version 1 of an agent made before versions existed (GA-01). */
export type AgentVersionSource = 'publish' | 'rollback' | 'migration';

export interface AgentVersionSummary {
  agentKey: string;
  version: number;
  digest: string;
  source: AgentVersionSource;
  /** User id; null for the migration's version 1. */
  publishedBy: string | null;
  publishedAtTimestamp: number;
  /** The older version a rollback published again. */
  rolledBackFrom: number | null;
  note: string | null;
}

/** One version with the definition it froze (the agent document's fields, minus its identity). */
export interface AgentVersionDetail extends AgentVersionSummary {
  definition: Record<string, unknown>;
}

/** GET /api/v1/agents/:agentKey/versions — newest first. */
export interface AgentVersionsList extends AgentVersioning {
  versions: AgentVersionSummary[];
}

/** POST …/versions and …/versions/:n/rollback. */
export interface AgentVersionPublished {
  version: AgentVersionSummary;
  /** False when nothing changed and the latest version is answered. */
  created: boolean;
  /** Rollback only: the saved draft had unpublished changes, which the rollback discarded. */
  discardedUnpublishedChanges?: boolean;
}

// ── Builder catalog rows (tool list + KB) ───────────────────────

/** One tool row built from toolsets or merged from saved agent detail. */
export interface AgentToolsListRow {
  tool_id: string;
  app_name: string;
  tool_name: string;
  full_name: string;
  description: string;
  parameters?: unknown[];
}

/** KB collection row for agent builder palette. */
export interface KnowledgeBaseForBuilder {
  id: string;
  name: string;
  connectorId: string;
}

/** Skill row for agent builder palette — subset of `SkillMetadata` (see `workspace/skills/personal/types.ts`). */
export interface SkillForBuilder {
  name: string;
  description: string;
  category: string | null;
  /** `skill.source === 'builtin'` — mirrors `skill-card.tsx`'s check, used to pick the palette row icon. */
  isBuiltin: boolean;
}

/** Skill entry as embedded on `AgentDetail.skills` (GET /agents/:id enrichment). */
export interface AgentSkillReference {
  name: string;
  description?: string;
  category?: string | null;
  subcategory?: string | null;
  version?: string;
  status?: string;
  deprecatedReason?: string | null;
  replacedBy?: string | null;
}

// ── Knowledge Hub App Nodes (for agent builder apps palette) ─────

/** Single node item from GET /api/v1/knowledgeBase/knowledge-hub/nodes */
export interface KnowledgeHubAppNode {
  id: string;
  name: string;
  nodeType: string;
  parentId: string | null;
  origin: string;
  connector: string | null;
  recordType: string | null;
  recordGroupType: string | null;
  indexingStatus: string | null;
  reason: string | null;
  createdAt: number;
  updatedAt: number;
  sizeInBytes: number | null;
  mimeType: string | null;
  extension: string | null;
  webUrl: string | null;
  hasChildren: boolean;
  previewRenderable: boolean | null;
  permission: {
    role: string;
    canEdit: boolean;
    canDelete: boolean;
  } | null;
  sharingStatus: string | null;
  isInternal: boolean;
}

/**
 * Pagination envelope from knowledge-hub nodes API.
 *
 * Keyset paging has no page number to report, so `page`/`totalPages` are
 * optional and only present while the transitional `page` path is used.
 */
export interface KnowledgeHubNodesPagination {
  page?: number;
  limit: number;
  totalItems: number;
  totalPages?: number;
  startIndex?: number;
  endIndex?: number;
  hasNext: boolean;
  hasPrev: boolean;
  nextCursor?: string | null;
  prevCursor?: string | null;
}

/** Full response from GET /api/v1/knowledgeBase/knowledge-hub/nodes */
export interface KnowledgeHubNodesApiResponse {
  success: boolean;
  error: string | null;
  id: string | null;
  currentNode: { id: string; name: string; nodeType: string; subType?: string | null } | null;
  parentNode: { id: string; name: string; nodeType: string; subType?: string | null } | null;
  items: KnowledgeHubAppNode[];
  pagination: KnowledgeHubNodesPagination;
  filters: {
    applied: {
      q: string | null;
      nodeTypes: string[] | null;
      recordTypes: string[] | null;
      origins: string[] | null;
      connectorIds: string[] | null;
      indexingStatus: string[] | null;
      createdAt: unknown;
      updatedAt: unknown;
      size: unknown;
      sortBy: string;
      sortOrder: string;
    };
    available: unknown;
  };
  breadcrumbs: unknown;
  counts: unknown;
  permissions: unknown;
}

// ── Client return shapes (AgentsApi) ─────────────────────────────

/** Normalized result of {@link AgentsApi.getAgents}. */
export interface AgentsListResult {
  agents: AgentListRecord[];
  pagination: AgentsListPagination;
}

/** Normalized result of {@link AgentsApi.getAgent}. */
export interface GetAgentResult {
  agent: AgentDetail | null;
  toolFullNames: string[];
}

/** Normalized result of {@link AgentsApi.getKnowledgeBasesForBuilder}. */
export interface KnowledgeBasesForBuilderResult {
  knowledgeBases: KnowledgeBaseForBuilder[];
  hasNext?: boolean;
  /** How many collections match, when the server says. */
  total?: number | null;
}

/** POST /api/v1/agents/create — response envelope. */
export interface CreateAgentApiResponse {
  agent?: AgentDetail;
}

/**
 * PUT /api/v1/agents/:agentKey — some deployments return only `status` / `message` on success.
 */
export interface UpdateAgentApiResponse {
  agent?: AgentDetail;
  /** `partial_success`: the edit was saved but publishing it failed, so it stays a draft. */
  status?: string;
  message?: string;
  /** The version this save published; null for a draft save or a failed publish. */
  version?: AgentVersionSummary | null;
  /** Set when an admin changed a service account agent's tools: whether that save also confirmed them. */
  toolsConfirmed?: boolean;
}

/** GET /api/v1/knowledgeBase/ — list envelope (builder). */
export interface KnowledgeBaseListApiResponse {
  knowledgeBases?: KnowledgeBaseForBuilder[];
  pagination?: { page?: number; limit?: number; totalCount?: number; totalPages?: number; hasNext?: boolean };
}

// ── Agent-scoped conversations (same routes under /agents/:id) ─

/**
 * Conversation payload embedded in
 * GET /api/v1/agents/:agentId/conversations/:conversationId.
 */
export interface AgentConversationDetailApi {
  id: string;
  title: string;
  initiator: string;
  createdAt?: string;
  isShared: boolean;
  sharedWith: SharedWithEntry[];
  status: string;
  messages: ConversationMessage[];
  modelInfo: ModelInfo;
  forkedFrom?: ForkOrigin;
  forks?: ForkChild[];
  access: { isOwner: boolean; accessLevel: string };
  /** For a chat shared with the caller: who shared it. */
  sharedBy?: SharedByInfo;
  /** The project the conversation belongs to, and whether the project's members may read it. */
  projectId?: string;
  projectVisibility?: 'private' | 'project';
  /** Optional: present when the API returns paginated messages. */
  pagination?: ConversationPagination;
  /** Durable sessions only: the run still in flight, or `null`. */
  activeRunId?: string | null;
}

export interface AgentConversationDetailApiResponse {
  conversation?: AgentConversationDetailApi;
}

/** Normalized result of {@link AgentsApi.fetchAgentConversation}. */
export interface FetchAgentConversationResult {
  conversation: AgentConversationDetailApi;
  messages: ConversationMessage[];
  pagination: ConversationPagination;
}

/** Normalized result of {@link AgentsApi.fetchAgentConversations}. */
export interface AgentConversationsListResult {
  conversations: Conversation[];
  sharedConversations: Conversation[];
  pagination: ConversationsListResponse['pagination'];
}

export type AgentRunStatus = ExecutionStatus;

export interface AgentHarnessObjectRef {
  objectId: string;
  contentHash: string;
  sizeBytes: number;
}

export interface AgentHarnessRun {
  runId: string;
  sessionId: string;
  agentKey?: string;
  /** The published agent version the run ran (OWD-14); absent for the assistant and runs from before versions. */
  agentVersion?: number;
  /** Harness major pinned at admission; a later rollout change never moves the run. */
  harnessMajor: number;
  profile: 'inline' | 'dispatched';
  status: AgentRunStatus;
  outcome: RunOutcome | null;
  revision: number;
  absoluteDeadlineAt: number;
  createdAt: number;
  updatedAt: number;
}

export interface AgentHarnessRunInput {
  query: string;
  recordIds: string[];
  filters: Record<string, unknown>;
  appliedFilters?: Record<string, unknown>;
  attachments: Array<Record<string, unknown>>;
  tools?: string[];
  agentCapabilities?: {
    internalSearch: boolean;
    webSearch: boolean;
    deepSearch?: boolean;
  };
  model: {
    modelKey?: string;
    modelName?: string;
    modelProvider?: string;
    modelFriendlyName?: string;
    reasoningEffort?: string;
    chatMode: string;
  };
  timezone?: string;
  currentTime?: string;
  /** Present only on server-owned run snapshots returned to authorized callers. */
  previousConversations?: Array<Record<string, unknown>>;
}

export interface AgentRunAdmissionInput {
  query: string;
  idempotencyKey: string;
  /** Only add it to the running task; never start a run (409 RUN_NOT_ACTIVE when none runs). */
  steer?: boolean;
  /** Regenerate (UX3): replace the conversation's last answer, asking its question again. */
  regenerate?: { messageId: string };
  deadlineMs?: number;
  recordIds?: string[];
  filters?: Record<string, unknown>;
  appliedFilters?: Record<string, unknown>;
  /** The turn's date bounds, as on a chat request. */
  createdAfter?: string;
  createdBefore?: string;
  modifiedAfter?: string;
  modifiedBefore?: string;
  attachments?: Array<{
    recordId: string;
    recordName?: string;
    mimeType?: string;
    extension?: string;
    virtualRecordId?: string;
    source?: 'upload' | 'paste-text';
  }>;
  tools?: string[];
  agentCapabilities?: {
    internalSearch: boolean;
    webSearch: boolean;
    deepSearch?: boolean;
  };
  modelKey?: string;
  modelName?: string;
  modelProvider?: string;
  modelFriendlyName?: string;
  reasoningEffort?: string;
  chatMode?: string;
  timezone?: string;
  currentTime?: string;
}

export interface AgentRunAdmission {
  sessionId: string;
  userMessageKey: string;
  run: AgentHarnessRun;
  firstEventSeq: number;
  lastEventSeq: number;
  created: boolean;
  /** The message joined the session's running task (steering): `run` is that run. */
  queued?: { messageSeq: number };
  /**
   * Someone else's task is running in this shared conversation: the message
   * waits and becomes the sender's own run (`runId`) when that task ends.
   */
  nextRun?: { id: string; runId: string; position: number };
}

export interface AgentRunControlReceipt {
  commandId: string;
  run: AgentHarnessRun;
  firstEventSeq: number | null;
  lastEventSeq: number | null;
}
