import { create, useStore, type StateCreator, type StoreApi } from 'zustand';
import { debugLog } from './debug-logger';
import {
  forgetUnreadConversation,
  loadUnreadConversationIds,
  rememberUnreadConversation,
} from '@/lib/storage/chat-unread';
import { getCurrentUserId } from './utils/current-user-id';
import { keepShownRows } from './utils/keep-shown-rows';
import { orderPinnedFirst, withPinned } from './utils/pinned-conversations';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { onSessionEnd } from '@/lib/api/session-cache';
import { currentOpenSeq } from './chat-open';
import {
  getConversationLastActivityMs,
} from '@/lib/utils/conversation-activity';
import {
  ChatKnowledgeFilters,
  CollectionMeta,
  Conversation,
  ChatMode,
  QueryMode,
  AgentStrategy,
  ChatSettings,
  ConversationsListResponse,
  ChatSlot,
  MAX_SLOTS,
  SearchResultItem,
  type ModelInfo,
  type PendingAskUserQuestion,
  type RegenAnswers,
  type AgentCapabilities,
  DEFAULT_AGENT_CAPABILITIES,
  modelEffort,
} from './types';
import type { RecordDetailsResponse } from '@/knowledge-base/types';
import type { PreviewCitation } from '@/app/components/file-preview/types';
import type { RecordRangeSource } from '@/lib/record-content/pdf-range-transport';
import type { AgentSidebarRowMenuAccess } from './sidebar/agent-sidebar-row-access';
import { isHiddenSource, type ProjectSummary } from './project-types';
import { BELOW_APP_KEYS, openSources } from './utils/tree-selection';
import type { ProjectConversationSection } from './project-api';
import type { AgentGates } from '@/app/(main)/agents/agent-gates';
import type { AgentChatUnusableMcpServer } from '@/app/(main)/agents/api';
import { chatExtension } from '@/config';
import { useCompareStore } from './compare/compare-store';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { selectReasoningEffortChoiceEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

// ── localStorage helpers for agent capabilities ──────────────────────

const LS_AGENT_CAPS_KEY = 'pipeshub-agent-capabilities';

function lsGetAgentCapabilities(agentId?: string): AgentCapabilities {
  if (typeof window === 'undefined') return { ...DEFAULT_AGENT_CAPABILITIES };
  try {
    const key = agentId ? `${LS_AGENT_CAPS_KEY}:${agentId}` : LS_AGENT_CAPS_KEY;
    const raw = localStorage.getItem(key);
    if (!raw) return { ...DEFAULT_AGENT_CAPABILITIES };
    const parsed = JSON.parse(raw) as Partial<AgentCapabilities>;
    // Only the known keys: a deep research choice saved before its toggle was removed must not be sent.
    return {
      internalSearch: typeof parsed.internalSearch === 'boolean' ? parsed.internalSearch : true,
      webSearch: typeof parsed.webSearch === 'boolean' ? parsed.webSearch : true,
      // Saved before the Actions switch existed: absent, so on.
      ...(typeof parsed.actions === 'boolean' ? { actions: parsed.actions } : {}),
    };
  } catch {
    return { ...DEFAULT_AGENT_CAPABILITIES };
  }
}

/**
 * Key under which a project chat keeps its own "+" menu capabilities, beside
 * the per-agent ones. Project chats used to send the global setting, so
 * turning Internal search off anywhere stopped them reading the project's files.
 */
export function projectCapabilitiesKey(projectId: string): string {
  return `project:${projectId}`;
}

/**
 * The actions left on for an assistant question: the project's own pick in a project chat, else the assistant's.
 * `null` is all of them and `[]` none. A pick counts only for the project it was made in; until that project is
 * known, nothing was taken off.
 */
export function assistantStreamTools(
  state: Pick<
    ChatState,
    'projectScope' | 'projectKnowledgeScopeRestoredFor' | 'projectStreamTools' | 'universalAgentStreamTools'
  >,
  projectId: string | null,
): string[] | null {
  if (!projectId) return state.universalAgentStreamTools;
  const pickedIn = state.projectScope?.projectId ?? state.projectKnowledgeScopeRestoredFor;
  return pickedIn === projectId ? state.projectStreamTools : null;
}

function lsSetAgentCapabilities(caps: AgentCapabilities, agentId?: string): void {
  if (typeof window === 'undefined') return;
  try {
    const key = agentId ? `${LS_AGENT_CAPS_KEY}:${agentId}` : LS_AGENT_CAPS_KEY;
    localStorage.setItem(key, JSON.stringify(caps));
  } catch {
    // Storage unavailable — silently ignore
  }
}

const LS_NEW_HARNESS_KEY = 'pipeshub-new-agent-harness';

/** The "New agent harness" switch (CTL-7): on unless this browser remembers it off; on when storage is unavailable. */
export function lsGetNewHarness(): boolean {
  if (typeof window === 'undefined') return true;
  try {
    return localStorage.getItem(LS_NEW_HARNESS_KEY) !== 'false';
  } catch {
    return true;
  }
}

function lsSetNewHarness(enabled: boolean): void {
  if (typeof window === 'undefined') return;
  try {
    if (enabled) localStorage.removeItem(LS_NEW_HARNESS_KEY);
    else localStorage.setItem(LS_NEW_HARNESS_KEY, 'false');
  } catch {
    // Storage unavailable: the switch holds for this page only.
  }
}

/** Row shape for the Actions / MCP tabs of the scoped resources panel (agent or project). */
export interface ScopedToolGroupRow {
  label: string;
  fullNames: string[];
  toolDescriptions?: Record<string, string>;
  /** Display name per `fullNames` entry, where the full name doesn't read as one (MCP). */
  toolLabels?: Record<string, string>;
  /** What a tool does to data, per `fullNames` entry, where it is known. */
  toolKinds?: Record<string, 'read' | 'write' | 'destructive'>;
  toolsetSlug: string;
  instanceId?: string;
  iconPath?: string;
  /** An MCP server's catalog type, which picks its logo. */
  typeId?: string;
}

/**
 * A connector row of a saved agent's or a project's sources. `nodeType` is set
 * on a record group, folder or record the source is limited to.
 */
export interface ScopedConnectorRow {
  id: string;
  label: string;
  connectorKind: string;
  nodeType?: string;
  /** For a node a source is limited to: the connector it belongs to. */
  source?: ScopedRowSource;
  /** A project source the server says the person can't open; its label is empty. */
  unavailable?: boolean;
}

/** The connector or collection a limited row belongs to; the panel lists such rows under it. */
export interface ScopedRowSource {
  id: string;
  /** Empty when only the connector type is known (a project's scope). */
  label: string;
  kind: string;
}

/** A collection row of a saved agent's or a project's sources; see `ScopedConnectorRow`. */
export interface ScopedCollectionRow {
  id: string;
  name: string;
  sourceType?: string;
  nodeType?: string;
  source?: ScopedRowSource;
  /** A project source the server says the person can't open; its name is empty. */
  unavailable?: boolean;
}

/** Composer allow-list derived from a project's settings (see `useProjectScopeHydration`). */
/** A coding engine chosen with `/engine` before a chat's first message (CMDUI2). */
export interface PendingCodingEngine {
  /** The agent whose new chat it was chosen in; null for the assistant. */
  agentId: string | null;
  /** An engine kind or `none`. */
  engine: string;
}

export interface ProjectChatScope {
  projectId: string;
  connectors: ScopedConnectorRow[];
  knowledgeCollectionRows: ScopedCollectionRow[];
  knowledgeDefaults: ChatKnowledgeFilters;
  /** The project's hidden Collection for uploads; the server always searches it. */
  linkedKnowledgeBaseId?: string | null;
  toolGroups: ScopedToolGroupRow[];
  mcpGroups: ScopedToolGroupRow[];
  /** Every selectable tool key (`instanceId:fullName`), across toolsets and MCP. */
  toolCatalogFullNames: string[];
}

/**
 * File preview state for citation preview in chat.
 */
export interface ChatPreviewFile {
  id: string;
  name: string;
  url: string;
  /**
   * Raw Blob for the streamed file. Populated only for renderers that are
   * better fed the binary data directly (DOCX via `docx-preview`) — avoids
   * the extra `URL.createObjectURL` + re-`fetch` roundtrip that was causing
   * the DOCX preview pane to stay blank.
   */
  blob?: Blob;
  type: string;
  /** The original file's type when `type` is a conversion of it (a PPTX previewed as PDF): the header badge shows this. */
  sourceType?: string;
  size?: number;
  isLoading?: boolean;
  error?: string;
  recordDetails?: RecordDetailsResponse;
  /** Initial page to navigate to (from citation pageNum) */
  initialPage?: number;
  /** Bounding box for highlighting the cited region (normalized 0-1 coordinates) */
  highlightBox?: Array<{ x: number; y: number }>;
  /** Citations for the previewed record (used by the CitationsPanel) */
  citations?: PreviewCitation[];
  /**
   * Citation id the user actually clicked (from citation.citationId).
   * Used to seed the CitationsPanel so clicking `[2]` highlights citation [2],
   * not the first citation on the target page.
   */
  initialCitationId?: string;
  /** Which stream the content came from: the original file or its PDF conversion. */
  variant?: 'original' | 'pdf';
  /** Increments on every jump within the shown record, so the same citation twice re-scrolls. */
  jumpSeq?: number;
  /** Hold on the cached content behind `url`/`blob`; released when the preview is replaced or closed. */
  lease?: { release(): void };
  /** A large PDF read by byte ranges (`url` is empty); `lease` destroys it. */
  rangeSource?: RecordRangeSource;
  /**
   * External URL for the record (e.g. Jira ticket, Confluence page).
   * Used by UnknownPreview to open the source in a new browser tab.
   */
  webUrl?: string;
  /**
   * Whether a downloadable file is available for this record.
   * When false, the "Download File" button is hidden in UnknownPreview.
   */
  previewRenderable?: boolean;
  /**
   * Hide the "File Details" tab in the preview shell. Set for previews that
   * don't correspond to a KB record (e.g. chat-generated artifacts).
   */
  hideFileDetails?: boolean;
  /**
   * Show a "Download" button in the preview header. Enabled for previews
   * (e.g. chat attachments / artifacts) where the user is expected to be
   * able to save the file locally.
   */
  showDownload?: boolean;
  /** Downloads the stored file; without it the header button saves the previewed bytes, which may be a conversion. */
  onDownload?: () => void;
  /**
   * Artifact registry version currently loaded into `url`/`blob`. Undefined
   * for previews that aren't version-tracked artifacts (citations, plain KB
   * records) — the version switcher only renders when this is set.
   */
  version?: number;
  /**
   * Highest version known to exist for this artifact (see `MessageList`'s
   * `latestArtifactVersions`). Drives the version-switcher dropdown's range;
   * equal to `version` when this IS the latest (no older versions to jump
   * back to, so the switcher stays non-interactive).
   */
  latestVersion?: number;
  /**
   * Re-fetches this artifact at `version` and replaces `url`/`blob`/`version`
   * in place via `setPreviewFile`. Bound by the caller (`chat-response.tsx`)
   * to whatever record/stream logic produced this preview in the first
   * place — the preview shell itself has no knowledge of artifacts.
   */
  onVersionChange?: (version: number) => void | Promise<void>;
  /**
   * True while `onVersionChange` is in flight. Kept separate from `isLoading`
   * so the previously-loaded content stays visible (and the switcher shows a
   * small spinner) instead of the whole panel flashing to a loading skeleton
   * on every version switch.
   */
  isSwitchingVersion?: boolean;
}

interface ConversationsPage {
  conversations: Conversation[];
  pagination: ConversationsListResponse['pagination'];
}

export interface SidebarConversationLists {
  owned: ConversationsPage;
  shared: ConversationsPage;
  excludeProjectChats: boolean;
}

/**
 * Temporary sidebar entry created when a new chat stream begins.
 *
 * Lifecycle:
 * 1. User sends message → addPendingConversation() creates entry with
 *    isGenerating=true, a timestamp ID, and title=null.
 * 2. Sidebar renders a shimmering "Generating Title…" until the SSE `connected`
 *    event includes `title` (same string persisted on the new conversation row),
 *    then shows that title with a spinner.
 * 3. SSE `complete` arrives → resolvePendingConversation() merges backend fields.
 *    If titles are refined async server-side later, list refresh / complete still wins.
 * 4. The conversation is prepended to the `conversations` array (Your Chats),
 *    and `pendingConversation` is cleared.
 *
 * NOTE: The pending item is ALWAYS pushed into "Your Chats" (time-grouped).
 * TODO: Handle Shared Chats — if the backend returns isShared=true on
 *       the complete event, we may need to move it to sharedConversations.
 */
export interface PendingConversation {
  /** The slotId that owns this pending entry — used for sidebar click-to-switch */
  slotId: string;
  /** Filled when SSE `connected` includes `title`, otherwise stays null until resolution completes */
  title: string | null;
  /** True while the stream that owns this pending row is still open */
  isGenerating: boolean;
  /** Epoch ms — used for time-group bucketing (always "Today") */
  createdAt: number;
}

/**
 * Pending sidebar rows for main chat vs agent chat — single place for agent isolation + dedup.
 */
export function selectPendingForSidebar(
  pendingBySlotId: Record<string, PendingConversation>,
  slots: Record<string, ChatSlot>,
  resolvedConvIds: ReadonlySet<string>,
  scope: 'global' | { agentId: string } | { projectId: string },
): PendingConversation[] {
  return Object.values(pendingBySlotId).filter((p) => {
    if (!p.isGenerating) return false;
    const slot = slots[p.slotId];
    if (!slot) return false;
    if (scope === 'global') {
      // Project-linked new chats surface in the project's own sidebar, not
      // the main "Your Chats" list.
      if (slot.threadAgentId || slot.projectId) return false;
    } else if ('agentId' in scope) {
      if (slot.threadAgentId !== scope.agentId) return false;
    } else if (slot.projectId !== scope.projectId) {
      return false;
    }
    if (slot.convId && resolvedConvIds.has(slot.convId)) return false;
    return true;
  });
}

/** True if any slot for this conversation is actively streaming in the given sidebar scope. */
export function isConversationStreamingInScope(
  slots: Record<string, ChatSlot>,
  conversationId: string,
  scopeAgentId: string | null,
): boolean {
  for (const slot of Object.values(slots)) {
    if (!slot.isStreaming || slot.convId !== conversationId) continue;
    if (scopeAgentId === null) {
      if (!slot.threadAgentId) return true;
    } else if (slot.threadAgentId === scopeAgentId) {
      return true;
    }
  }
  return false;
}

// ── Helper: create a default empty slot ─────────────────────────────

/** A chat started here is in the project it was started in (an agent's chat is started in none), until a move. */
function startedInProject(slot: ChatSlot): string | null {
  if (slot.conversationProjectId !== undefined) return slot.conversationProjectId;
  return slot.projectId ?? null;
}

type SlotPlace = Pick<Partial<ChatSlot>, 'convId' | 'projectId' | 'conversationProjectId'>;

/** The chat is known to be in no project, whatever the page still holds of one it was in. */
export function inNoProject(slot: SlotPlace | null | undefined): boolean {
  return Boolean(slot?.convId && !slot.projectId && slot.conversationProjectId === null);
}

/** The project a chat asks in: its own, else the one the page has loaded, unless the chat is known to be in none. */
export function projectOfChat(
  state: { projectScope: Pick<ProjectChatScope, 'projectId'> | null },
  slot: SlotPlace | null | undefined,
): string | null {
  return slot?.projectId ?? (inNoProject(slot) ? null : state.projectScope?.projectId ?? null);
}

/**
 * The project whose saved switches a chat uses: `projectOfChat`, else, before a chat has a slot or while where it is
 * could not be read, the one the address names. For the switches only: an address can name any project.
 */
function projectOfSwitches(
  state: { projectScope: Pick<ProjectChatScope, 'projectId'> | null; addressProjectId: string | null },
  slot: SlotPlace | null | undefined,
): string | null {
  const unknown = !slot || Boolean(slot.convId && slot.conversationProjectId === undefined);
  return projectOfChat(state, slot) ?? (unknown ? state.addressProjectId : null);
}

type SwitchesState = Parameters<typeof projectOfSwitches>[0];

/** What a chat's switches are saved under: its agent, else its project; null for the general ones. */
export function chatSwitchesKey(state: SwitchesState, slot: SlotPlace | null | undefined, agentId?: string | null): string | null {
  if (agentId) return agentId;
  const projectId = projectOfSwitches(state, slot);
  return projectId ? projectCapabilitiesKey(projectId) : null;
}

/**
 * A chat's Internal search, Web search and Actions switches. The message box shows these and every question,
 * Regenerate and edit carries them, so what is shown is what is sent. Read from storage while the page has not yet: a
 * question can be sent before the project's details have loaded.
 */
export function chatSwitches(
  state: SwitchesState & {
    scopedAgentCapabilities: Record<string, AgentCapabilities>;
    settings: Pick<ChatSettings, 'agentCapabilities'>;
  },
  slot: SlotPlace | null | undefined,
  agentId?: string | null,
): AgentCapabilities {
  const key = chatSwitchesKey(state, slot, agentId);
  return key ? state.scopedAgentCapabilities[key] ?? lsGetAgentCapabilities(key) : state.settings.agentCapabilities;
}

let whereTicks = 0;
/** Chats moved in this tab, and when (a `whereAsked` tick): an answer about where a chat is asked before a move is out of date. */
const movedHere = new Map<string, number>();

/** Marks a read of where a chat is (its history, a check) as asked now; `movedSince` says if it is out of date. */
export function whereAsked(): number {
  whereTicks += 1;
  return whereTicks;
}

/** The chat was moved here after a read of where it is was asked (`asked`): that read's answer does not hold. */
export function movedSince(conversationId: string, asked: number): boolean {
  return (movedHere.get(conversationId) ?? 0) > asked;
}

/** The slots of `conversationId`, known to be in `projectId` (null for none) during open `open`. */
function withChatProject(
  slots: Record<string, ChatSlot>,
  conversationId: string,
  projectId: string | null,
  open: number,
): Record<string, ChatSlot> {
  let next = slots;
  for (const [id, slot] of Object.entries(slots)) {
    if (slot.convId !== conversationId) continue;
    next = { ...next, [id]: { ...slot, projectId, conversationProjectId: projectId, conversationProjectOpen: open } };
  }
  return next;
}

function createDefaultSlot(convId: string | null): ChatSlot {
  const isNew = convId === null;
  return {
    convId,
    threadAgentId: null,
    agentStreamTools: null,
    projectId: null,
    isTemp: isNew,
    isTemporaryChat: false,
    isInitialized: isNew,      // new chats have nothing to load
    refreshGeneration: 0,
    hasLoaded: false,
    remoteRunInProgress: false,
    remoteRunId: null,
    remoteStopRequested: false,
    messages: [],
    isStreaming: false,
    streamingContent: '',
    streamingQuestion: '',
    currentStatusMessage: null,
    streamingCitationMaps: null,
    streamingParts: [],
    userScrollOverride: false,
    savedScrollTop: null,
    savedScrollWasStreaming: false,
    activeExpandedMessageId: null,
    regenerateMessageId: null,
    streamingAssistantId: null,
    pendingCollections: [],
    artifacts: [],
    pendingAskUserQuestion: null,
    pendingApprovals: [],
    abortController: null,
    runId: null,
    stopping: false,
    durableRun: null,
    routePending: false,
    messagePagination: null,
    rawMessages: null,
    forkedFrom: null,
    scheduleOrigin: null,
    forks: [],
    lastAccessedAt: Date.now(),
    isOwner: isNew ? true : null,
    sharedWith: isNew ? [] : null,
    ...chatExtension.slot.defaults(isNew),
  };
}

/** The slots once the open chat is left: its failed regenerate was read there, so it is not said again on the way back. */
function leftSlots({ slots, activeSlotId }: Pick<ChatState, 'slots' | 'activeSlotId'>): ChatState['slots'] {
  const left = activeSlotId ? slots[activeSlotId] : undefined;
  return activeSlotId && left?.regenerateFailure ? { ...slots, [activeSlotId]: { ...left, regenerateFailure: null } } : slots;
}

/** Whose saved unread chats are in memory; null until the first hydrate. */
let unreadOwnerId: string | null = null;

/** Main-chat slots list in Your chats; an agent's or a project's chat lists in its own sidebar. */
function listsInYourChats(slot: ChatSlot): boolean {
  // A temporary chat is never in history, not even as a row for the run that is still going.
  return !slot.threadAgentId && !slot.projectId && !slot.isTemporaryChat;
}

/**
 * This tab is still answering in the chat: the server may not list it yet. Not `isTemp`, which a first turn that failed
 * leaves set: its row would outlive the chat's archive or delete elsewhere.
 */
function isLiveSlot(slot: ChatSlot): boolean {
  return slot.isStreaming || slot.stopping || slot.durableRun != null;
}

/**
 * A server page of Your chats, with the chats still running here where this tab has them. The page can be older than
 * the chat or than its newest question, or cut it off by its limit; taking the page as it is would hide a running chat
 * until its answer ends. A row the page does hold keeps all it says but its time.
 */
export function withLiveConversations(
  page: Conversation[],
  current: Conversation[],
  slots: Record<string, ChatSlot>,
): Conversation[] {
  const time = getConversationLastActivityMs;
  const listed = new Map(page.map((c) => [c.id, c]));
  const live = new Set(
    Object.values(slots)
      .filter((slot) => slot.convId && listsInYourChats(slot) && isLiveSlot(slot))
      .map((slot) => slot.convId as string),
  );
  const kept = current.flatMap((c) => {
    if (!live.has(c.id)) return [];
    const row = listed.get(c.id);
    if (!row) return [c];
    return time(row) < time(c) ? [{ ...row, lastActivityAt: c.lastActivityAt ?? time(c) }] : [];
  });
  if (kept.length === 0) return page;
  const keptIds = new Set(kept.map((c) => c.id));
  const rows = [...kept, ...page.filter((c) => !keptIds.has(c.id))];
  return orderPinnedFirst(rows.sort((a, b) => time(b) - time(a)));
}

function withoutId(ids: Set<string>, id: string): Set<string> {
  if (!ids.has(id)) return ids;
  const next = new Set(ids);
  next.delete(id);
  return next;
}

// ── Helper: generate a stable slot ID ───────────────────────────────

let slotCounter = 0;
function sameKnowledgeFilters(a: ChatKnowledgeFilters, b: ChatKnowledgeFilters): boolean {
  return (['apps', 'kb', 'recordGroups', 'records', 'recordsExact'] as const).every((key) => {
    const left = new Set(a[key] ?? []);
    const right = b[key] ?? [];
    return left.size === new Set(right).size && right.every((id) => left.has(id));
  });
}

function generateSlotId(): string {
  slotCounter += 1;
  return `slot-${Date.now()}-${slotCounter}`;
}

// ── Store interface ─────────────────────────────────────────────────

interface ChatState {
  // ── Slot dictionary ──
  slots: Record<string, ChatSlot>;
  activeSlotId: string | null;

  // ── URL sync ──
  hasConsumedUrlNavigation: boolean;

  // ── Sidebar state (global, not per-slot) ──
  conversations: Conversation[];
  sharedConversations: Conversation[];
  isConversationsLoading: boolean;
  conversationsError: string | null;
  /**
   * When the rail's lists last arrived; null until the first load of this session. Only a rail with nothing
   * loaded yet shows a skeleton: later loads swap the rows in place.
   */
  conversationsLoadedAt: number | null;
  pagination: ConversationsListResponse['pagination'] | null;
  sharedPagination: ConversationsListResponse['pagination'] | null;
  /** Which Recents filter the lists above were fetched with; null until the first load. */
  sidebarListsExcludeProjectChats: boolean | null;
  pendingConversations: Record<string, PendingConversation>;
  /** IDs of conversations that just resolved from pending — triggers typing animation */
  newlyResolvedIds: Set<string>;
  /**
   * Conversations whose answer finished while the user was looking at something
   * else. Mirrored to localStorage per user so a reload keeps the dot.
   */
  unreadConversationIds: Set<string>;
  isMoreChatsPanelOpen: boolean;
  moreChatsSectionType: MoreChatsSection | null;
  /** The project whose rail the open More chats panel lists a section of; null for the main rail's. */
  moreChatsProjectId: string | null;
  /**
   * The rows of the open More chats panel. Kept here, not in the panel, so a delete, archive, rename or
   * pin made from any row (the rail's or the panel's) changes the panel too.
   */
  moreChats: MoreChatsList;
  /** What the More chats panel's search box holds, so the panel shown again (the drawer reopened) keeps it. */
  moreChatsSearch: string;
  /** Bumped after a mutation (rename/delete/archive) to trigger sidebar refetch */
  conversationsVersion: number;

  // ── Projects (sidebar list + active workspace) ──
  projects: ProjectSummary[];
  isProjectsLoading: boolean;
  projectsError: string | null;
  /** Bumped after create/update/delete/archive to trigger a sidebar refetch. */
  projectsVersion: number;
  /** When the Projects page's rail last loaded the list; null until then, and again after a sign-out. */
  projectsLoadedAt: number | null;
  /** `projectId` currently open in the workspace (`/chat?projectId=…`), or null. */
  activeProjectId: string | null;
  /** The project the address names, shown or not: `activeProjectId` stays null while a chat in it could not be read. */
  addressProjectId: string | null;
  /** The last project rail shown: kept after it leaves, so coming back to that project lists its chats at once. */
  projectRail: ProjectRail | null;
  /**
   * The project whose next new chat only its author can see, whatever the project's setting: the + on Your chats asked
   * for it. Gone once another chat, or another project, is on screen.
   */
  onlyMeChatIn: string | null;
  /**
   * A row of the chat the address names was clicked while another view was open (New chat pressed before Next drew
   * its address): Next draws nothing for that click, so the chat page syncs with the address again, for that chat.
   */
  addressAsk: { convId: string; n: number } | null;

  /** When set, agent sidebar lists + streaming prepends apply to this agent */
  agentSidebarAgentId: string | null;
  agentConversations: Conversation[];
  /** The agent's chats other people shared with the user, its rail's Shared chats. */
  agentSharedConversations: Conversation[];
  /**
   * Whose chats `agentConversations` and `agentSharedConversations` are. They outlive the agent's rail, so coming
   * back to the same agent shows them at once; another agent starts empty.
   */
  agentConversationsAgentId: string | null;
  agentConversationsPagination: ConversationsListResponse['pagination'] | null;
  isAgentConversationsLoading: boolean;
  agentConversationsError: string | null;
  isAgentMoreChatsPanelOpen: boolean;
  agentMoreChatsPagination: { page: number; hasNextPage: boolean; isLoadingMore: boolean } | null;
  /**
   * Selected tool `fullName`s for the next agent stream. `null` = all tools (runtime expands
   * to `agentToolCatalogFullNames` in JSON `tools`). `[]` = none. Non-empty = explicit subset.
   */
  agentStreamTools: string[] | null;
  /** Every tool fullName from the loaded agent — drives the Actions tab and “select all”. */
  agentToolCatalogFullNames: string[];
  /** Connector rows scoped to the agent (for Connectors tab labels + icons). */
  agentChatConnectors: ScopedConnectorRow[];
  /** Distinct KB / collection ids the agent can use (Collections tab). */
  agentChatKbIds: string[];
  /** Agent KB rows with labels from the knowledge graph (record groups). */
  agentKnowledgeCollectionRows: ScopedCollectionRow[];
  /** Toolsets for grouped Actions UI (`label` prefers per-instance `instanceName`, else `displayName` / `name`). */
  agentChatToolGroups: Array<{
    label: string;
    fullNames: string[];
    /** Maps tool `fullName` → API description (for search / optional UI). */
    toolDescriptions?: Record<string, string>;
    toolsetSlug: string;
    instanceId?: string;
    iconPath?: string;
  }>;
  /** Attached MCP server groups for the MCP tab — same row shape as `agentChatToolGroups`. */
  agentChatMcpGroups: Array<{
    label: string;
    fullNames: string[];
    toolDescriptions?: Record<string, string>;
    toolsetSlug: string;
    instanceId?: string;
    iconPath?: string;
  }>;
  /** The agent's MCP servers this chat leaves out, for the MCP tab to explain. */
  agentChatUnusableMcpServers: AgentChatUnusableMcpServer[];
  /** Default knowledge scope derived from the agent graph (used to reset UI). */
  agentKnowledgeDefaults: ChatKnowledgeFilters;
  /**
   * Optional override of connector / collection ids for agent streams. `null` means “use
   * `agentKnowledgeDefaults`” (same as the panel when nothing is narrowed); runtime still
   * sends explicit `filters` built from defaults or this scope.
   */
  agentKnowledgeScope: ChatKnowledgeFilters | null;
  /** Resolved agent name for the top chat header when `agentId` is in the URL */
  agentContextDisplayName: string | null;
  /** Whether the current scoped agent was configured with a web search provider. */
  agentHasWebSearch: boolean;
  /** The current scoped agent has an engine profile, so it runs only on the agent harness (CTL-7). */
  agentNeedsHarness: boolean;
  /** The engines the agent's profile lists (SLASH3 `/engine`). */
  agentEngines: string[];
  /** G-04/G-05: the plan approval and checks the scoped agent holds every run to; null: none. */
  agentGates: AgentGates | null;
  /**
   * `/engine` in a new chat (CMDUI2): the engine its first message asks for, for the assistant (`agentId` null) or
   * one agent. Held in this page only: a reload drops it, and the server saves it when the chat is created.
   */
  pendingCodingEngine: PendingCodingEngine | null;
  setPendingCodingEngine: (choice: PendingCodingEngine | null) => void;
  /** The current scoped agent runs with its own credentials: the person has nothing of theirs to connect for it. */
  agentIsServiceAccount: boolean;
  /** Access flags (canEdit / showViewAgent / …) for the agent in context — drives the chat header menu */
  agentContextAccess: AgentSidebarRowMenuAccess | null;
  /** Tool display names marked deprecated on the last GET /agents/:id for the URL agent context. */
  agentDeprecatedToolNames: string[];

  // ── Project-scoped chat (`/chat?projectId=` or the /projects workspace composer) ──
  /**
   * Allow-list the composer may narrow within. `null` outside project context. Mirrors the
   * agent* fields above so `AgentScopedResourcesPanel` can render either source. The linked
   * hidden project KB is not listed — the server always includes it.
   */
  projectScope: ProjectChatScope | null;
  /** Per-turn narrowing of `projectScope.knowledgeDefaults`; `null` = whole project scope. */
  projectKnowledgeScope: ChatKnowledgeFilters | null;
  /**
   * Project whose reopened conversation, or whose own page, set `projectKnowledgeScope` before that project's scope
   * loaded.
   */
  projectKnowledgeScopeRestoredFor: string | null;
  /** Whether that scope is known to be narrowed, also when it is all of the project's sources the person can open. */
  projectKnowledgeScopeRestoredNarrowed: boolean;
  /** Per-turn narrowing of `projectScope.toolCatalogFullNames`; `null` = all project tools. */
  projectStreamTools: string[] | null;

  /** The reply the composer's Regenerate bar is open for; its question card can be answered again meanwhile. */
  regenTargetMessageId: string | null;
  /** Answers picked again on that card. `null` re-runs the reply with the answers it already has. */
  regenAnswers: RegenAnswers | null;

  // ── Universal agent mode (main chat, queryMode === 'agent', no agentId) ──
  /**
   * Selected tool `fullName`s for universal agent streams. `null` = all tools; `[]` = none; explicit
   * list = subset. Persists across turns in ASSISTANT_CTX and survives queryMode switches.
   */
  universalAgentStreamTools: string[] | null;
  /** Every tool fullName from my-toolsets — drives "select all" and null expansion. */
  universalAgentToolCatalogFullNames: string[];
  /**
   * Toolset groups for universal agent Actions tab (from GET /api/v1/toolsets/my-toolsets).
   * Keyed by `instanceId` where present; `isAuthenticated` drives credential status display.
   */
  universalAgentToolGroups: Array<{
    label: string;
    fullNames: string[];
    toolDescriptions?: Record<string, string>;
    toolsetSlug: string;
    instanceId: string;
    iconPath?: string;
    isAuthenticated: boolean;
  }>;
  universalAgentToolsLoading: boolean;
  universalAgentToolsError: string | null;
  /** Every tool fullName from my-mcp-servers (authenticated only) — kept separate from the
   * toolset catalog because the two load independently (paginated vs. one-shot). */
  universalAgentMcpCatalogFullNames: string[];
  /** MCP server groups for universal agent MCP tab (from GET /api/v1/mcp-servers/my-mcp-servers). */
  universalAgentMcpGroups: Array<{
    label: string;
    fullNames: string[];
    toolDescriptions?: Record<string, string>;
    toolsetSlug: string;
    instanceId: string;
    iconPath?: string;
    isAuthenticated: boolean;
  }>;
  universalAgentMcpLoading: boolean;
  universalAgentMcpError: string | null;

  // ── Global settings (apply to all chats) ──
  settings: ChatSettings;

  // ── File preview (global — only one preview open at a time) ──
  previewFile: ChatPreviewFile | null;
  /** `sidebar`: split pane beside the chat (citations); `panel`: slide-over panel (attachments, file chips). */
  previewMode: 'sidebar' | 'panel' | 'fullscreen';

  // ── Expansion panel (global — applies to the active chat input) ──
  expansionViewMode: 'inline' | 'overlay';

  // ── Cache ──
  collectionNamesCache: Record<string, string>;
  collectionMetaCache: Record<string, CollectionMeta>;

  // ── Search state ──
  searchResults: SearchResultItem[];
  searchQuery: string;
  searchId: string | null;
  isSearching: boolean;
  searchError: string | null;
  /** Top-level fields of the last search response (opaque pass-through). */
  searchResponseMeta: Record<string, unknown> | null;

  // ── Slot actions ──
  /** Create a new slot. Returns the generated slotId. */
  createSlot: (convId: string | null) => string;
  /** Patch fields in a single slot. Only that slot's reference changes. */
  updateSlot: (slotId: string, patch: Partial<ChatSlot>) => void;
  /** Toggle temporary mode on an empty new chat. After the first send it is locked. */
  setTemporaryChat: (slotId: string, value: boolean) => void;
  /** Replace interactive questionnaire state for a slot (alias for `updateSlot`). */
  setPendingAskUserQuestion: (slotId: string, value: PendingAskUserQuestion | null) => void;
  /** Switch the active slot. Updates lastAccessedAt on the target. */
  setActiveSlot: (slotId: string) => void;
  /** Remove a slot from the dictionary entirely. */
  evictSlot: (slotId: string) => void;
  /**
   * Assign a real convId to a temp slot. After SSE `complete`, prefer calling
   * without `keepTemp` so `isTemp` becomes false. When the server sends
   * `conversationId` early in the `connected` event, use `keepTemp: true` so
   * URL "new chat" handling (`isTemp`) stays correct until the stream finishes.
   */
  resolveSlotConvId: (
    slotId: string,
    realConvId: string,
    options?: { keepTemp?: boolean }
  ) => void;
  /** Find a slot by its convId. O(n) scan but n ≤ MAX_SLOTS. */
  getSlotByConvId: (
    convId: string,
    opts?: { forAgentId: string | null }
  ) => { slotId: string; slot: ChatSlot } | null;
  /**
   * Clear the visible thread only. In-flight SSE for that slot (and all other
   * slots) keeps running — use this for New Chat / parallel conversations.
   */
  clearActiveSlot: () => void;
  /** See `addressAsk`. */
  askAddressAgain: (convId: string) => void;
  /**
   * Make every cached slot of this conversation load its history again the next time it
   * is shown, now if it is open. A slot that is still streaming keeps its live state.
   */
  invalidateConversation: (convId: string) => void;

  // ── Sidebar actions ──
  /**
   * Replaces Recents (owned + shared, page 1) with a server response, keeping the chats this tab is still
   * answering in that the page does not hold (it may predate them).
   */
  setSidebarLists: (lists: SidebarConversationLists) => void;
  /**
   * A new chat's id arrived (`connected`): the slot follows it (still temp until the answer settles) and Your chats
   * lists it from now on, so every rail shows a running chat whatever it refetches meanwhile.
   */
  connectNewConversation: (slotId: string, convId: string, title: string | null) => void;
  setIsConversationsLoading: (loading: boolean) => void;
  setConversationsError: (error: string | null) => void;
  setConversations: (conversations: Conversation[]) => void;
  setSharedConversations: (conversations: Conversation[]) => void;
  setPagination: (pagination: ConversationsListResponse['pagination'] | null) => void;
  setSharedPagination: (pagination: ConversationsListResponse['pagination'] | null) => void;
  /** Opens the More chats panel on a section of the main rail, or of `projectId`'s rail; open on it already, closes it. */
  toggleMoreChatsPanel: (sectionType: MoreChatsSection, projectId?: string | null) => void;
  closeMoreChatsPanel: () => void;
  setMoreChatsSearch: (search: string) => void;
  /** Start the More chats list over (new open, section or search); returns the new list's key. */
  startMoreChatsList: () => number;
  /** A page of the More chats list arrived: page 1 replaces the rows, a later page appends new ids. */
  setMoreChatsPage: (key: number, rows: Conversation[], page: number, hasNextPage: boolean) => void;
  setMoreChatsLoadingMore: (key: number, loading: boolean) => void;
  /** A More chats load failed: the rows stay as they are. */
  endMoreChatsLoad: (key: number) => void;
  /** Where a row sits in the More chats list, taken before it is archived so Undo can put it back. */
  snapshotMoreChatsRow: (conversationId: string) => MoreChatsRowSnapshot | null;
  /** Put a row back at its former place in the More chats list, once, if that list is still showing. */
  restoreMoreChatsRow: (snapshot: MoreChatsRowSnapshot) => void;
  appendConversations: (convs: Conversation[]) => void;
  appendSharedConversations: (convs: Conversation[]) => void;
  /**
   * Puts the chat first in every rail list it is in. For a new message in it, pass `activity`: the chat then also takes
   * the message's time, in those lists and in an open More list, so a pinned chat (pins go by time) goes first too. That
   * time is `activity.lastActivityAt`, the server's; when the server sent none, now or 1 ms past every other row's,
   * whichever is later. Without `activity` (opening a chat) the row only moves, and an open More list only takes a newer
   * time the rail already has.
   */
  moveConversationToTop: (conversationId: string, activity?: { lastActivityAt?: number }) => void;
  /**
   * After a follow-up stream completes, merge the latest `modelInfo` into
   * sidebar list rows. `moveConversationToTop` only reorders and would leave
   * a stale `modelInfo` on the row otherwise.
   */
  updateConversationModelInfoInLists: (
    conversationId: string,
    modelInfo: ModelInfo | undefined
  ) => void;
  /** Takes the row out of every list; `keepUnread` for a chat that still exists elsewhere (moved into a project). */
  removeConversation: (conversationId: string, options?: { keepUnread?: boolean }) => void;
  /** Where a row sits in each rail list, taken before it goes (an archive) so Undo can put it back without a reload. */
  snapshotRailRows: (conversationId: string) => RailRowsSnapshot;
  /** Puts a row back at its former place in each list it was in, once; the agent's lists only for the same agent. */
  restoreRailRows: (snapshot: RailRowsSnapshot) => void;
  /** Lists a row the rail does not have yet (a fork, a chat back from a project) where the server would: pinned first, then newest activity first. */
  insertConversationRow: (conversation: Conversation, list: 'conversations' | 'agentConversations') => void;
  markConversationUnread: (conversationId: string) => void;
  markConversationRead: (conversationId: string) => void;
  /** Bring back this user's unread chats from before a reload. */
  hydrateUnreadConversations: (userId: string) => void;
  renameConversation: (conversationId: string, newTitle: string) => void;
  /** Bump the version counter to trigger a sidebar refetch */
  bumpConversationsVersion: () => void;
  /** Forget every list the rails show (sign-out, another person signing in), so nobody sees someone else's chats. */
  clearSidebarLists: () => void;

  // ── Project actions ──
  setProjects: (projects: ProjectSummary[]) => void;
  setIsProjectsLoading: (loading: boolean) => void;
  setProjectsError: (error: string | null) => void;
  /** Insert-or-replace by `_id` (used after create/update/archive/pin). */
  upsertProjectInList: (project: ProjectSummary) => void;
  removeProjectFromList: (projectId: string) => void;
  bumpProjectsVersion: () => void;
  setProjectRail: (rail: ProjectRail | null) => void;
  setActiveProjectId: (projectId: string | null) => void;
  /** Open `open` could not learn which project the chat is in: its history or check failed. */
  chatProjectNotLearnt: (conversationId: string, open: number) => void;
  /** Open `open` has learnt the project the chat is in (a check asked in it): null for none. */
  confirmChatProject: (conversationId: string, projectId: string | null, open: number) => void;
  /**
   * Optimistically reflects a project link/unlink in the sidebar conversation
   * lists (`conversations` / `agentConversations`) after
   * `ProjectApi.setConversationProject` succeeds, so the row moves without a
   * full refetch.
   */
  moveConversationToProject: (conversationId: string, projectId: string | null) => void;
  /**
   * Reflects the viewer's own pin/unpin straight away, pinned chats first, in
   * Your chats, Shared chats and an open More list; never on agent rows. An
   * unpinned chat goes back where its last activity puts it.
   * Returns the undo for a pin the server refused: the rows go back where they
   * were, not only unpinned.
   */
  setConversationPinned: (conversationId: string, pinned: boolean) => () => void;

  setAgentSidebarAgentId: (id: string | null) => void;
  setAgentConversations: (conversations: Conversation[]) => void;
  setAgentSharedConversations: (conversations: Conversation[]) => void;
  setAgentConversationsPagination: (pagination: ConversationsListResponse['pagination'] | null) => void;
  setIsAgentConversationsLoading: (loading: boolean) => void;
  setAgentConversationsError: (error: string | null) => void;
  toggleAgentMoreChatsPanel: () => void;
  closeAgentMoreChatsPanel: () => void;
  setAgentMoreChatsPagination: (p: { page: number; hasNextPage: boolean; isLoadingMore: boolean } | null) => void;
  appendAgentConversations: (convs: Conversation[]) => void;
  setAgentStreamTools: (tools: string[] | null) => void;
  /** Reset catalog + knowledge UI when GET /agents/:id succeeds (or null to clear). */
  hydrateAgentChatResources: (payload: {
    toolCatalogFullNames: string[];
    toolGroups: Array<{
      /** Primary row title — instance label when present (matches agent builder). */
      label: string;
      fullNames: string[];
      toolDescriptions?: Record<string, string>;
      toolsetSlug: string;
      instanceId?: string;
      iconPath?: string;
    }>;
    /** Attached MCP server groups for the MCP tab. */
    mcpGroups: Array<{
      label: string;
      fullNames: string[];
      toolDescriptions?: Record<string, string>;
      toolsetSlug: string;
      instanceId?: string;
      iconPath?: string;
    }>;
    /** The attached MCP servers the chat leaves out, with why. */
    unusableMcpServers?: AgentChatUnusableMcpServer[];
    connectors: ScopedConnectorRow[];
    kbIds: string[];
    knowledgeCollectionRows: ScopedCollectionRow[];
    knowledgeDefaults: ChatKnowledgeFilters;
    deprecatedToolNames: string[];
    /** Whether the agent was built with a web search provider. */
    hasWebSearch?: boolean;
    /** The agent has an engine profile (CTL-7). */
    needsHarness?: boolean;
    /** The engines its profile lists: `/engine` chooses among them when there are several (SLASH3 SD5). */
    engines?: string[];
    /** Its own run gates (plan approval, checks). */
    gates?: AgentGates | null;
    /** The agent runs with its own credentials. */
    isServiceAccount?: boolean;
  } | null) => void;
  setAgentKnowledgeScope: (scope: ChatKnowledgeFilters | null) => void;
  /**
   * Replace the project allow-list (or clear with null). Resets per-turn narrowing and seeds
   * the collection name/meta caches so pills and `appliedFilters` resolve labels. `checkedSince`: when the
   * server read the scope was built from started (`checkedSince` of `project-api`); absent for a copy made here.
   */
  setProjectScope: (scope: ProjectChatScope | null, options?: { checkedSince?: number }) => void;
  setProjectKnowledgeScope: (scope: ChatKnowledgeFilters | null) => void;
  /**
   * A reopened project conversation's last scope, or what the project page's composer had narrowed (`tools` too);
   * survives that project's first `setProjectScope`. `narrowed`: it is known to be a narrowing of the project's sources.
   */
  restoreProjectKnowledgeScope: (
    projectId: string,
    scope: ChatKnowledgeFilters | null,
    tools?: string[] | null,
    narrowed?: boolean
  ) => void;
  setProjectStreamTools: (tools: string[] | null) => void;
  setAgentContextDisplayName: (name: string | null) => void;
  setAgentContextAccess: (access: AgentSidebarRowMenuAccess | null) => void;

  setRegenTargetMessageId: (messageId: string | null) => void;
  setRegenAnswers: (answers: RegenAnswers | null) => void;

  // ── Universal agent actions ──
  setUniversalAgentStreamTools: (tools: string[] | null) => void;
  /** Populate universal agent tool groups from my-toolsets. Pass null to clear. */
  hydrateUniversalAgentResources: (payload: {
    toolGroups: Array<{
      label: string;
      fullNames: string[];
      toolDescriptions?: Record<string, string>;
      toolsetSlug: string;
      instanceId: string;
      iconPath?: string;
      isAuthenticated: boolean;
    }>;
    toolCatalogFullNames: string[];
  } | null) => void;
  setUniversalAgentToolsLoading: (loading: boolean) => void;
  setUniversalAgentToolsError: (error: string | null) => void;
  /** Populate universal agent MCP groups from my-mcp-servers. Pass null to clear. */
  hydrateUniversalAgentMcpResources: (payload: {
    mcpGroups: Array<{
      label: string;
      fullNames: string[];
      toolDescriptions?: Record<string, string>;
      toolsetSlug: string;
      instanceId: string;
      iconPath?: string;
      isAuthenticated: boolean;
    }>;
    mcpCatalogFullNames: string[];
  } | null) => void;
  setUniversalAgentMcpLoading: (loading: boolean) => void;
  setUniversalAgentMcpError: (error: string | null) => void;

  addPendingConversation: (slotId: string) => void;
  updatePendingConversationTitle: (slotId: string, title: string) => void;
  clearNewlyResolvedId: (conversationId: string) => void;
  resolvePendingConversation: (
    slotId: string,
    conversation: Conversation,
    options?: { isAgentStream?: boolean }
  ) => void;
  clearPendingConversation: (slotId: string) => void;

  // ── URL sync actions ──
  setHasConsumedUrlNavigation: (consumed: boolean) => void;

  // ── Preview actions ──
  setPreviewFile: (file: ChatPreviewFile | null) => void;
  setPreviewMode: (mode: 'sidebar' | 'panel' | 'fullscreen') => void;
  clearPreview: () => void;

  // ── Settings actions ──
  setMode: (mode: ChatMode) => void;
  setQueryMode: (queryMode: QueryMode) => void;
  setAgentStrategy: (agentStrategy: AgentStrategy) => void;
  setFilters: (filters: import('./types').ChatKnowledgeFilters) => void;
  setExpansionViewMode: (mode: 'inline' | 'overlay') => void;
  setSelectedModelForCtx: (ctxKey: string, model: import('./types').ModelOverride | null) => void;
  setDefaultModelForCtx: (ctxKey: string, model: import('./types').ModelOverride | null) => void;
  setAvailableModelsForCtx: (ctxKey: string, models: import('./types').AvailableLlmModel[]) => void;
  /**
   * Set the reasoning effort picked for a context (assistant or agent), for
   * this session only. `null` means "use the default" and clears the pick.
   */
  setReasoningEffortForCtx: (ctxKey: string, effort: import('./types').ReasoningEffort | null) => void;
  /** Store the agent-configured default reasoning effort for a context. */
  setAgentDefaultReasoningEffort: (ctxKey: string, effort: import('./types').ReasoningEffort | null) => void;
  setNewChatDefaultModel: (model: import('./types').ModelOverride | null) => void;
  /** Update universal agent mode capability toggles and persist to localStorage. */
  setAgentCapabilities: (caps: Partial<import('./types').AgentCapabilities>) => void;
  /** The "New agent harness" switch (CTL-7), persisted to localStorage. */
  setNewHarness: (enabled: boolean) => void;
  /**
   * Per-scoped-agent capability overrides (keyed by agentId).
   * Allows temporarily disabling a capability the agent has configured.
   * Stored in localStorage under `pipeshub-agent-capabilities:{agentId}`.
   */
  scopedAgentCapabilities: Record<string, import('./types').AgentCapabilities>;
  setScopedAgentCapabilities: (agentId: string, caps: Partial<import('./types').AgentCapabilities>) => void;
  /** Loads an agent's or project's saved "+" menu choices into the store, once per page load. */
  restoreScopedAgentCapabilities: (agentId: string) => void;

  // ── Search actions ──
  setSearchResults: (
    results: SearchResultItem[],
    searchId: string | null,
    query: string,
    responseMeta?: object | null,
  ) => void;
  setIsSearching: (loading: boolean) => void;
  setSearchError: (error: string | null) => void;
  clearSearchResults: () => void;

  // ── Cache actions ──
  setCollectionNamesCache: (cache: Record<string, string>) => void;
  setCollectionMetaCache: (cache: Record<string, CollectionMeta>) => void;

  // ── Global reset ──
  reset: () => void;
}

// ── Initial state ───────────────────────────────────────────────────

/** The rail section a More chats panel lists the rest of: Shared chats or Your chats. */
export type MoreChatsSection = 'shared' | 'your';

/** The rows of the More chats panel and where its paging stands. */
export interface MoreChatsList {
  /**
   * Changes whenever the list starts over (another open, section or search), so a page or an Undo
   * meant for an earlier list is dropped.
   */
  key: number;
  rows: Conversation[];
  /** The last page loaded; 0 before the first. */
  page: number;
  hasNextPage: boolean;
  /** The first page is loading. */
  isLoading: boolean;
  /** A later page is loading. */
  isLoadingMore: boolean;
  /** When page 1 last arrived; 0 before it has. */
  loadedAt: number;
}

/** The rail lists a row can be in. */
type RailList = 'conversations' | 'sharedConversations' | 'agentConversations' | 'agentSharedConversations';
const RAIL_LISTS: RailList[] = ['conversations', 'sharedConversations', 'agentConversations', 'agentSharedConversations'];

/** One section of a project's rail, as many pages of it as were loaded. */
export interface ProjectRailSection {
  rows: Conversation[];
  page: number;
  totalPages: number;
}

export type ProjectRailLists = Record<ProjectConversationSection, ProjectRailSection>;

/** The last project rail shown: one project's chats, one person's. */
export interface ProjectRail {
  projectId: string;
  userId: string | null;
  lists: ProjectRailLists;
  loadedAt: number;
  /** `conversationsVersion` and `projectsVersion` at the load: a bump since means the rows are behind. */
  versions: string;
}

const NO_RAIL_ROWS: Conversation[] = [];

/** Every chat the project rail holds, whichever section it is in. */
export function projectRailRows(rail: ProjectRail | null | undefined): Conversation[] {
  return rail ? Object.values(rail.lists).flatMap((list) => list.rows) : NO_RAIL_ROWS;
}

/** Whether a rail list holds the chat, the ones not on screen included. */
export function isInRail(
  state: Pick<ChatState, 'conversations' | 'sharedConversations' | 'agentConversations' | 'agentSharedConversations' | 'projectRail'>,
  conversationId: string,
): boolean {
  return [
    state.conversations,
    state.sharedConversations,
    state.agentConversations,
    state.agentSharedConversations,
    projectRailRows(state.projectRail),
  ].some((rows) => rows.some((c) => c.id === conversationId));
}

/** Apply `change` to each section of the project rail; the same object back when nothing changed. */
function patchProjectRail(rail: ProjectRail | null, change: (rows: Conversation[]) => Conversation[]): ProjectRail | null {
  if (!rail) return rail;
  let changed = false;
  const patched = (list: ProjectRailSection): ProjectRailSection => {
    const rows = change(list.rows);
    if (rows.length === list.rows.length && rows.every((row, i) => row === list.rows[i])) return list;
    changed = true;
    return { ...list, rows };
  };
  const lists = { shared: patched(rail.lists.shared), own: patched(rail.lists.own) };
  return changed ? { ...rail, lists } : rail;
}

/** Slot fields of a new chat in `projectId`; `onlyMeChatIn` as the store had it before the slot was made active. */
export function newProjectChatFields(projectId: string, onlyMeChatIn: string | null): Partial<ChatSlot> {
  return { projectId, ...(onlyMeChatIn === projectId ? { projectVisibility: 'private' as const } : {}) };
}

/** A row and its place in each rail list, so Undo after an archive puts it back without a reload. */
export interface RailRowsSnapshot {
  conversationId: string;
  places: Array<{ list: RailList; index: number; row: Conversation }>;
  /** Its place in a project's rail. */
  projectPlace?: { projectId: string; section: ProjectConversationSection; index: number; row: Conversation };
  /** Whose the agent's lists were when the row left them. */
  agentId: string | null;
}

/** A More chats row and its place, so Undo after an archive can put it back where it was. */
export interface MoreChatsRowSnapshot {
  key: number;
  row: Conversation;
  index: number;
}

const EMPTY_MORE_CHATS: MoreChatsList = {
  key: 0,
  rows: [],
  page: 0,
  hasNextPage: false,
  isLoading: false,
  isLoadingMore: false,
  loadedAt: 0,
};

/** The list once its panel closes: no rows, and a new key so nothing late lands in it. */
function closedMoreChats(current: MoreChatsList): MoreChatsList {
  return { ...EMPTY_MORE_CHATS, key: current.key + 1 };
}

/** Apply `change` to the More chats rows; the same object back when nothing changed. */
function patchMoreChatsRows(
  current: MoreChatsList,
  change: (rows: Conversation[]) => Conversation[],
): MoreChatsList {
  if (current.rows.length === 0) return current;
  const rows = change(current.rows);
  if (rows.length === current.rows.length && rows.every((row, i) => row === current.rows[i])) return current;
  return { ...current, rows };
}

/**
 * The order the server lists your chats in: pinned first, then newest activity first. The More chats list takes it
 * after a pin or an unpin, so an unpinned chat goes back to its place, as the rail's list does once it reloads.
 * The sort is stable, so rows the server tied keep the order it sent them in.
 */
/**
 * A row of the open More list that neither rail list holds (past the rail's first page), and the rail list it belongs
 * to: Your chats for the viewer's own chats, Shared chats for the others.
 */
function moreRowMissingFromRail(
  state: Pick<ChatState, 'conversations' | 'sharedConversations' | 'moreChats' | 'moreChatsSectionType' | 'moreChatsProjectId'>,
  conversationId: string,
): { list: 'conversations' | 'sharedConversations'; row: Conversation } | null {
  // A project's More lists that project's chats, which the main rail's lists leave to the project.
  if (state.moreChatsProjectId !== null) return null;
  const listed = (rows: Conversation[]) => rows.some((c) => c.id === conversationId);
  if (listed(state.conversations) || listed(state.sharedConversations)) return null;
  const row = state.moreChats.rows.find((c) => c.id === conversationId);
  if (!row) return null;
  const shared = state.moreChatsSectionType === 'shared' || (state.moreChatsSectionType !== 'your' && row.isOwner === false);
  return { list: shared ? 'sharedConversations' : 'conversations', row };
}

function inServerOrder(rows: Conversation[]): Conversation[] {
  const rank = (c: Conversation) => (c.isPinned === true ? 0 : 1);
  return [...rows].sort((a, b) => rank(a) - rank(b) || getConversationLastActivityMs(b) - getConversationLastActivityMs(a));
}

const initialState = {
  slots: {} as Record<string, ChatSlot>,
  activeSlotId: null as string | null,
  hasConsumedUrlNavigation: false,

  conversations: [] as Conversation[],
  sharedConversations: [] as Conversation[],
  isConversationsLoading: false,
  conversationsError: null as string | null,
  conversationsLoadedAt: null as number | null,
  moreChatsSearch: '',
  pagination: null as ConversationsListResponse['pagination'] | null,
  sharedPagination: null as ConversationsListResponse['pagination'] | null,
  sidebarListsExcludeProjectChats: null as boolean | null,
  pendingConversations: {} as Record<string, PendingConversation>,
  newlyResolvedIds: new Set<string>(),
  unreadConversationIds: new Set<string>(),
  isMoreChatsPanelOpen: false,
  moreChatsSectionType: null as MoreChatsSection | null,
  moreChatsProjectId: null as string | null,
  moreChats: EMPTY_MORE_CHATS,
  conversationsVersion: 0,

  projects: [] as ProjectSummary[],
  isProjectsLoading: false,
  projectsError: null as string | null,
  projectsVersion: 0,
  projectsLoadedAt: null as number | null,
  activeProjectId: null as string | null,
  addressProjectId: null as string | null,
  projectRail: null as ProjectRail | null,
  onlyMeChatIn: null as string | null,
  addressAsk: null as { convId: string; n: number } | null,

  agentSidebarAgentId: null as string | null,
  agentConversations: [] as Conversation[],
  agentSharedConversations: [] as Conversation[],
  agentConversationsAgentId: null as string | null,
  agentConversationsPagination: null as ConversationsListResponse['pagination'] | null,
  isAgentConversationsLoading: false,
  agentConversationsError: null as string | null,
  isAgentMoreChatsPanelOpen: false,
  agentMoreChatsPagination: null as { page: number; hasNextPage: boolean; isLoadingMore: boolean } | null,
  agentStreamTools: null as string[] | null,
  agentToolCatalogFullNames: [] as string[],
  agentChatConnectors: [] as ScopedConnectorRow[],
  agentChatKbIds: [] as string[],
  agentKnowledgeCollectionRows: [] as ScopedCollectionRow[],
  agentChatToolGroups: [] as Array<{
    label: string;
    fullNames: string[];
    toolDescriptions?: Record<string, string>;
    toolsetSlug: string;
    instanceId?: string;
    iconPath?: string;
  }>,
  agentChatMcpGroups: [] as Array<{
    label: string;
    fullNames: string[];
    toolDescriptions?: Record<string, string>;
    toolsetSlug: string;
    instanceId?: string;
    iconPath?: string;
  }>,
  agentChatUnusableMcpServers: [] as AgentChatUnusableMcpServer[],
  agentKnowledgeDefaults: { apps: [], kb: [] } as ChatKnowledgeFilters,
  agentKnowledgeScope: null as ChatKnowledgeFilters | null,
  agentContextDisplayName: null as string | null,
  agentHasWebSearch: false,
  agentNeedsHarness: false,
  agentEngines: [],
  agentGates: null,
  pendingCodingEngine: null as PendingCodingEngine | null,
  agentIsServiceAccount: false,
  agentContextAccess: null as AgentSidebarRowMenuAccess | null,
  agentDeprecatedToolNames: [] as string[],

  projectScope: null as ProjectChatScope | null,
  projectKnowledgeScope: null as ChatKnowledgeFilters | null,
  projectKnowledgeScopeRestoredFor: null as string | null,
  projectKnowledgeScopeRestoredNarrowed: false,
  projectStreamTools: null as string[] | null,

  regenTargetMessageId: null as string | null,
  regenAnswers: null as RegenAnswers | null,

  universalAgentStreamTools: null as string[] | null,
  universalAgentToolCatalogFullNames: [] as string[],
  universalAgentToolGroups: [] as Array<{
    label: string;
    fullNames: string[];
    toolDescriptions?: Record<string, string>;
    toolsetSlug: string;
    instanceId: string;
    iconPath?: string;
    isAuthenticated: boolean;
  }>,
  universalAgentToolsLoading: false,
  universalAgentToolsError: null as string | null,
  universalAgentMcpCatalogFullNames: [] as string[],
  universalAgentMcpGroups: [] as Array<{
    label: string;
    fullNames: string[];
    toolDescriptions?: Record<string, string>;
    toolsetSlug: string;
    instanceId: string;
    iconPath?: string;
    isAuthenticated: boolean;
  }>,
  universalAgentMcpLoading: false,
  universalAgentMcpError: null as string | null,

  settings: {
    mode: 'chat' as ChatMode,
    queryMode: 'agent' as QueryMode,
    agentStrategy: 'quick' as AgentStrategy,
    filters: {
      apps: [] as string[],
      kb: [] as string[],
    },
    agentCapabilities: lsGetAgentCapabilities(),
    newHarness: lsGetNewHarness(),
    selectedModels: {} as Record<string, import('./types').ModelOverride | null>,
    defaultModels: {} as Record<string, import('./types').ModelOverride | null>,
    availableModels: {} as Record<string, { models: import('./types').AvailableLlmModel[]; fetchedAt: number }>,
    reasoningEffort: {} as Record<string, import('./types').ReasoningEffort | null>,
    agentDefaultReasoningEffort: {} as Record<string, import('./types').ReasoningEffort | null>,
    newChatDefaultModel: null as import('./types').ModelOverride | null,
  },

  scopedAgentCapabilities: {} as Record<string, AgentCapabilities>,

  previewFile: null as ChatPreviewFile | null,
  previewMode: 'sidebar' as 'sidebar' | 'panel' | 'fullscreen',
  expansionViewMode: 'inline' as 'inline' | 'overlay',
  collectionNamesCache: {} as Record<string, string>,
  collectionMetaCache: {} as Record<string, CollectionMeta>,

  searchResults: [] as SearchResultItem[],
  searchQuery: '' as string,
  searchId: null as string | null,
  isSearching: false,
  searchError: null as string | null,
  searchResponseMeta: null as Record<string, unknown> | null,
};

// ── Store creation ──────────────────────────────────────────────────

/** What an answer being written changes in its slot, up to sixty times a second. */
type StreamedFields = Pick<ChatSlot, 'streamingContent' | 'streamingParts' | 'streamingCitationMaps'>;
const STREAMED_FIELDS: ReadonlySet<string> = new Set<keyof StreamedFields>([
  'streamingContent',
  'streamingParts',
  'streamingCitationMaps',
]);

/** The `slots` that differ from the ones before them in one slot's `STREAMED_FIELDS` alone. */
const streamedSlots = new WeakSet<ChatState['slots']>();

/** What the selectors of `useChatStore(selector)` subscribe to; `useChatStore.subscribe` is the store's own. */
let selectors!: Pick<StoreApi<ChatState>, 'subscribe'>;
const keepingApi =
  (creator: StateCreator<ChatState>): StateCreator<ChatState> =>
  (set, get, api) => {
    selectors = api;
    return creator(set, get, api);
  };

export const useChatStore = create<ChatState>(keepingApi((set, get) => ({
  ...initialState,

  // ── Slot actions ─────────────────────────────────────────────────

  createSlot: (convId) => {
    const slotId = generateSlotId();
    const slot = createDefaultSlot(convId);

    set((state) => {
      let newSlots: Record<string, ChatSlot> = { ...state.slots, [slotId]: slot };

      const evictOne = (): boolean => {
        const ids = Object.keys(newSlots);
        if (ids.length <= MAX_SLOTS) return false;
        // Evicting either half of an unchosen compare turn would discard an answer the user has not seen the last of.
        // shortcut: these can push the count past MAX_SLOTS, cap unchosen turns if that ever grows large.
        const compared = new Set(
          Object.entries(useCompareStore.getState().turns).flatMap(([primary, turn]) => [primary, turn.branchSlotId]),
        );
        const pool = ids.filter(
          (id) =>
            id !== slotId &&
            id !== state.activeSlotId &&
            !compared.has(id) &&
            // Its question waits on the setup card.
            id !== useSetupRequiredStore.getState().held?.slotId &&
            !chatExtension.slot.isOnScreen(newSlots[id], state.activeSlotId),
        );
        if (pool.length === 0) return false;
        const idleFirst = pool.filter((id) => !newSlots[id].isStreaming);
        const candidates = idleFirst.length > 0 ? idleFirst : pool;
        let victim: string | null = null;
        let lruTime = Infinity;
        for (const id of candidates) {
          const t = newSlots[id].lastAccessedAt;
          if (t < lruTime) {
            lruTime = t;
            victim = id;
          }
        }
        if (!victim) return false;
        newSlots[victim]?.abortController?.abort();
        const { [victim]: _, ...rest } = newSlots;
        newSlots = rest;
        return true;
      };

      while (Object.keys(newSlots).length > MAX_SLOTS) {
        if (!evictOne()) break;
      }

      return { slots: newSlots };
    });

    return slotId;
  },

  setTemporaryChat: (slotId, value) => {
    const slot = get().slots[slotId];
    if (!slot || slot.messages.length > 0 || slot.isStreaming || slot.sendPending) return;
    get().updateSlot(slotId, { isTemporaryChat: value });
  },

  updateSlot: (slotId, patch) => {
    set((state) => {
      const existing = state.slots[slotId];
      if (!existing) return state;
      // An update that changes nothing is told to nobody: each piece of an answer clears the status line, clear or not.
      if (Object.entries(patch).every(([field, value]) => Object.is(existing[field as keyof ChatSlot], value))) return state;
      // Live approval cards belong to the run the slot follows: a new run, or its end, drops them (UXINT-0 R6).
      const runChanged = 'durableRun' in patch && patch.durableRun?.runId !== existing.durableRun?.runId;
      const slots = {
        ...state.slots,
        [slotId]: {
          ...existing,
          ...(runChanged ? { pendingApprovals: [], interactionWaiting: null, interactionWaits: {}, queuedSteers: [] } : {}),
          ...patch,
          ...(patch.messages ? { messages: keepShownRows(existing.messages, patch.messages) } : {}),
        },
      };
      if (Object.keys(patch).every((field) => STREAMED_FIELDS.has(field))) streamedSlots.add(slots);
      return { slots };
    });
  },

  setPendingAskUserQuestion: (slotId, value) => {
    get().updateSlot(slotId, { pendingAskUserQuestion: value });
  },

  setActiveSlot: (slotId) => {
    const openedConvId = get().slots[slotId]?.convId;
    const wasUnread = Boolean(openedConvId && get().unreadConversationIds.has(openedConvId));
    set((state) => {
      const existing = state.slots[slotId];
      if (!existing) return state;
      return {
        activeSlotId: slotId,
        onlyMeChatIn: null,
        slots: {
          ...(state.activeSlotId === slotId ? state.slots : leftSlots(state)),
          [slotId]: { ...existing, lastAccessedAt: Date.now() },
        },
        // Opening a chat is what reads it, whichever sidebar row the user used.
        ...(existing.convId && state.unreadConversationIds.has(existing.convId)
          ? { unreadConversationIds: withoutId(state.unreadConversationIds, existing.convId) }
          : {}),
      };
    });
    if (openedConvId && wasUnread) forgetUnreadConversation(getCurrentUserId(), openedConvId);
  },

  evictSlot: (slotId) => {
    set((state) => {
      const slot = state.slots[slotId];
      if (!slot) return state;
      // Abort any in-flight stream
      slot.abortController?.abort();
      const newSlots = { ...state.slots };
      delete newSlots[slotId];
      const hadPending = Object.prototype.hasOwnProperty.call(state.pendingConversations, slotId);
      const { [slotId]: _pending, ...pendingRest } = state.pendingConversations;
      return {
        slots: newSlots,
        activeSlotId: state.activeSlotId === slotId ? null : state.activeSlotId,
        pendingConversations: hadPending ? pendingRest : state.pendingConversations,
      };
    });
  },

  resolveSlotConvId: (slotId, realConvId, options) => {
    set((state) => {
      const existing = state.slots[slotId];
      if (!existing) return state;
      const keepTemp = options?.keepTemp === true;
      return {
        slots: {
          ...state.slots,
          [slotId]: {
            ...existing,
            convId: realConvId,
            isTemp: keepTemp ? true : false,
            ...(existing.convId
              ? {}
              : { conversationProjectId: startedInProject(existing), conversationProjectOpen: currentOpenSeq() }),
          },
        },
      };
    });
  },

  invalidateConversation: (convId) => {
    set((state) => {
      let changed = false;
      const slots = { ...state.slots };
      for (const [slotId, slot] of Object.entries(state.slots)) {
        if (slot.convId !== convId) continue;
        if (slot.isTemp || slot.isStreaming || slot.stopping) continue;
        // A load already in flight (isInitialized false) must not swallow this: the bump makes it
        // discard its now-older response and fetch again.
        slots[slotId] = { ...slot, isInitialized: false, refreshGeneration: slot.refreshGeneration + 1 };
        changed = true;
      }
      return changed ? { slots } : state;
    });
  },

  getSlotByConvId: (convId, opts) => {
    const { slots } = get();
    for (const [slotId, slot] of Object.entries(slots)) {
      if (slot.convId !== convId) continue;
      if (chatExtension.slot.isRetired(slot)) continue;
      // It stays only until a waiting Stop is sent; opened again, the chat is asked for anew.
      if (slot.temporaryChatDeleted) continue;
      if (opts === undefined) {
        return { slotId, slot };
      }
      const want = opts.forAgentId;
      if (want == null || want === '') {
        if (!slot.threadAgentId) return { slotId, slot };
      } else if (slot.threadAgentId === want) {
        return { slotId, slot };
      }
    }
    return null;
  },

  setPendingCodingEngine: (choice) => set({ pendingCodingEngine: choice }),

  // Leaving for another new chat lets a held `/engine` choice go with the chat it was made in.
  clearActiveSlot: () =>
    set((state) => ({ slots: leftSlots(state), activeSlotId: null, pendingCodingEngine: null, onlyMeChatIn: null })),

  askAddressAgain: (convId) => set((state) => ({ addressAsk: { convId, n: (state.addressAsk?.n ?? 0) + 1 } })),

  // ── Sidebar actions ──────────────────────────────────────────────

  setSidebarLists: ({ owned, shared, excludeProjectChats }) =>
    set((state) => ({
      conversations: withLiveConversations(owned.conversations, state.conversations, state.slots),
      sharedConversations: shared.conversations,
      pagination: owned.pagination,
      sharedPagination: shared.pagination,
      sidebarListsExcludeProjectChats: excludeProjectChats,
    })),

  connectNewConversation: (slotId, convId, title) =>
    set((state) => {
      const slot = state.slots[slotId];
      if (!slot) return state;
      const slots = {
        ...state.slots,
        [slotId]: {
          ...slot,
          convId,
          isTemp: true,
          // The header's name for a chat in no list it reads (a project's), once its pending row is gone.
          ...(title ? { conversationTitle: title } : {}),
          conversationProjectId: startedInProject(slot),
          conversationProjectOpen: currentOpenSeq(),
        },
      };
      const pending = state.pendingConversations[slotId];
      const pendingConversations =
        pending && title ? { ...state.pendingConversations, [slotId]: { ...pending, title } } : state.pendingConversations;
      if (!listsInYourChats(slot) || state.conversations.some((c) => c.id === convId)) {
        return { slots, pendingConversations };
      }
      const now = new Date().toISOString();
      const row: Conversation = {
        id: convId,
        title: title ?? slot.conversationTitle ?? '',
        createdAt: now,
        updatedAt: now,
        // Later than every row's, so it stays first in a list read again when this tab's clock is behind the server's.
        lastActivityAt: Math.max(Date.now(), ...state.conversations.map((c) => getConversationLastActivityMs(c) + 1)),
        isShared: false,
        isOwner: true,
        sharedWith: [],
      };
      return { slots, pendingConversations, conversations: orderPinnedFirst([row, ...state.conversations]) };
    }),

  setIsConversationsLoading: (loading) => set({ isConversationsLoading: loading }),

  setConversationsError: (error) => set({ conversationsError: error }),

  setConversations: (conversations) => set({ conversations }),

  setSharedConversations: (conversations) => set({ sharedConversations: conversations }),

  setPagination: (pagination) => set({ pagination }),

  setSharedPagination: (sharedPagination) => set({ sharedPagination }),

  toggleMoreChatsPanel: (sectionType, projectId = null) =>
    set((state) => {
      if (state.isMoreChatsPanelOpen && state.moreChatsSectionType === sectionType && state.moreChatsProjectId === projectId) {
        return {
          isMoreChatsPanelOpen: false,
          moreChatsSectionType: null,
          moreChatsProjectId: null,
          moreChats: closedMoreChats(state.moreChats),
          moreChatsSearch: '',
        };
      }
      // The list starts fresh each time the panel opens, loading until its first page arrives, with an empty search
      return {
        isMoreChatsPanelOpen: true,
        moreChatsSectionType: sectionType,
        moreChatsProjectId: projectId,
        moreChats: { ...EMPTY_MORE_CHATS, key: state.moreChats.key + 1, isLoading: true },
        moreChatsSearch: '',
        isAgentMoreChatsPanelOpen: false,
        agentMoreChatsPagination: null,
      };
    }),

  closeMoreChatsPanel: () =>
    set((state) => ({
      isMoreChatsPanelOpen: false,
      moreChatsSectionType: null,
      moreChatsProjectId: null,
      moreChats: closedMoreChats(state.moreChats),
      moreChatsSearch: '',
    })),

  setMoreChatsSearch: (search) => set({ moreChatsSearch: search }),

  // Resets only the sidebar's own state. The agent's tools, knowledge, name and access belong to
  // the chat page, which sets and clears them from the agent detail as the URL's agent changes.
  setAgentSidebarAgentId: (id) =>
    set((state) => {
      if (id !== null && state.agentSidebarAgentId === id) {
        return state;
      }
      // The lists stay while they are this agent's (`agentConversationsAgentId` says whose they are).
      const lists =
        id === null || state.agentConversationsAgentId === id
          ? {}
          : {
              agentConversations: [],
              agentSharedConversations: [],
              agentConversationsAgentId: null,
              agentConversationsPagination: null,
            };
      return {
        agentSidebarAgentId: id,
        agentConversationsError: null,
        ...lists,
        isAgentMoreChatsPanelOpen: false,
        agentMoreChatsPagination: null,
      };
    }),

  setAgentConversations: (conversations) => set({ agentConversations: conversations }),

  setAgentSharedConversations: (conversations) => set({ agentSharedConversations: conversations }),

  setAgentConversationsPagination: (pagination) => set({ agentConversationsPagination: pagination }),

  setIsAgentConversationsLoading: (loading) => set({ isAgentConversationsLoading: loading }),

  setAgentConversationsError: (error) => set({ agentConversationsError: error }),

  toggleAgentMoreChatsPanel: () =>
    set((state) => {
      if (state.isAgentMoreChatsPanelOpen) {
        return { isAgentMoreChatsPanelOpen: false, agentMoreChatsPagination: null };
      }
      return {
        isAgentMoreChatsPanelOpen: true,
        agentMoreChatsPagination: null,
        isMoreChatsPanelOpen: false,
        moreChatsSectionType: null,
        moreChatsProjectId: null,
        moreChats: closedMoreChats(state.moreChats),
      };
    }),

  closeAgentMoreChatsPanel: () =>
    set({ isAgentMoreChatsPanelOpen: false, agentMoreChatsPagination: null }),

  setAgentMoreChatsPagination: (p) => set({ agentMoreChatsPagination: p }),

  startMoreChatsList: () => {
    const key = get().moreChats.key + 1;
    set({ moreChats: { ...EMPTY_MORE_CHATS, key, isLoading: true } });
    return key;
  },

  setMoreChatsPage: (key, rows, page, hasNextPage) =>
    set((state) => {
      const current = state.moreChats;
      if (current.key !== key) return state;
      let nextRows = rows;
      if (page > 1) {
        const seen = new Set(current.rows.map((c) => c.id));
        nextRows = [...current.rows, ...rows.filter((c) => !seen.has(c.id))];
      }
      return {
        moreChats: {
          ...current,
          rows: nextRows,
          page,
          hasNextPage,
          isLoading: false,
          isLoadingMore: false,
          loadedAt: page === 1 ? Date.now() : current.loadedAt,
        },
      };
    }),

  setMoreChatsLoadingMore: (key, loading) =>
    set((state) =>
      state.moreChats.key !== key || state.moreChats.isLoadingMore === loading
        ? state
        : { moreChats: { ...state.moreChats, isLoadingMore: loading } },
    ),

  endMoreChatsLoad: (key) =>
    set((state) =>
      state.moreChats.key !== key ? state : { moreChats: { ...state.moreChats, isLoading: false, isLoadingMore: false } },
    ),

  snapshotMoreChatsRow: (conversationId) => {
    const { moreChats } = get();
    const index = moreChats.rows.findIndex((c) => c.id === conversationId);
    return index < 0 ? null : { key: moreChats.key, row: moreChats.rows[index], index };
  },

  restoreMoreChatsRow: ({ key, row, index }) =>
    set((state) => {
      const current = state.moreChats;
      if (current.key !== key || current.rows.some((c) => c.id === row.id)) return state;
      const rows = [...current.rows];
      rows.splice(Math.min(index, rows.length), 0, row);
      return { moreChats: { ...current, rows } };
    }),

  appendConversations: (convs) =>
    set((state) => {
      const existingIds = new Set(state.conversations.map((c) => c.id));
      const newOnes = convs.filter((c) => !existingIds.has(c.id));
      return { conversations: [...state.conversations, ...newOnes] };
    }),

  appendSharedConversations: (convs) =>
    set((state) => {
      const existingIds = new Set(state.sharedConversations.map((c) => c.id));
      const newOnes = convs.filter((c) => !existingIds.has(c.id));
      return { sharedConversations: [...state.sharedConversations, ...newOnes] };
    }),

  appendAgentConversations: (convs) =>
    set((state) => {
      const existingIds = new Set(state.agentConversations.map((c) => c.id));
      const newOnes = convs.filter((c) => !existingIds.has(c.id));
      return { agentConversations: [...state.agentConversations, ...newOnes] };
    }),

  setAgentStreamTools: (tools) => set({ agentStreamTools: tools }),

  hydrateAgentChatResources: (payload) =>
    set((state) =>
      payload
        ? {
            agentToolCatalogFullNames: payload.toolCatalogFullNames,
            agentChatToolGroups: payload.toolGroups,
            agentChatMcpGroups: payload.mcpGroups,
            agentChatUnusableMcpServers: payload.unusableMcpServers ?? [],
            agentChatConnectors: payload.connectors,
            agentChatKbIds: payload.kbIds,
            agentKnowledgeCollectionRows: payload.knowledgeCollectionRows,
            agentKnowledgeDefaults: payload.knowledgeDefaults,
            agentDeprecatedToolNames: payload.deprecatedToolNames,
            agentHasWebSearch: payload.hasWebSearch ?? false,
            agentNeedsHarness: payload.needsHarness ?? false,
            agentEngines: payload.engines ?? [],
            agentGates: payload.gates ?? null,
            agentIsServiceAccount: payload.isServiceAccount ?? false,
            agentKnowledgeScope: null,
            agentStreamTools: null,
            collectionNamesCache: (() => {
              const patch: Record<string, string> = {};
              for (const r of payload.knowledgeCollectionRows) {
                patch[r.id] = r.name;
              }
              return { ...state.collectionNamesCache, ...patch };
            })(),
            collectionMetaCache: (() => {
              const patch: Record<string, CollectionMeta> = {};
              for (const c of payload.connectors) {
                patch[c.id] = { name: c.label, nodeType: c.nodeType ?? 'app', connector: c.connectorKind };
              }
              for (const r of payload.knowledgeCollectionRows) {
                patch[r.id] = { name: r.name, nodeType: r.nodeType ?? 'recordGroup', connector: r.sourceType ?? 'KB' };
              }
              return { ...state.collectionMetaCache, ...patch };
            })(),
          }
        : {
            agentToolCatalogFullNames: [],
            agentChatToolGroups: [],
            agentChatMcpGroups: [],
            agentChatUnusableMcpServers: [],
            agentChatConnectors: [],
            agentChatKbIds: [],
            agentKnowledgeCollectionRows: [],
            agentKnowledgeDefaults: { apps: [], kb: [] },
            agentDeprecatedToolNames: [],
            agentHasWebSearch: false,
            agentNeedsHarness: false,
            agentEngines: [],
            agentGates: null,
            agentIsServiceAccount: false,
            agentKnowledgeScope: null,
            agentStreamTools: null,
          }
    ),

  setAgentKnowledgeScope: (scope) => set({ agentKnowledgeScope: scope }),

  setProjectScope: (scope, options) =>
    set((state) => {
      if (!scope) {
        return {
          projectScope: null,
          projectKnowledgeScope: null,
          projectKnowledgeScopeRestoredFor: null,
          projectStreamTools: null,
        };
      }
      const names: Record<string, string> = {};
      const meta: Record<string, CollectionMeta> = {};
      // Names no project source may show any more: one the server says can't be opened, or sent without a name.
      const unnamed = new Set<string>();
      // Hydrated again (the tool catalog arrived, the project was refetched): what a lookup learnt about a source, its
      // place, its name or that it can't be opened, is kept. The server sends a name only for a source the person can
      // open: one it says they can't open is marked so at once, whatever name was known before. One sent without a
      // name keeps only a name its own lookup placed; any other name known for it (another page, an older answer) is
      // not access that was checked, so it shows as loading until the lookup answers.
      const seed = (id: string, name: string, nodeType: string, connector: string, unavailable?: boolean) => {
        const known = state.collectionMetaCache[id];
        if (unavailable) {
          unnamed.add(id);
          // The refusal dates from its read's start, not from a replay; a newer refusal known keeps its time.
          const at = options?.checkedSince ?? Date.now();
          const refusedAt = !known?.unavailable ? at : known.refusedAt === undefined ? undefined : Math.max(known.refusedAt, at);
          meta[id] = { ...known, name: '', nodeType, connector, unavailable: true, refusedAt };
          return;
        }
        if (name) {
          names[id] = name;
          // A server read started after the refusal names it: it can be opened now. A refusal with no time is kept.
          const lifted = options?.checkedSince !== undefined && options.checkedSince > (known?.refusedAt ?? Infinity);
          meta[id] = { ...known, name, nodeType, connector, ...(lifted && { unavailable: undefined, refusedAt: undefined }) };
          return;
        }
        const placed = known?.ancestorIds && !known.unavailable ? known.name : '';
        if (!placed) unnamed.add(id);
        meta[id] = { ...known, name: placed, nodeType, connector };
      };
      for (const c of scope.connectors) seed(c.id, c.label, c.nodeType ?? 'app', c.connectorKind, c.unavailable);
      for (const r of scope.knowledgeCollectionRows) {
        seed(r.id, r.name, r.nodeType ?? 'recordGroup', r.sourceType ?? 'KB', r.unavailable);
      }
      const collectionNamesCache = { ...state.collectionNamesCache, ...names };
      for (const id of unnamed) delete collectionNamesCache[id];
      // Same project re-hydrated (settings saved, catalog arrived, a new chat resolved): keep the
      // user's per-turn narrowing, minus anything no longer in the allow-list. A different project
      // starts clean, unless one of its conversations was just reopened.
      const sameProject = state.projectScope?.projectId === scope.projectId;
      const restored = state.projectKnowledgeScopeRestoredFor === scope.projectId;
      let projectKnowledgeScope: ChatKnowledgeFilters | null = null;
      let projectStreamTools: string[] | null = null;
      const defaults = scope.knowledgeDefaults;
      const pick = state.projectKnowledgeScope;
      const openPick = pick && openSources(pick);
      const narrowedBelowApps = BELOW_APP_KEYS.some((key) => Boolean(openPick?.[key]?.length));
      // The stand-ins of the sources the person can't open: a selection keeps only those the project still sends.
      const standInsOf = (filters: ChatKnowledgeFilters) => (filters.records ?? []).filter(isHiddenSource);
      const standIns = new Set(standInsOf(defaults));
      if (restored && pick && openPick) {
        // The server bounds the nodes to the project; a scope equal to the project's own is no narrowing. A question
        // is stored without stand-ins: while there are any, the selection is kept, as those may have been left out. One
        // known to be narrowed stays so too.
        const whole =
          !state.projectKnowledgeScopeRestoredNarrowed && standIns.size === 0 && sameKnowledgeFilters(openPick, defaults);
        projectKnowledgeScope = whole ? null : pick;
      } else if (sameProject && pick) {
        const before = state.projectScope!.knowledgeDefaults;
        const standInsBefore = standInsOf(before);
        const standInsChanged =
          standInsBefore.length !== standIns.size || standInsBefore.some((id) => !standIns.has(id));
        const keptStandIns = standInsOf(pick).filter((id) => standIns.has(id));
        if (standInsChanged) {
          // Which sources can be opened changed (or could not be checked), not the project: what was taken off stays off.
          projectKnowledgeScope = { ...pick, records: [...(openPick?.records ?? []), ...keptStandIns] };
        } else if (narrowedBelowApps) {
          // Folders and records may sit under a source the project dropped; the server
          // bounds them otherwise, so only a changed project scope starts again.
          projectKnowledgeScope = sameKnowledgeFilters(before, defaults) ? pick : null;
        } else {
          const apps = new Set(defaults.apps);
          const kb = new Set(defaults.kb);
          // Beside a stand-in, a selected source that was not listed before either is closed for now, not dropped.
          const closed = (id: string, listedBefore: string[]) => standIns.size > 0 && !listedBefore.includes(id);
          projectKnowledgeScope = {
            apps: pick.apps.filter((id) => apps.has(id) || closed(id, before.apps)),
            kb: pick.kb.filter((id) => kb.has(id) || closed(id, before.kb)),
            ...(keptStandIns.length ? { records: keptStandIns } : {}),
          };
        }
      }
      if ((sameProject || restored) && state.projectStreamTools) {
        const catalog = new Set(scope.toolCatalogFullNames);
        // An empty catalog has not arrived yet: nothing to check the picked tools against.
        projectStreamTools =
          catalog.size > 0 ? state.projectStreamTools.filter((fn) => catalog.has(fn)) : state.projectStreamTools;
      }
      return {
        projectScope: scope,
        projectKnowledgeScope,
        projectKnowledgeScopeRestoredFor: null,
        projectStreamTools,
        collectionNamesCache,
        collectionMetaCache: { ...state.collectionMetaCache, ...meta },
      };
    }),

  setProjectKnowledgeScope: (scope) => set({ projectKnowledgeScope: scope }),

  restoreProjectKnowledgeScope: (projectId, scope, tools, narrowed = false) =>
    set((state) => {
      const loaded = state.projectScope?.projectId === projectId;
      return {
        projectKnowledgeScope: scope,
        projectKnowledgeScopeRestoredFor: loaded ? null : projectId,
        projectKnowledgeScopeRestoredNarrowed: narrowed,
        // Unsaid, this project's stay, loaded or handed over ahead of it; another project's never carry over.
        projectStreamTools:
          tools !== undefined
            ? tools
            : loaded || state.projectKnowledgeScopeRestoredFor === projectId
              ? state.projectStreamTools
              : null,
      };
    }),

  setProjectStreamTools: (tools) => set({ projectStreamTools: tools }),

  setAgentContextDisplayName: (name) => set({ agentContextDisplayName: name }),

  setAgentContextAccess: (access) => set({ agentContextAccess: access }),

  setRegenTargetMessageId: (messageId) => set({ regenTargetMessageId: messageId }),
  setRegenAnswers: (answers) => set({ regenAnswers: answers }),

  setUniversalAgentStreamTools: (tools) => set({ universalAgentStreamTools: tools }),

  hydrateUniversalAgentResources: (payload) =>
    set(
      payload
        ? {
            universalAgentToolGroups: payload.toolGroups,
            universalAgentToolCatalogFullNames: payload.toolCatalogFullNames,
            universalAgentToolsLoading: false,
            universalAgentToolsError: null,
          }
        : {
            universalAgentToolGroups: [],
            universalAgentToolCatalogFullNames: [],
            universalAgentStreamTools: null,
            universalAgentToolsLoading: false,
            universalAgentToolsError: null,
          }
    ),

  setUniversalAgentToolsLoading: (loading) => set({ universalAgentToolsLoading: loading }),

  setUniversalAgentToolsError: (error) => set({ universalAgentToolsError: error }),

  hydrateUniversalAgentMcpResources: (payload) =>
    set(
      payload
        ? {
            universalAgentMcpGroups: payload.mcpGroups,
            universalAgentMcpCatalogFullNames: payload.mcpCatalogFullNames,
            universalAgentMcpLoading: false,
            universalAgentMcpError: null,
          }
        : {
            universalAgentMcpGroups: [],
            universalAgentMcpCatalogFullNames: [],
            universalAgentMcpLoading: false,
            universalAgentMcpError: null,
          }
    ),

  setUniversalAgentMcpLoading: (loading) => set({ universalAgentMcpLoading: loading }),

  setUniversalAgentMcpError: (error) => set({ universalAgentMcpError: error }),

  moveConversationToTop: (conversationId, activity) =>
    set((state) => {
      const time = getConversationLastActivityMs;
      const listed = [
        ...state.conversations,
        ...state.sharedConversations,
        ...state.agentConversations,
        ...state.agentSharedConversations,
        ...projectRailRows(state.projectRail),
      ];
      const [own] = listed.filter((c) => c.id === conversationId).sort((a, b) => time(b) - time(a));
      if (!own) return state;
      let at = own.lastActivityAt;
      if (activity) {
        // The server's time keeps the pins in the server's order whatever this tab's clock says. Copied raw: a
        // `lastActivityAt` under 1e12 is read as seconds.
        const sent = activity.lastActivityAt;
        const others = [...listed, ...state.moreChats.rows].filter((c) => c.id !== conversationId);
        at = typeof sent === 'number' && sent > 0 ? sent : Math.max(Date.now(), Math.max(0, ...others.map(time)) + 1);
      }
      // Rail rows change time only for a new message. An open More list's rows also take a newer time the rail has (a
      // new message seen live sets the rail's first).
      const touch = (c: Conversation) =>
        c.id !== conversationId || c.lastActivityAt === at || (!activity && time(c) >= time(own))
          ? c
          : { ...c, lastActivityAt: at };
      const toTop = (list: Conversation[]) => {
        const idx = list.findIndex((c) => c.id === conversationId);
        if (idx < 0) return list;
        const row = activity ? touch(list[idx]) : list[idx];
        return idx === 0 && row === list[0] ? list : [row, ...list.slice(0, idx), ...list.slice(idx + 1)];
      };
      const next = {
        conversations: toTop(state.conversations),
        sharedConversations: toTop(state.sharedConversations),
        agentConversations: toTop(state.agentConversations),
        agentSharedConversations: toTop(state.agentSharedConversations),
        projectRail: patchProjectRail(state.projectRail, toTop),
        moreChats: patchMoreChatsRows(state.moreChats, (rows) => rows.map(touch)),
      };
      if (
        next.conversations === state.conversations &&
        next.sharedConversations === state.sharedConversations &&
        next.agentConversations === state.agentConversations &&
        next.agentSharedConversations === state.agentSharedConversations &&
        next.projectRail === state.projectRail &&
        next.moreChats === state.moreChats
      ) {
        return state;
      }
      return next;
    }),

  updateConversationModelInfoInLists: (conversationId, modelInfo) => {
    if (!modelInfo) return;
    set((state) => {
      const patch = (list: Conversation[]) => {
        if (!list.some((c) => c.id === conversationId)) return list;
        return list.map((c) =>
          c.id === conversationId ? { ...c, modelInfo } : c
        );
      };
      const nextC = patch(state.conversations);
      const nextS = patch(state.sharedConversations);
      const nextA = patch(state.agentConversations);
      if (
        nextC === state.conversations &&
        nextS === state.sharedConversations &&
        nextA === state.agentConversations
      ) {
        return state;
      }
      return {
        conversations: nextC,
        sharedConversations: nextS,
        agentConversations: nextA,
      };
    });
  },

  removeConversation: (conversationId, options) => {
    const forgetUnread = !options?.keepUnread && get().unreadConversationIds.has(conversationId);
    set((state) => ({
      conversations: state.conversations.filter((c) => c.id !== conversationId),
      sharedConversations: state.sharedConversations.filter((c) => c.id !== conversationId),
      agentConversations: state.agentConversations.filter((c) => c.id !== conversationId),
      agentSharedConversations: state.agentSharedConversations.filter((c) => c.id !== conversationId),
      projectRail: patchProjectRail(state.projectRail, (rows) => rows.filter((c) => c.id !== conversationId)),
      moreChats: patchMoreChatsRows(state.moreChats, (rows) => rows.filter((c) => c.id !== conversationId)),
      ...(forgetUnread ? { unreadConversationIds: withoutId(state.unreadConversationIds, conversationId) } : {}),
    }));
    if (forgetUnread) forgetUnreadConversation(getCurrentUserId(), conversationId);
    chatExtension.conversationRemoved(conversationId);
  },

  snapshotRailRows: (conversationId) => {
    const state = get();
    const places = RAIL_LISTS.flatMap((list) => {
      const index = state[list].findIndex((c) => c.id === conversationId);
      return index < 0 ? [] : [{ list, index, row: state[list][index] }];
    });
    const { projectRail: rail } = state;
    const section = rail
      ? (Object.keys(rail.lists) as ProjectConversationSection[]).find((s) => rail.lists[s].rows.some((c) => c.id === conversationId))
      : undefined;
    const rows = rail && section ? rail.lists[section].rows : NO_RAIL_ROWS;
    const index = rows.findIndex((c) => c.id === conversationId);
    return {
      conversationId,
      places,
      ...(rail && section ? { projectPlace: { projectId: rail.projectId, section, index, row: rows[index] } } : {}),
      agentId: state.agentConversationsAgentId,
    };
  },

  restoreRailRows: ({ conversationId, places, projectPlace, agentId }) =>
    set((state) => {
      const patch: Partial<Record<RailList, Conversation[]> & Pick<ChatState, 'projectRail'>> = {};
      const { projectRail: rail } = state;
      if (projectPlace && rail?.projectId === projectPlace.projectId && !projectRailRows(rail).some((c) => c.id === conversationId)) {
        const list = rail.lists[projectPlace.section];
        const rows = [...list.rows];
        rows.splice(Math.min(projectPlace.index, rows.length), 0, projectPlace.row);
        patch.projectRail = { ...rail, lists: { ...rail.lists, [projectPlace.section]: { ...list, rows } } };
      }
      for (const { list, index, row } of places) {
        const agentList = list === 'agentConversations' || list === 'agentSharedConversations';
        if ((agentList && state.agentConversationsAgentId !== agentId) || state[list].some((c) => c.id === conversationId)) {
          continue;
        }
        const rows = [...state[list]];
        rows.splice(Math.min(index, rows.length), 0, row);
        patch[list] = rows;
      }
      return patch;
    }),

  insertConversationRow: (conversation, list) =>
    set((state) => {
      const rows = state[list].filter((c) => c.id !== conversation.id);
      const rank = (c: Conversation) => (c.isPinned === true ? 0 : 1);
      const activity = getConversationLastActivityMs(conversation);
      const at = rows.findIndex(
        (c) => rank(c) > rank(conversation) || (rank(c) === rank(conversation) && getConversationLastActivityMs(c) <= activity),
      );
      rows.splice(at < 0 ? rows.length : at, 0, conversation);
      return { [list]: rows };
    }),

  markConversationUnread: (conversationId) => {
    if (!get().unreadConversationIds.has(conversationId)) {
      set((state) => {
        const next = new Set(state.unreadConversationIds);
        next.add(conversationId);
        return { unreadConversationIds: next };
      });
    }
    // Written even when already unread, which refreshes how long it is kept.
    rememberUnreadConversation(getCurrentUserId(), conversationId);
  },

  markConversationRead: (conversationId) => {
    if (!get().unreadConversationIds.has(conversationId)) return;
    set((state) => ({ unreadConversationIds: withoutId(state.unreadConversationIds, conversationId) }));
    forgetUnreadConversation(getCurrentUserId(), conversationId);
  },

  hydrateUnreadConversations: (userId) => {
    const stored = loadUnreadConversationIds(userId);
    // Chats flagged before this ran belong to the same person on a first hydrate;
    // after a switch to someone else they must not carry over.
    const keepCurrent = unreadOwnerId === null || unreadOwnerId === userId;
    unreadOwnerId = userId;
    set((state) => {
      const next = new Set(stored);
      if (keepCurrent) state.unreadConversationIds.forEach((id) => next.add(id));
      const unchanged = next.size === state.unreadConversationIds.size
        && [...next].every((id) => state.unreadConversationIds.has(id));
      return unchanged ? state : { unreadConversationIds: next };
    });
  },

  renameConversation: (conversationId, newTitle) =>
    set((state) => ({
      conversations: state.conversations.map((c) =>
        c.id === conversationId ? { ...c, title: newTitle } : c
      ),
      sharedConversations: state.sharedConversations.map((c) =>
        c.id === conversationId ? { ...c, title: newTitle } : c
      ),
      agentConversations: state.agentConversations.map((c) =>
        c.id === conversationId ? { ...c, title: newTitle } : c
      ),
      agentSharedConversations: state.agentSharedConversations.map((c) =>
        c.id === conversationId ? { ...c, title: newTitle } : c
      ),
      projectRail: patchProjectRail(state.projectRail, (rows) =>
        rows.map((c) => (c.id === conversationId ? { ...c, title: newTitle } : c))
      ),
      moreChats: patchMoreChatsRows(state.moreChats, (rows) =>
        rows.map((c) => (c.id === conversationId ? { ...c, title: newTitle } : c))
      ),
      // The open chat's header reads this when no loaded list holds the chat.
      slots: Object.fromEntries(
        Object.entries(state.slots).map(([id, slot]) => [
          id,
          slot.convId === conversationId ? { ...slot, conversationTitle: newTitle } : slot,
        ])
      ),
    })),

  bumpConversationsVersion: () => {
    set((state) => ({ conversationsVersion: state.conversationsVersion + 1 }));
    revalidateSwrNamespace(SWR_NS.conversationLists);
  },

  clearSidebarLists: () =>
    set((state) => ({
      conversations: [],
      sharedConversations: [],
      pagination: null,
      sharedPagination: null,
      isConversationsLoading: false,
      conversationsError: null,
      conversationsLoadedAt: null,
      isMoreChatsPanelOpen: false,
      moreChatsSectionType: null,
      moreChatsProjectId: null,
      moreChats: closedMoreChats(state.moreChats),
      moreChatsSearch: '',
      agentConversations: [],
      agentSharedConversations: [],
      agentConversationsAgentId: null,
      agentConversationsPagination: null,
      agentConversationsError: null,
      isAgentConversationsLoading: false,
      isAgentMoreChatsPanelOpen: false,
      agentMoreChatsPagination: null,
      projectRail: null,
      projects: [],
      projectsError: null,
      isProjectsLoading: false,
      projectsLoadedAt: null,
    })),

  // ── Project actions ──────────────────────────────────────────────

  setProjects: (projects) => set({ projects }),
  setIsProjectsLoading: (loading) => set({ isProjectsLoading: loading }),
  setProjectsError: (error) => set({ projectsError: error }),

  upsertProjectInList: (project) =>
    set((state) => {
      const exists = state.projects.some((p) => p._id === project._id);
      return {
        projects: exists
          ? state.projects.map((p) => (p._id === project._id ? project : p))
          : [project, ...state.projects],
      };
    }),

  removeProjectFromList: (projectId) =>
    set((state) => ({
      projects: state.projects.filter((p) => p._id !== projectId),
    })),

  bumpProjectsVersion: () =>
    set((state) => ({ projectsVersion: state.projectsVersion + 1 })),

  setProjectRail: (rail) => set({ projectRail: rail }),

  setActiveProjectId: (projectId) =>
    set((state) => ({
      activeProjectId: projectId,
      // Not on null: the address names the new chat's project a moment before the page shows it.
      ...(projectId !== null && projectId !== state.onlyMeChatIn ? { onlyMeChatIn: null } : {}),
    })),

  chatProjectNotLearnt: (conversationId, open) =>
    set((state) => {
      let slots = state.slots;
      for (const [id, slot] of Object.entries(state.slots)) {
        if (slot.convId === conversationId) slots = { ...slots, [id]: { ...slot, conversationProjectFailedOpen: open } };
      }
      return slots === state.slots ? state : { slots };
    }),

  confirmChatProject: (conversationId, projectId, open) =>
    set((state) => ({ slots: withChatProject(state.slots, conversationId, projectId, open) })),

  moveConversationToProject: (conversationId, projectId) =>
    set((state) => {
      movedHere.set(conversationId, whereAsked());
      const patch = (c: Conversation): Conversation =>
        c.id === conversationId ? { ...c, projectId: projectId ?? undefined } : c;
      return {
        conversations: state.conversations.map(patch),
        agentConversations: state.agentConversations.map(patch),
        // An open copy of the chat follows the move, so the page does not put it back in the project it left.
        slots: withChatProject(state.slots, conversationId, projectId, currentOpenSeq()),
      };
    }),

  setConversationPinned: (conversationId, pinned) => {
    const before = get();
    const unpinnedId = pinned ? undefined : conversationId;
    set((state) => {
      // A chat pinned from More that the rail's page does not list joins the rail's list it belongs to, so the rail
      // shows it now, as the server's next read would.
      const fromMore = pinned ? moreRowMissingFromRail(state, conversationId) : null;
      const updated = withPinned(
        fromMore?.list === 'conversations' ? [...state.conversations, fromMore.row] : state.conversations,
        conversationId,
        pinned,
      );
      const shared = withPinned(
        fromMore?.list === 'sharedConversations' ? [...state.sharedConversations, fromMore.row] : state.sharedConversations,
        conversationId,
        pinned,
      );
      const moreChats = patchMoreChatsRows(state.moreChats, (rows) => {
        const next = withPinned(rows, conversationId, pinned);
        return next === rows ? rows : inServerOrder(next);
      });
      if (updated === state.conversations && shared === state.sharedConversations && moreChats === state.moreChats) {
        return state;
      }
      return {
        conversations: updated === state.conversations ? state.conversations : orderPinnedFirst(updated, unpinnedId),
        sharedConversations: shared === state.sharedConversations ? state.sharedConversations : orderPinnedFirst(shared, unpinnedId),
        moreChats,
      };
    });
    const after = get();
    return () => {
      const now = get();
      // Lists that changed meanwhile (a refetch, another row's pin) keep their order; only this row's pin is put back.
      if (now.conversations !== after.conversations || now.sharedConversations !== after.sharedConversations || now.moreChats !== after.moreChats) {
        now.setConversationPinned(conversationId, !pinned);
        return;
      }
      set({ conversations: before.conversations, sharedConversations: before.sharedConversations, moreChats: before.moreChats });
    };
  },

  addPendingConversation: (slotId) =>
    set((state) => ({
      pendingConversations: {
        ...state.pendingConversations,
        [slotId]: {
          slotId,
          title: null,
          isGenerating: true,
          createdAt: Date.now(),
        },
      },
    })),

  updatePendingConversationTitle: (slotId, title) =>
    set((state) => {
      const existing = state.pendingConversations[slotId];
      if (!existing) return state;
      return {
        pendingConversations: {
          ...state.pendingConversations,
          [slotId]: { ...existing, title },
        },
      };
    }),

  resolvePendingConversation: (slotId, conversation, options) =>
    set((state) => {
      const { [slotId]: _removed, ...remaining } = state.pendingConversations;
      const slotForPending = state.slots[slotId];
      const isAgentStream =
        options?.isAgentStream ??
        Boolean(slotForPending?.threadAgentId);
      const isProjectScoped =
        Boolean(slotForPending?.projectId) || Boolean(conversation.projectId);

      const nextMain =
        isAgentStream || isProjectScoped
          ? state.conversations
          : [conversation, ...state.conversations.filter((c) => c.id !== conversation.id)];
      const nextAgent = isAgentStream
        ? [conversation, ...state.agentConversations.filter((c) => c.id !== conversation.id)]
        : state.agentConversations;
      const nextNewlyResolved = new Set(state.newlyResolvedIds);
      nextNewlyResolved.add(conversation.id);
      return {
        pendingConversations: remaining,
        conversations: nextMain,
        agentConversations: nextAgent,
        newlyResolvedIds: nextNewlyResolved,
        ...(isProjectScoped ? { projectsVersion: state.projectsVersion + 1 } : {}),
      };
    }),

  clearNewlyResolvedId: (conversationId) =>
    set((state) => {
      if (!state.newlyResolvedIds.has(conversationId)) return state;
      const next = new Set(state.newlyResolvedIds);
      next.delete(conversationId);
      return { newlyResolvedIds: next };
    }),

  clearPendingConversation: (slotId) =>
    set((state) => {
      const { [slotId]: _removed, ...remaining } = state.pendingConversations;
      return { pendingConversations: remaining };
    }),

  // ── URL sync ─────────────────────────────────────────────────────

  setHasConsumedUrlNavigation: (consumed) => set({ hasConsumedUrlNavigation: consumed }),



  // ── Settings actions ─────────────────────────────────────────────

  setPreviewFile: (file) =>
    set((state) => {
      const held = state.previewFile?.lease;
      if (held && held !== file?.lease) held.release();
      return { previewFile: file };
    }),

  setPreviewMode: (mode) => set({ previewMode: mode }),

  setExpansionViewMode: (mode) => set({ expansionViewMode: mode }),

  clearPreview: () =>
    set((state) => {
      if (state.previewFile?.lease) {
        state.previewFile.lease.release();
      } else if (state.previewFile?.url?.startsWith('blob:')) {
        URL.revokeObjectURL(state.previewFile.url);
      }
      return { previewFile: null, previewMode: 'sidebar' };
    }),

  setMode: (mode) => set((state) => ({
    settings: { ...state.settings, mode },
  })),

  setQueryMode: (queryMode) =>
    set((state) => ({
      settings: {
        ...state.settings,
        queryMode,
        ...(queryMode === 'web-search' ? { filters: { apps: [], kb: [] } } : {}),
      },
    })),

  setAgentStrategy: (agentStrategy) => set((state) => ({
    settings: { ...state.settings, agentStrategy },
  })),

  setFilters: (filters) => set((state) => ({
    settings: { ...state.settings, filters },
  })),

  setSelectedModelForCtx: (ctxKey, model) => set((state) => ({
    settings: {
      ...state.settings,
      selectedModels: { ...state.settings.selectedModels, [ctxKey]: model },
    },
  })),

  setDefaultModelForCtx: (ctxKey, model) => set((state) => ({
    settings: {
      ...state.settings,
      defaultModels: { ...state.settings.defaultModels, [ctxKey]: model },
    },
  })),

  setAvailableModelsForCtx: (ctxKey, models) => set((state) => ({
    settings: {
      ...state.settings,
      availableModels: {
        ...state.settings.availableModels,
        [ctxKey]: { models, fetchedAt: Date.now() },
      },
    },
  })),

  // Not persisted: a pick kept across sessions outlived the reason for it and
  // hid the model's and the agent's defaults.
  setReasoningEffortForCtx: (ctxKey, effort) => set((state) => ({
    settings: {
      ...state.settings,
      reasoningEffort: { ...state.settings.reasoningEffort, [ctxKey]: effort },
    },
  })),

  setAgentDefaultReasoningEffort: (ctxKey: string, effort: import('./types').ReasoningEffort | null) => set((state) => ({
    settings: {
      ...state.settings,
      agentDefaultReasoningEffort: {
        ...state.settings.agentDefaultReasoningEffort,
        [ctxKey]: effort,
      },
    },
  })),

  setNewHarness: (enabled) => set((state) => {
    lsSetNewHarness(enabled);
    return { settings: { ...state.settings, newHarness: enabled } };
  }),
  setNewChatDefaultModel: (model) => set((state) => ({
    settings: { ...state.settings, newChatDefaultModel: model },
  })),

  setAgentCapabilities: (caps) => set((state) => {
    const next: AgentCapabilities = { ...state.settings.agentCapabilities, ...caps };
    lsSetAgentCapabilities(next);
    return { settings: { ...state.settings, agentCapabilities: next } };
  }),

  restoreScopedAgentCapabilities: (agentId) => set((state) =>
    state.scopedAgentCapabilities[agentId]
      ? state
      : { scopedAgentCapabilities: { ...state.scopedAgentCapabilities, [agentId]: lsGetAgentCapabilities(agentId) } },
  ),

  setScopedAgentCapabilities: (agentId, caps) => set((state) => {
    const current: AgentCapabilities = state.scopedAgentCapabilities[agentId]
      ?? lsGetAgentCapabilities(agentId);
    const next: AgentCapabilities = { ...current, ...caps };
    lsSetAgentCapabilities(next, agentId);
    return {
      scopedAgentCapabilities: { ...state.scopedAgentCapabilities, [agentId]: next },
    };
  }),

  // ── Search actions ──────────────────────────────────────────────

  setSearchResults: (results, searchId, query, responseMeta = null) =>
    set({
      searchResults: results,
      searchId,
      searchQuery: query,
      searchResponseMeta: (responseMeta as Record<string, unknown> | null) ?? null,
      searchError: null,
    }),

  setIsSearching: (loading) =>
    set((state) => ({
      isSearching: loading,
      searchResponseMeta: loading ? null : state.searchResponseMeta,
    })),

  setSearchError: (error) =>
    set((state) => ({
      searchError: error,
      searchResponseMeta: error ? null : state.searchResponseMeta,
    })),

  clearSearchResults: () =>
    set({
      searchResults: [],
      searchQuery: '',
      isSearching: false,
      searchId: null,
      searchError: null,
      searchResponseMeta: null,
    }),

  // ── Cache ────────────────────────────────────────────────────────

  setCollectionNamesCache: (cache) =>
    set((state) => ({
      collectionNamesCache: { ...state.collectionNamesCache, ...cache },
    })),

  // Field by field: writers know different things about a node (its place, its file type),
  // and one leaving a field out must not erase what another wrote.
  setCollectionMetaCache: (cache) =>
    set((state) => {
      const next = { ...state.collectionMetaCache };
      for (const [id, meta] of Object.entries(cache)) {
        const defined = Object.fromEntries(Object.entries(meta).filter(([, value]) => value !== undefined));
        next[id] = { ...next[id], ...defined } as CollectionMeta;
      }
      return { collectionMetaCache: next };
    }),

  // ── Reset ────────────────────────────────────────────────────────

  reset: () => {
    // Abort all in-flight streams before resetting
    const { slots } = get();
    for (const slot of Object.values(slots)) {
      slot.abortController?.abort();
    }
    get().previewFile?.lease?.release();
    unreadOwnerId = null;
    // The capability toggles are a device setting kept in localStorage; the
    // snapshot taken at module load may be older than what was chosen since.
    set({ ...initialState, settings: { ...initialState.settings, agentCapabilities: lsGetAgentCapabilities() } });
  },
})));

/**
 * Every selector of the app runs on every change of the store, and each row of a chat holds dozens of them: with a few
 * hundred messages loaded, one more word of an answer cost tens of milliseconds, and the page stuttered under a reader's
 * scroll. So the words of an answer are told only to what draws them (`useStreamedSlot`), and to who asks the store
 * itself (`getState`, `subscribe`).
 */
selectors.subscribe = (listener) =>
  useChatStore.subscribe((state, prev) => {
    if (state.slots === prev.slots || !streamedSlots.has(state.slots)) listener(state, prev);
  });

/** Follows what an answer being written changes in its slot (`STREAMED_FIELDS`), which `useChatStore(selector)` is not told of. */
export function useStreamedSlot<T>(selector: (state: ChatState) => T): T {
  return useStore(useChatStore, selector);
}

// Electron signs out without a page load: a stream or list left from the last
// user must not reach the next one's chats.
onSessionEnd(() => useChatStore.getState().reset());

/**
 * Sentinel context key for the non-agent (Assistant) chat. Using a Unicode
 * private-use sentinel avoids collision with any real agent id.
 */
export const ASSISTANT_CTX = '__assistant__';

/** Build the context key from an (effective) agent id or null. */
export const ctxKeyFromAgent = (agentId: string | null | undefined): string =>
  agentId && agentId.trim() ? agentId : ASSISTANT_CTX;

/**
 * Resolve the model that should be used for `ctxKey`: the user's selection
 * if present, else the context default. Reads the current store snapshot.
 */
export function getEffectiveModel(
  ctxKey: string,
): import('./types').ModelOverride | null {
  const state = useChatStore.getState();
  const { selectedModels, defaultModels, newChatDefaultModel } = state.settings;
  const selected = selectedModels[ctxKey];
  if (selected) return selected;
  // Only a new assistant chat opens on it; a project keeps its concrete model.
  if (ctxKey === ASSISTANT_CTX && newChatDefaultModel && !state.projectScope) {
    return newChatDefaultModel;
  }
  return defaultModels[ctxKey] ?? null;
}

/**
 * Whether `model` is flagged `isReasoning` in the model catalog fetched for
 * `ctxKey`. Used to gate sending an agent's default effort and the picker's
 * displayed default — sending an effort value for a non-reasoning model is
 * harmless server-side (the LLM factory ignores it), but omitting it keeps
 * outgoing payloads clean for models that don't support the concept at all.
 */
export function isModelReasoningCapable(
  ctxKey: string,
  model: import('./types').ModelOverride | null,
): boolean {
  if (!model) return false;
  const models = useChatStore.getState().settings.availableModels[ctxKey]?.models ?? [];
  return Boolean(
    models.find((m) => m.modelKey === model.modelKey && m.modelName === model.modelName)
      ?.isReasoning,
  );
}

/** Whether `model` is a self-hosted (`locality: 'local'`) model in `ctxKey`'s list: it thinks only when an effort is chosen. */
export function isModelLocal(ctxKey: string, model: import('./types').ModelOverride | null): boolean {
  if (!model) return false;
  const models = useChatStore.getState().settings.availableModels[ctxKey]?.models ?? [];
  return (
    models.find((m) => m.modelKey === model.modelKey && m.modelName === model.modelName)?.locality === 'local'
  );
}

/**
 * The model's own default reasoning effort for `model` in `ctxKey`'s list, or
 * `null` when none is stored.
 */
export function getModelDefaultReasoningEffort(
  ctxKey: string,
  model: import('./types').ModelOverride | null,
): import('./types').ModelEffort | null {
  if (!model) return null;
  const models = useChatStore.getState().settings.availableModels[ctxKey]?.models ?? [];
  const match = models.find((m) => m.modelKey === model.modelKey && m.modelName === model.modelName);
  return match ? modelEffort(match) : null;
}

/**
 * The agent-configured default reasoning effort for `ctxKey`, populated when
 * `fetchModelsForContext` loads an agent's config. Returns `null` when the
 * context is the universal assistant or the agent has no default configured.
 */
export function getAgentDefaultReasoningEffort(
  ctxKey: string,
): import('./types').ReasoningEffort | null {
  return useChatStore.getState().settings.agentDefaultReasoningEffort[ctxKey] ?? null;
}

/**
 * Effort to put on a chat request for `model` in `ctxKey`: the user's pick,
 * else the agent default for a reasoning model, else none (backend default).
 */
export function getRequestReasoningEffort(
  ctxKey: string,
  model: import('./types').ModelOverride | null,
): import('./types').ReasoningEffort | null {
  // Off in Labs: send none; the server applies the agent's or the model's own effort.
  if (!selectReasoningEffortChoiceEnabled(useFeatureFlagsStore.getState())) return null;
  const catalog = useChatStore.getState().settings.availableModels[ctxKey]?.models;
  // Effort belongs to configured models; an edition entry sends none.
  if (
    model &&
    catalog &&
    !catalog.some((m) => m.modelKey === model.modelKey && m.modelName === model.modelName)
  ) {
    return null;
  }
  const picked = useChatStore.getState().settings.reasoningEffort[ctxKey] ?? null;
  return picked ?? (isModelReasoningCapable(ctxKey, model) ? getAgentDefaultReasoningEffort(ctxKey) : null);
}

// ── Store-write diff subscriber (debug only) ────────────────────
// Logs which top-level fields changed per set() call. This lets us
// correlate store writes with component re-renders in the debug output.
if (typeof window !== 'undefined') {
  // debugLog imported at top of file
  const trackedFields = [
    'slots', 'activeSlotId', 'conversations', 'sharedConversations',
    'isConversationsLoading', 'conversationsError', 'pagination',
    'pendingConversations', 'isMoreChatsPanelOpen', 'moreChatsSectionType', 'moreChatsProjectId', 'moreChats',
    'agentSidebarAgentId', 'agentConversations', 'agentConversationsPagination',
    'projectRail', 'isAgentConversationsLoading', 'agentConversationsError', 'isAgentMoreChatsPanelOpen', 'agentMoreChatsPagination',
    'agentStreamTools',
    'agentToolCatalogFullNames',
    'agentChatConnectors',
    'agentChatKbIds',
    'agentKnowledgeCollectionRows',
    'agentChatToolGroups',
    'agentChatMcpGroups',
    'agentKnowledgeDefaults',
    'agentKnowledgeScope',
    'agentContextDisplayName',
    'agentContextAccess',
    'projectScope',
    'projectKnowledgeScope',
    'projectStreamTools',
    'universalAgentStreamTools',
    'universalAgentToolCatalogFullNames',
    'universalAgentToolGroups',
    'universalAgentToolsLoading',
    'universalAgentToolsError',
    'universalAgentMcpCatalogFullNames',
    'universalAgentMcpGroups',
    'universalAgentMcpLoading',
    'universalAgentMcpError',
    'settings', 'previewFile', 'previewMode', 'expansionViewMode',
    'scopedAgentCapabilities',
    'collectionNamesCache', 'collectionMetaCache', 'conversationsVersion',
    'searchResults', 'searchQuery', 'searchId', 'isSearching', 'searchError',
  ] as const;

  useChatStore.subscribe((state, prev) => {
    const changed: string[] = [];
    for (const field of trackedFields) {
      if (!Object.is((state as unknown as Record<string, unknown>)[field], (prev as unknown as Record<string, unknown>)[field])) {
        changed.push(field);
      }
    }
    if (changed.length > 0) {
      debugLog.storeWrite(changed);
    }
  });
}
