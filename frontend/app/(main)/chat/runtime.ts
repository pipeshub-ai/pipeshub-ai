/**
 * External Store Runtime bridge for assistant-ui.
 *
 * Provides:
 * 1. `buildExternalStoreConfig(activeSlotId)` — returns the config object
 *    consumed by `useExternalStoreRuntime`. Reads `messages` and `isRunning`
 *    from the active slot; wires `onNew` and `onCancel` to streaming.ts.
 *
 * 2. `loadHistoricalMessages()` — transforms backend ConversationMessage[]
 *    into ThreadMessageLike[] (used when initializing a slot).
 */

import { runOutcome } from './run-outcome';
import { runFailureWords } from './run-failure-words';
import { i18n } from '@/lib/i18n';
import type { ExternalStoreAdapter } from '@assistant-ui/react';
import type { ThreadMessageLike } from '@assistant-ui/react';
import { useChatStore, ctxKeyFromAgent, getEffectiveModel, getRequestReasoningEffort, assistantStreamTools, chatSwitches, projectOfChat } from './store';
import { streamMessageForSlot, cancelStreamForSlot } from './streaming';
import { showRemoteRunInProgressToast } from './utils/remote-run-toast';
import { fetchModelsForContext } from './utils/fetch-models-for-context';
import {
  buildAssistantApiFilters,
  buildStreamRequestModeFields,
  type AppliedFilterNode,
  type AppliedFilters,
  type AttachmentRef,
  type AskUserQuestionAnswer,
  type AskUserQuestionPayload,
  type ChatCollectionAttachment,
  type ChatKnowledgeFilters,
  type ChatSettings,
  type ChatSlot,
  type ConversationMessage,
  type MessagePart,
  type PendingAskUserQuestion,
  type StreamChatRequest,
  type ToolApprovalAnswer,
} from './types';
import { withoutFailedTurn } from './components/message-area/message-pairs';
import { isPlainChat, nothingOpenIn, nothingOpenText, openTurnScope, sayNothingOpen, withoutClosedSources } from './utils/open-scope';
import { giveBackText, giveBackWithFiles } from './utils/queued-send';
import { hasAnyFilter, openSources, SELECTION_KEYS } from './utils/tree-selection';
import { withMentionedIds } from './utils/node-mentions';
import {
  composerFiltersOffered,
  composerKeyFor,
  toApiFilters,
  toAppliedFilters,
  turnComposerScope,
  useComposerFiltersStore,
} from './stores/composer-filters-store';
import {
  buildCitationMapsFromApi,
} from './components/message-area/response-tabs/citations';
import { getClientTimezone, getClientCurrentTime } from './utils/client-time';
import { chatHarnessField, turnHarnessChoice } from './assistant-harness';
import { bareToolFullName } from './tool-groups';
import {
  answersFor,
  hasUnansweredQuestions,
  mergeAskUserQuestionPayloads,
  parseAnswerMessage,
} from './components/message-area/ask-user-question-card';
import { appendResumeParts, settledSteps, withQuestionOnAsk } from './utils/tool-display';
import { answerErrorText, isCutOffAnswer } from './harness-errors';
import { withErrorDetail } from './error-detail';
import type { ChatStreamErrorInfo } from './stream-error';
import { toSentCommand } from './commands';
import { isToolApprovalResumeQuery } from './tool-approval';
import { heldRepository, useRepositoryStore } from './repository-store';
import { turnGatesField, useRunGatesStore } from './run-gates';
import {
  applyCompareToRequest,
  onPrimarySettled,
  settleBeforeSend,
} from './compare/compare-controller';
import { compareModelForSlot } from './compare/compare-store';
import type { ThreadOwner } from './hooks/use-thread-owner';
import { chatExtension, requestExtras } from '@/config';
import type { HistoryLoadOptions, RowCustom } from './chat-extension';
import { parseUnavailableTools } from './unavailable-tools';
import { ANSWER_FAILED } from './stream-error';
import { resendApplied, resendScope, withoutClosedPick } from './utils/restore-applied-filters';
import { getCurrentUserId } from './utils/current-user-id';

/** Non-empty query required by the chat API when the user sends attachments only (matches Slack bot). */
export const ATTACHMENT_ONLY_STREAM_QUERY = 'See below attached file(s).';

/** Prefer the `isFinal` text part from the transcript over `msg.content`.
 * Handles pre-fix conversations where `content` had narration mixed in,
 * and guards against backend regressions. Mirrors Python's extraction in
 * `AnswerFinalizer._run_success_path` (respond.py). */
export const EMPTY_ANSWER_FALLBACK =
  "I wasn't able to generate a response. Please try rephrasing.";

export function isUsableFollowUpText(text: string | undefined): boolean {
  const t = (text ?? '').trim();
  return t.length > 0 && t !== EMPTY_ANSWER_FALLBACK;
}

export function extractFinalAnswer(
  parts: ConversationMessage['parts'],
  fallback: string,
): string {
  if (!parts?.length) return fallback;
  for (let i = parts.length - 1; i >= 0; i--) {
    const p = parts[i];
    if (p.type === 'text' && p.isFinal && p.content) {
      return p.content;
    }
  }
  return fallback;
}

/**
 * Extract text content from assistant-ui message content
 */
function extractTextContent(content: ThreadMessageLike['content']): string {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  return content
    .filter(
      (part): part is { type: 'text'; text?: string } =>
        typeof part === 'object' && part !== null && 'type' in part && part.type === 'text'
    )
    .map((part) => (typeof part.text === 'string' ? part.text : ''))
    .join('');
}

/** Plain text of a thread message (used by streaming + message list). */
export function getThreadMessagePlainText(message: ThreadMessageLike): string {
  return extractTextContent(message.content);
}

/** KB collections attached on send (see chat input metadata). */
function readKbCollectionsFromMessage(
  message: ThreadMessageLike
): ChatCollectionAttachment[] | undefined {
  const raw = message.metadata?.custom?.collections;
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const out: ChatCollectionAttachment[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const id = (item as { id?: unknown }).id;
    if (typeof id !== 'string') continue;
    const name = (item as { name?: unknown }).name;
    const kindRaw = (item as { kind?: unknown }).kind;
    const kind =
      kindRaw === 'recordGroup' || kindRaw === 'collectionRoot'
        ? kindRaw
        : undefined;
    out.push({
      id,
      name: typeof name === 'string' ? name : '',
      ...(kind ? { kind } : {}),
    });
  }
  return out.length > 0 ? out : undefined;
}

/** The record groups, folders and records the composer has selected. */
function selectionBelowAppLevel(
  settings: ChatSettings
): Pick<ChatKnowledgeFilters, 'recordGroups' | 'records' | 'recordsExact'> {
  return {
    recordGroups: [...(settings.filters.recordGroups ?? [])],
    records: [...(settings.filters.records ?? [])],
    ...(settings.filters.recordsExact?.length ? { recordsExact: [...settings.filters.recordsExact] } : {}),
  };
}

/** Mirrors chat-send scope resolution from the last user message that carried KB attachments. */
function resolveAssistantFiltersFromSlot(
  slot: { messages: ThreadMessageLike[] },
  settings: ChatSettings
): ChatKnowledgeFilters {
  const storeApps = settings.filters.apps ?? [];
  const storeKb = settings.filters.kb ?? [];
  for (let i = slot.messages.length - 1; i >= 0; i -= 1) {
    const m = slot.messages[i];
    if (m.role !== 'user') continue;
    const msgCollections = readKbCollectionsFromMessage(m);
    if (msgCollections && msgCollections.length > 0) {
      const msgRootIds = msgCollections
        .filter((c) => (c.kind ?? 'collectionRoot') !== 'recordGroup')
        .map((c) => c.id);
      const msgKbIds = msgCollections.filter((c) => c.kind === 'recordGroup').map((c) => c.id);
      return {
        apps: [...new Set([...storeApps, ...msgRootIds])],
        kb: [...msgKbIds],
        ...selectionBelowAppLevel(settings),
      };
    }
  }
  return { apps: [...storeApps], kb: [...storeKb], ...selectionBelowAppLevel(settings) };
}

/**
 * Resolve KB/app filters for a chat POST — either from the outgoing composer message
 * (normal send) or from the latest prior user turn that carried attachments (questionnaire submit).
 */
export function resolveAssistantFiltersForChatSubmit(
  slot: { messages: ThreadMessageLike[] },
  settings: ChatSettings,
  outgoingMessage?: ThreadMessageLike
): ChatKnowledgeFilters {
  const storeApps = settings.filters.apps ?? [];
  const storeKb = settings.filters.kb ?? [];

  if (outgoingMessage) {
    const msgCollections = readKbCollectionsFromMessage(outgoingMessage);
    if (msgCollections && msgCollections.length > 0) {
      const msgRootIds = msgCollections
        .filter((c) => (c.kind ?? 'collectionRoot') !== 'recordGroup')
        .map((c) => c.id);
      const msgKbIds = msgCollections.filter((c) => c.kind === 'recordGroup').map((c) => c.id);
      return {
        apps: [...new Set([...storeApps, ...msgRootIds])],
        kb: [...msgKbIds],
        ...selectionBelowAppLevel(settings),
      };
    }
    return { apps: [...storeApps], kb: [...storeKb], ...selectionBelowAppLevel(settings) };
  }

  return resolveAssistantFiltersFromSlot(slot, settings);
}

type ComposerPicks = Pick<
  ReturnType<typeof useChatStore.getState>,
  | 'addressProjectId'
  | 'projectScope'
  | 'projectKnowledgeScope'
  | 'projectKnowledgeScopeRestoredFor'
  | 'projectStreamTools'
  | 'universalAgentStreamTools'
  | 'universalAgentToolCatalogFullNames'
  | 'agentStreamTools'
  | 'agentToolCatalogFullNames'
  | 'agentKnowledgeScope'
  | 'agentKnowledgeDefaults'
  | 'settings'
>;

/**
 * What the composer had picked when a question was sent, if its chat, agent or project was left before it could go
 * out: leaving clears the picks, and nothing picked means everything. Undefined while the chat is still open. The
 * project the address named goes with them: while a chat's own is not known, its switches are that project's.
 */
function picksLeftBehind(
  slotId: string,
  asked: ReturnType<typeof useChatStore.getState>,
  agentId: string | null
): ComposerPicks | undefined {
  const now = useChatStore.getState();
  const projectOf = (state: ComposerPicks) => state.projectScope?.projectId ?? state.projectKnowledgeScopeRestoredFor;
  const project = projectOf(asked);
  const slot = now.slots[slotId];
  const sameAgent = !slot || (effectiveAgentIdForSlot(slot) ?? null) === agentId;
  const { addressProjectId } = asked;
  const samePlace = now.addressProjectId === addressProjectId && (!project || projectOf(now) === project);
  if (now.activeSlotId === slotId && sameAgent && samePlace) return undefined;
  return {
    addressProjectId,
    projectScope: asked.projectScope,
    projectKnowledgeScope: asked.projectKnowledgeScope,
    projectKnowledgeScopeRestoredFor: asked.projectKnowledgeScopeRestoredFor,
    projectStreamTools: asked.projectStreamTools,
    universalAgentStreamTools: asked.universalAgentStreamTools,
    universalAgentToolCatalogFullNames: asked.universalAgentToolCatalogFullNames,
    agentStreamTools: asked.agentStreamTools,
    agentToolCatalogFullNames: asked.agentToolCatalogFullNames,
    agentKnowledgeScope: asked.agentKnowledgeScope,
    agentKnowledgeDefaults: asked.agentKnowledgeDefaults,
    settings: { ...now.settings, filters: asked.settings.filters },
  };
}

/** The agent a slot talks to: the thread's own, else the one in the URL. */
function effectiveAgentIdForSlot(slot: ChatSlot): string | undefined {
  const urlParams =
    typeof window !== 'undefined' ? new URLSearchParams(window.location.search) : null;
  const rawUrlAgent = urlParams?.get('agentId');
  const agentIdFromUrl = rawUrlAgent?.trim() || undefined;
  const slotAgent = slot.threadAgentId?.trim() || null;
  return slotAgent ?? agentIdFromUrl ?? undefined;
}

/** The engine `/engine` held for this new chat (CMDUI2): only on the request that creates it, for its own agent. */
function newChatEngineField(convId: string | null, agentId: string | null): Pick<StreamChatRequest, 'codingEngine'> {
  const pending = useChatStore.getState().pendingCodingEngine;
  if (convId || !pending || pending.agentId !== agentId) return {};
  return { codingEngine: pending.engine };
}

/** The repository the picker held for this new chat (WP-26), for the request that creates it. */
export function newChatRepositoryField(convId: string | null, agentId: string | null): Pick<StreamChatRequest, 'repository'> {
  const held = heldRepository(useRepositoryStore.getState().pending, agentId);
  if (convId || !held) return {};
  return { repository: { url: held.url, ...(held.baseRef ? { baseRef: held.baseRef } : {}), toolsetInstanceId: held.toolsetInstanceId } };
}

/**
 * Build the streaming POST body for the given slot (agent vs assistant, filters,
 * tools, model). Used by questionnaire submit and the chat composer bridge.
 *
 * `toolApproval` answers an approval card. Only an agent run can ask, so in an
 * assistant chat the answer goes in Agent mode even if the mode was switched since.
 */
export function buildStreamChatRequestForSlot(
  slotId: string,
  query: string,
  outgoingMessage?: ThreadMessageLike,
  toolApproval?: ToolApprovalAnswer,
  /**
   * `agentMode`: send as agent mode whatever the composer is set to, as an approval answer is. `mentionIds`: the
   * sources the question names, when there is no `outgoingMessage` to say so (a queued question). `resend`: the scope
   * a stored question is asked again with, instead of the composer's. `picks`: used instead of what is picked now.
   * `agentId`: who the question was sent to (null: the assistant), when the address may have changed since.
   */
  options?: {
    agentMode?: boolean;
    mentionIds?: readonly string[];
    resend?: AppliedFilters;
    picks?: ComposerPicks;
    agentId?: string | null;
  }
): StreamChatRequest | null {
  const currentState = { ...useChatStore.getState(), ...options?.picks };
  const currentSlot = currentState.slots[slotId];
  if (!currentSlot) return null;

  const assistantFilters = resolveAssistantFiltersForChatSubmit(
    currentSlot,
    currentState.settings,
    outgoingMessage
  );

  const effectiveAgentId =
    options?.agentId === undefined ? effectiveAgentIdForSlot(currentSlot) : (options.agentId ?? undefined);

  const isUniversalAgentMode =
    !effectiveAgentId &&
    (currentState.settings.queryMode === 'agent' || Boolean(toolApproval) || Boolean(options?.agentMode));
  // Project context is hydrated from the URL/workspace (`useProjectScopeHydration`), the same
  // way `agentId` is read from the URL above. The server re-applies the allow-list regardless.
  const chatProjectId = effectiveAgentId ? null : projectOfChat(currentState, currentSlot);
  // Not the one of a project the chat was just moved out of.
  const projectScope =
    chatProjectId && currentState.projectScope?.projectId === chatProjectId ? currentState.projectScope : null;
  // What was narrowed for the slot's project before this page read that project (handed over by the project page, or
  // restored from the chat's last question): it holds for a question asked meanwhile.
  const pickAhead =
    !effectiveAgentId &&
    !projectScope &&
    Boolean(currentSlot.projectId) &&
    currentState.projectKnowledgeScopeRestoredFor === currentSlot.projectId;
  const projectPicked = projectScope || pickAhead ? currentState.projectKnowledgeScope : null;

  const toolsSel = effectiveAgentId
    ? currentState.agentStreamTools
    : isUniversalAgentMode
      ? assistantStreamTools(currentState, chatProjectId)
      : null;

  const toolCatalog = effectiveAgentId
    ? currentState.agentToolCatalogFullNames
    : projectScope
      ? projectScope.toolCatalogFullNames
      : currentState.universalAgentToolCatalogFullNames;

  const streamTools =
    effectiveAgentId || isUniversalAgentMode
      ? [...new Set((toolsSel === null ? [...toolCatalog] : [...toolsSel]).map(bareToolFullName))]
      : [];

  const modelCtxKey = ctxKeyFromAgent(effectiveAgentId ?? null);
  // A compared slot keeps its own model for card and approval follow-ups, whatever the composer shows.
  const rawModel = compareModelForSlot(slotId) ?? getEffectiveModel(modelCtxKey);
  // No model in the list (yet): the server picks the org's default, or refuses with SETUP_REQUIRED and the setup card.
  const effectiveModel = rawModel ?? { modelKey: '', modelName: '', modelFriendlyName: '' };
  const reasoningEffort = getRequestReasoningEffort(modelCtxKey, effectiveModel);

  const isAgent = Boolean(effectiveAgentId);
  const knowledgeScope = currentState.agentKnowledgeScope;
  const knowledgeDefaults = currentState.agentKnowledgeDefaults;
  const resolvedAgentKnowledge =
    isAgent && knowledgeScope === null ? knowledgeDefaults : knowledgeScope;

  const isWebSearch = currentState.settings.queryMode === 'web-search' && !isUniversalAgentMode;
  const scopedKnowledge = isAgent
    ? resolvedAgentKnowledge
    : !isWebSearch
      ? (projectPicked ?? projectScope?.knowledgeDefaults ?? null)
      : null;
  // The composer lists the project's sources the person can't open; a question never carries their stand-ins.
  const resolvedScopedKnowledge = scopedKnowledge && openSources(scopedKnowledge);

  const pickedFilters: ChatKnowledgeFilters = resolvedScopedKnowledge
    ? {
        apps: resolvedScopedKnowledge.apps.filter(
          (id): id is string => typeof id === 'string' && id.trim().length > 0
        ),
        kb: resolvedScopedKnowledge.kb.filter(
          (id): id is string => typeof id === 'string' && id.trim().length > 0
        ),
        ...(resolvedScopedKnowledge.recordGroups?.length
          ? { recordGroups: [...resolvedScopedKnowledge.recordGroups] }
          : {}),
        ...(resolvedScopedKnowledge.records?.length ? { records: [...resolvedScopedKnowledge.records] } : {}),
        ...(resolvedScopedKnowledge.recordsExact?.length
          ? { recordsExact: [...resolvedScopedKnowledge.recordsExact] }
          : {}),
      }
    : isAgent
      ? { apps: [], kb: [] }
      : withoutClosedPick(buildAssistantApiFilters(assistantFilters));

  // "Answer only from": this conversation's people go with every question until removed, and only
  // where the composer shows them (not in web search, not for an agent with no knowledge to search).
  const composerShown =
    !isWebSearch &&
    composerFiltersOffered({
      isAgent,
      agentKnowledgeDefaults: knowledgeDefaults,
      queryMode: currentState.settings.queryMode,
    });
  const composer = composerShown ? useComposerFiltersStore.getState().get(composerKeyFor(slotId)) : null;
  const composerApi = composer ? toApiFilters(composer) : null;
  const composerApplied = composer ? toAppliedFilters(composer) : {};
  const hasComposerFilters = Object.keys(composerApplied).length > 0;

  const metaCache = currentState.collectionMetaCache;
  // Which nodes the question names with @: they scope this question, and show as chips in it when it is read back.
  const rawMentionIds = options?.mentionIds ?? outgoingMessage?.metadata?.custom?.mentionIds;
  const mentionIds = new Set(
    Array.isArray(rawMentionIds) ? rawMentionIds.filter((id): id is string => typeof id === 'string') : []
  );
  // Named sources join what the chat selected, for this question only. An agent's or a project's own sources that
  // nobody narrowed are not a selection: the question then asks the named ones alone, as it would have before.
  const unnarrowed = isAgent
    ? knowledgeScope === null
    : Boolean(projectScope && !isWebSearch && currentState.projectKnowledgeScope === null);
  // Try again sends a failed question with the scope it was sent with (`retryTurnMessage`), whatever is selected now.
  const stored = options?.resend ?? (outgoingMessage?.metadata?.custom?.resendFilters as AppliedFilters | undefined);
  // A plain chat never sends a source the person can't open any more: its answer would be kept from them too. With
  // nothing else picked or named the question is not sent, since without a source it would ask everything.
  const plain = isPlainChat(currentState, slotId, effectiveAgentId);
  const noSource = isWebSearch || (isUniversalAgentMode && !chatSwitches(currentState, currentSlot).internalSearch);
  const resent = plain && stored ? openTurnScope(stored, noSource) : stored;
  if (resent === null) return null;
  const allClosed =
    plain && !resent && !noSource && mentionIds.size === 0 && nothingOpenIn(currentState.settings.filters, metaCache);
  // Declining a tool always goes through, in the sources as picked: closed ones find nothing, none would be everything.
  if (allClosed && toolApproval?.decision !== 'deny') {
    sayNothingOpen('picked');
    return null;
  }
  // Only the stand-in of a source is picked, which is not sent: a tool is declined in no source at all.
  const declinedInNone = allClosed && !hasAnyFilter(pickedFilters);
  // Not refused, as it looks in no source or names its own: it says that the chat was limited, and lists none of the
  // closed ones, since an answer is shown only to who can open what its question lists.
  const picksClosed =
    declinedInNone || (plain && !resent && !allClosed && nothingOpenIn(currentState.settings.filters, metaCache));
  // A project's chat whose project has not been read, or not for this person any more, holds only the stand-in for the
  // picks of its last question. Without it the question would look like one with nothing picked, which asks everything
  // once the chat has left the project. The server reads `noSources` with `narrowed` in and outside the project.
  const onStandIn =
    !plain &&
    !isAgent &&
    !resent &&
    !projectScope &&
    !projectPicked &&
    hasAnyFilter(currentState.settings.filters) &&
    !hasAnyFilter(withoutClosedPick(currentState.settings.filters));
  const chatFilters = plain && !allClosed ? withoutClosedSources(pickedFilters, metaCache) : pickedFilters;
  // As picked, closed ones too: one the question names stays the chat's own pick, so reopened the chat is still limited.
  const ownPicks: ChatKnowledgeFilters = unnarrowed ? { apps: [], kb: [] } : pickedFilters;
  const forThisMessage = chatExtension.send.pickedForMessage(slotId);
  const placeFilters: ChatKnowledgeFilters = resent
    ? resendScope(resent, isAgent)
    : mentionIds.size > 0
      ? withMentionedIds(unnarrowed ? { apps: [], kb: [] } : chatFilters, [...mentionIds], (id) => metaCache[id]?.nodeType)
      : chatFilters;
  const turnFilters = resent ? (turnComposerScope(resent)?.filters ?? {}) : (composerApi?.filters ?? {});
  const resolvedFilters: ChatKnowledgeFilters = { ...placeFilters, ...turnFilters };
  // A project's sources nobody narrowed are not sent: the server expands them, so they never count against the
  // request's id limit with the composer's people. The question still shows them (`placeApplied`).
  const projectUnnarrowed = !isAgent && unnarrowed && !resent && mentionIds.size === 0;
  const sentFilters: ChatKnowledgeFilters = projectUnnarrowed ? { apps: [], kb: [], ...turnFilters } : resolvedFilters;
  // Every project source turned off is not nothing picked: the server then searches only the project's own files.
  // A retry reads it back from the question, which keeps an empty scope for it (nothing narrowed keeps the defaults).
  const projectPick = !isWebSearch ? projectPicked : null;
  const noSources =
    declinedInNone ||
    (!isAgent &&
      Boolean(projectScope || projectPick || onStandIn || (resent && !plain)) &&
      !isWebSearch &&
      mentionIds.size === 0 &&
      // A source shown without its id can't be sent, so it does not count.
      (resent ? resent.narrowed !== false && !hasAnyFilter(placeFilters) : onStandIn || Boolean(projectPick && !hasAnyFilter(openSources(projectPick)))));
  const buildAppliedFilterNodes = (key: (typeof SELECTION_KEYS)[number]): AppliedFilterNode[] =>
    (resolvedFilters[key] ?? [])
      .filter((id) => id.trim().length > 0)
      .map((id) => {
        const meta = metaCache[id];
        return {
          id,
          name: meta?.name ?? currentState.collectionNamesCache[id] ?? id,
          nodeType: meta?.nodeType ?? '',
          connector: meta?.connector ?? '',
          ...(meta?.extension ? { extension: meta.extension } : {}),
          ...(meta?.mimeType ? { mimeType: meta.mimeType } : {}),
          mentioned: mentionIds.has(id),
          // Picked for the chat as well: a reopened chat goes on with it. Said either way, as older rows did not.
          ...(mentionIds.has(id) ? { picked: (ownPicks[key]?.includes(id) ?? false) && !forThisMessage.has(id) } : {}),
        };
      });

  const hasFilters = hasAnyFilter(resolvedFilters);
  const placeApplied: AppliedFilters | undefined = hasFilters
    ? {
        apps: buildAppliedFilterNodes('apps'),
        kb: buildAppliedFilterNodes('kb'),
        ...(resolvedFilters.recordGroups?.length
          ? { recordGroups: buildAppliedFilterNodes('recordGroups') }
          : {}),
        ...(resolvedFilters.records?.length
          ? { records: buildAppliedFilterNodes('records') }
          : {}),
        ...(resolvedFilters.recordsExact?.length
          ? { recordsExact: buildAppliedFilterNodes('recordsExact') }
          : {}),
      }
    : isAgent || hasComposerFilters || noSources || picksClosed || onStandIn
      ? { apps: [], kb: [] }
      : undefined;
  // A resent question carries the people it was first sent with; otherwise the composer's go with it.
  const appliedFilters: AppliedFilters | undefined =
    resent
      ? { ...resendApplied(resent), ...(noSources ? { narrowed: true } : {}) }
      : placeApplied
        ? {
            ...placeApplied,
            // Named sources scope one question, so the lists alone can't tell a reopened chat what it goes on with.
            ...(!isAgent && (projectScope || projectPick) && !isWebSearch ? { narrowed: !unnarrowed } : {}),
            ...(picksClosed || onStandIn ? { narrowed: true } : {}),
            ...composerApplied,
          }
        : undefined;

  const sendFields = outgoingMessage
    ? chatExtension.send.requestFields(currentSlot, outgoingMessage, { isAgent })
    : {};

  const request: StreamChatRequest = {
    query,
    ...effectiveModel,
    ...(reasoningEffort ? { reasoningEffort } : {}),
    ...(isUniversalAgentMode
      ? { chatMode: 'agent' as const }
      : buildStreamRequestModeFields(currentState.settings, isAgent)),
    timezone: getClientTimezone(),
    currentTime: getClientCurrentTime(),
    filters: sentFilters,
    ...(noSources ? { noSources: true } : {}),
    ...(appliedFilters ? { appliedFilters } : {}),
    conversationId: currentSlot.convId || undefined,
    // Only meaningful for a brand-new conversation — once `convId` exists the
    // session row is the source of truth and this is ignored server-side.
    ...(!currentSlot.convId && currentSlot.projectId
      ? {
          projectId: currentSlot.projectId,
          // Only "Only you" is taken from the slot: it can but narrow who reads the chat.
          ...(currentSlot.projectVisibility === 'private' ? { projectVisibility: 'private' as const } : {}),
        }
      : {}),
    ...chatHarnessField(turnHarnessChoice(currentSlot, currentState.settings.queryMode, isAgent)),
    ...newChatEngineField(currentSlot.convId, effectiveAgentId ?? null),
    ...newChatRepositoryField(currentSlot.convId, effectiveAgentId ?? null),
    // G-03..G-05: the gates the person turned on for this message; an approval's answer carries none of its own.
    ...(toolApproval ? {} : turnGatesField(useRunGatesStore.getState().turn, effectiveAgentId ? currentState.agentGates : null)),
    ...sendFields,
    ...(!currentSlot.convId && currentSlot.isTemporaryChat
      ? { temporary: true }
      : {}),
    ...(effectiveAgentId
      ? {
          agentId: effectiveAgentId,
          // `toolsSel === null` means "everything selected" (no explicit
          // filter) — omit `agentStreamTools` entirely rather than sending
          // every toolCatalog fullName exploded out. The backend already
          // treats a missing/`None` `tools` field as "use every configured
          // toolset" (see agent.py), so this is both smaller on the wire
          // and semantically correct — an exploded full list would defeat
          // that "no filter" meaning and needlessly re-approach the
          // request-size cap on agents with many multi-action toolsets.
          ...(toolsSel !== null ? { agentStreamTools: streamTools } : {}),
          agentCapabilities: chatSwitches(currentState, currentSlot, effectiveAgentId),
        }
      : isUniversalAgentMode
        ? {
            ...(toolsSel !== null ? { agentStreamTools: streamTools } : {}),
            agentCapabilities: chatSwitches(currentState, currentSlot),
          }
        : {}),
    ...(toolApproval ? { toolApproval } : {}),
  };

  return request;
}

export interface LoadHistoricalResult {
  messages: ThreadMessageLike[];
  unansweredAskUserQuestion: PendingAskUserQuestion | null;
}

/** Extra fields of a question card's pending state. */
type AskCardRef = Partial<PendingAskUserQuestion>;

export function isAskUserQuestionResumeQuery(text: string | undefined | null): boolean {
  return typeof text === 'string' && text.trimStart().startsWith('User selections:');
}

/** A row that is no part of a turn and breaks none (a note): a card's answer and its reply go on past it. */
function isStandaloneRow(msg: ConversationMessage): boolean {
  return chatExtension.history.mapRow(msg, {}) !== undefined;
}

/** The stored record of a card resume (a question card or an approval card)
 *  whose stream died. The live view reports that with a toast and keeps the
 *  card, so replaying the row as an error bubble would show a failure the user
 *  never saw. A plain chat failure sits behind a real user query and still renders. */
function isFailedCardResumeError(
  messages: ConversationMessage[],
  errorIndex: number,
): boolean {
  for (let j = errorIndex - 1; j >= 0; j -= 1) {
    const prev = messages[j];
    if (prev?.messageType === 'tool_call' || isStandaloneRow(prev)) continue;
    return (
      prev?.messageType === 'user_query' &&
      (isAskUserQuestionResumeQuery(prev.content) || isToolApprovalResumeQuery(prev.content))
    );
  }
  return false;
}

function findQuestionAssistantRow(
  result: ThreadMessageLike[],
  unansweredAssistantId: string | null,
  /** The card answer being placed answers the card on this row. */
  answersRow: (rowId: string) => boolean,
): ThreadMessageLike | undefined {
  for (let i = result.length - 1; i >= 0; i -= 1) {
    const row = result[i];
    if (row.role !== 'assistant') continue;
    if (typeof row.id === 'string' && !answersRow(row.id)) continue;
    const custom = row.metadata?.custom as { persistedAskUserQuestion?: unknown } | undefined;
    if (custom?.persistedAskUserQuestion) return row;
    if (unansweredAssistantId && row.id === unansweredAssistantId) return row;
  }
  return undefined;
}

/** Walk past tool_calls, more User selections and standalone rows after a resume. */
function firstResumeFollowUp(
  messages: ConversationMessage[],
  resumeIndex: number,
): ConversationMessage | null {
  for (let k = resumeIndex + 1; k < messages.length; k++) {
    const next = messages[k];
    if (next.messageType === 'tool_call' || isStandaloneRow(next)) continue;
    if (next.messageType === 'user_query') {
      if (isAskUserQuestionResumeQuery(next.content)) continue;
      return next;
    }
    return next;
  }
  return null;
}

/** The run an answer resumed asked its next card: a stored card, or an ask in the reply that follows the answer. */
function followUpAsksAgain(messages: ConversationMessage[], resumeIndex: number): boolean {
  for (let k = resumeIndex + 1; k < messages.length; k++) {
    const next = messages[k];
    if (next.messageType === 'tool_call') {
      if (askPayloadFromToolCall(next)) return true;
      continue;
    }
    if (isStandaloneRow(next)) continue;
    return next.messageType === 'bot_response' && Boolean(askPayloadFromParts(next.parts) ?? askPayloadFromToolCall(next));
  }
  return false;
}

/** `row` with the card it asked last, and how it was answered, on the call that showed it (`withQuestionOnAsk`). */
function stampQuestionOnRow(row: ThreadMessageLike, question: NonNullable<MessagePart['question']>): void {
  const custom = (row.metadata?.custom ?? {}) as Record<string, unknown>;
  const parts = custom.persistedParts as MessagePart[] | undefined;
  if (!parts?.length) return;
  Object.assign(row, {
    metadata: { ...row.metadata, custom: { ...custom, persistedParts: withQuestionOnAsk(parts, question) } },
  });
}

/**
 * The card `row` asked last was closed by its person's next question. Said on the row, as for a card a typed reply
 * closed, and on the call in its steps: a reader who does not get another person's steps has only the row.
 */
function markRepliedInChat(row: ThreadMessageLike, question: NonNullable<MessagePart['question']>): void {
  const asked = (row.metadata?.custom as { persistedAskUserQuestion?: AskUserQuestionPayload } | undefined)?.persistedAskUserQuestion;
  mergeRowCustom(row, { persistedAskUserQuestion: { ...(asked ?? question.payload), repliedInChat: true } });
  stampQuestionOnRow(row, question);
}

/** A resume row only completes the card when a later bot_response has text. */
function hasFollowUpAfterResume(
  messages: ConversationMessage[],
  resumeIndex: number,
): boolean {
  const next = firstResumeFollowUp(messages, resumeIndex);
  if (next?.messageType !== 'bot_response') return false;
  return isUsableFollowUpText(extractFinalAnswer(next.parts, next.content));
}

/**
 * Merge the next bot onto the card unless a later regular chat sits first.
 * An empty bot still counts — chained questions land on the same row that way.
 */
function nextResumeFollowUpIsBot(
  messages: ConversationMessage[],
  resumeIndex: number,
): boolean {
  return firstResumeFollowUp(messages, resumeIndex)?.messageType === 'bot_response';
}

function isAskUserQuestionAnswered(
  messages: ConversationMessage[],
  cardBotIndex: number,
  /** This card answer row answers the card. */
  answersCard: (answer: ConversationMessage) => boolean,
): boolean {
  for (let j = cardBotIndex + 1; j < messages.length; j++) {
    if (messages[j].messageType !== 'user_query') continue;
    if (!isAskUserQuestionResumeQuery(messages[j].content)) continue;
    if (!answersCard(messages[j])) continue;
    if (hasFollowUpAfterResume(messages, j)) return true;
  }
  return false;
}

/** The person the card was put to asked something else after it (`questionCloses`): it is closed, answered by nobody. */
function isCardDropped(
  messages: ConversationMessage[],
  cardIndex: number,
  questionCloses: (question: ConversationMessage) => boolean,
): boolean {
  for (let j = cardIndex + 1; j < messages.length; j++) {
    const m = messages[j];
    if (m.messageType !== 'user_query') continue;
    if (isAskUserQuestionResumeQuery(m.content) || isToolApprovalResumeQuery(m.content)) continue;
    if (questionCloses(m)) return true;
  }
  return false;
}

function stampPersistedQuestionCard(
  result: ThreadMessageLike[],
  assistantId: string,
  payload: AskUserQuestionPayload,
  overwrite = false,
): void {
  const row = result.find((m) => m.role === 'assistant' && m.id === assistantId);
  if (!row) return;
  const prevCustom = (row.metadata?.custom ?? {}) as Record<string, unknown>;
  const prevPayload = prevCustom.persistedAskUserQuestion as AskUserQuestionPayload | undefined;
  if (prevPayload && !overwrite) return;
  const next = prevPayload && overwrite
    ? mergeAskUserQuestionPayloads(prevPayload, payload)
    : payload;
  Object.assign(row, {
    metadata: {
      ...row.metadata,
      custom: { ...prevCustom, persistedAskUserQuestion: next },
    },
  });
}

function askPayloadFromUnknown(raw: unknown): AskUserQuestionPayload | null {
  if (typeof raw === 'string') {
    try {
      return askPayloadFromUnknown(JSON.parse(raw));
    } catch {
      return null;
    }
  }
  if (!raw || typeof raw !== 'object') return null;
  const tr = raw as Record<string, unknown>;
  if (Array.isArray(tr.questions) && tr.questions.length > 0) {
    return tr as unknown as AskUserQuestionPayload;
  }
  return askPayloadFromUnknown(tr.toolData);
}

function askPayloadFromToolCall(msg: ConversationMessage): AskUserQuestionPayload | null {
  const askTool = msg.tools?.find((t) =>
    typeof t.toolName === 'string' && t.toolName.includes('ask_user_question'),
  );
  return askPayloadFromUnknown(askTool?.toolResult);
}

/** Adds fields to a row's `metadata.custom`. */
function mergeRowCustom(row: ThreadMessageLike, extra: RowCustom): void {
  const prev = (row.metadata?.custom ?? {}) as Record<string, unknown>;
  Object.assign(row, { metadata: { ...row.metadata, custom: { ...prev, ...extra } } });
}

function askPayloadFromParts(parts: ConversationMessage['parts']): AskUserQuestionPayload | null {
  if (!parts?.length) return null;
  for (const part of parts) {
    if (part.type !== 'tool_call' || !part.toolName?.includes('ask_user_question')) {
      continue;
    }
    const payload = askPayloadFromUnknown(part.resultPreview ?? part.resultSummary);
    if (payload) return payload;
  }
  return null;
}

function peekFollowingAskPayload(
  messages: ConversationMessage[],
  botIndex: number,
): AskUserQuestionPayload | null {
  for (let j = botIndex + 1; j < messages.length; j++) {
    const next = messages[j];
    if (next.messageType !== 'tool_call') break;
    const payload = askPayloadFromToolCall(next);
    if (payload) return payload;
  }
  return null;
}

/**
 * Transform backend conversation messages into assistant-ui thread format.
 *
 * Builds CitationMaps from CitationApiResponse for each bot_response.
 *
 * Handles `tool_call` messages:
 *   - Filters them out of the output (no ThreadMessageLike entry).
 *   - When a `tool_call` with `ask_user_question` precedes a `bot_response`:
 *     • If a later `User selections:` row exists → attaches payload as
 *       `persistedAskUserQuestion` in metadata (read-only display).
 *     • If no `User selections:` follows → returns it as
 *       `unansweredAskUserQuestion` for the caller to restore interactive state.
 *   - A `user_query` that starts with `User selections:` is the synthetic
 *     resume of that card — it is not shown as a user bubble. The following
 *     `bot_response` is merged into the question's assistant row so the
 *     answer continues in the same turn.
 */
/** The tools a stored answer could not use, as the thread row keeps them. */
function unavailableToolsCustom(msg: ConversationMessage): { unavailableTools?: ReturnType<typeof parseUnavailableTools> } {
  const items = parseUnavailableTools(msg.unavailableTools);
  return items.length ? { unavailableTools: items } : {};
}

export function loadHistoricalMessages(
  rawMessages: ConversationMessage[],
  options: HistoryLoadOptions = {},
): LoadHistoricalResult {
  const history = chatExtension.history;
  const messages = history.prepare(rawMessages);
  const result: ThreadMessageLike[] = [];
  let toolPayload: AskUserQuestionPayload | null = null;
  let lastUnansweredAssistantId: string | null = null;
  let lastUnansweredPayload: AskUserQuestionPayload | null = null;
  let lastUnansweredAnswers: Record<string, AskUserQuestionAnswer> = {};
  let mergeNextBotIntoId: string | null = null;
  // A second answer to a card that already had its reply (another tab): the server ran nothing.
  let skipStaleResumeReply = false;
  // The row the last card answer continues (`null`: it found none), until the reply it produced lands. A card the
  // resumed run asks belongs there: the last row may be another person's turn that came in between.
  let resumedRowId: string | null | undefined;
  // The row a question card's answer carried on when the card is on none of this reader's rows (in a shared chat, one
  // they may not see), until the run it resumed lands: nothing of that card is here to answer again.
  let carriedOnUnseenCard: string | null = null;
  const closedCardRowIds = new Set<string>();
  let pendingTurnCustom: RowCustom | null = null;
  let toolCard: AskCardRef | null = null;
  let lastUnansweredCard: AskCardRef | null = null;
  // The card each row carries, so a card answer finds the card it answers.
  const cardOfRow = new Map<string, AskCardRef>();
  // The questions of the card each row asked last, as asked: the row's `persistedAskUserQuestion` holds every card it
  // asked, while its answer, its open card and its row in the trail are about this one alone.
  const latestCardOfRow = new Map<string, AskUserQuestionPayload>();
  // A newer card on another row takes the open card's place, unless the viewer can answer only the open one.
  const keepsOpenCard = (rowId: string, newer: AskCardRef) =>
    lastUnansweredAssistantId !== null &&
    lastUnansweredAssistantId !== rowId &&
    history.cardIsAnswerable(lastUnansweredCard ?? {}) &&
    !history.cardIsAnswerable(newer);
  // Someone else's open card that a card of the viewer's took the place of: it is the open one again once the
  // viewer's closes, so it still reads "Waiting for <name>" instead of losing its card.
  let displacedCard: { id: string; payload: AskUserQuestionPayload; card: AskCardRef | null } | null = null;
  const openCardOn = (rowId: string) => {
    if (
      lastUnansweredAssistantId &&
      lastUnansweredAssistantId !== rowId &&
      lastUnansweredPayload &&
      !history.cardIsAnswerable(lastUnansweredCard ?? {})
    ) {
      displacedCard = { id: lastUnansweredAssistantId, payload: lastUnansweredPayload, card: lastUnansweredCard };
    }
    if (displacedCard?.id === rowId) displacedCard = null;
  };
  const closeOpenCard = () => {
    const back = displacedCard;
    displacedCard = null;
    lastUnansweredAssistantId = back?.id ?? null;
    lastUnansweredPayload = back?.payload ?? null;
    lastUnansweredAnswers = {};
    lastUnansweredCard = back?.card ?? null;
  };

  for (let i = 0; i < messages.length; i++) {
    const msg = messages[i];

    if (msg.messageType === 'tool_call') {
      const last =
        resumedRowId === undefined
          ? result[result.length - 1]
          : result.find((m) => m.role === 'assistant' && m.id === resumedRowId);
      const turnCustom = history.turnCustomFromToolRow(msg);
      if (turnCustom) {
        // Saved before the answer of its turn; a regenerated turn saves it after.
        if (last?.role === 'assistant') mergeRowCustom(last, turnCustom);
        else pendingTurnCustom = turnCustom;
        continue;
      }
      const payload = askPayloadFromToolCall(msg);
      if (payload) {
        const card: AskCardRef = history.askCardFields(msg, { messages, index: i, cardRowId: msg._id });
        if (last?.role === 'assistant' && typeof last.id === 'string') {
          const botIndex = messages.findIndex(
            (m) => String(m._id) === String(last.id),
          );
          stampPersistedQuestionCard(result, last.id, payload, true);
          cardOfRow.set(last.id, card);
          latestCardOfRow.set(last.id, payload);
          const rowCustom = (last.metadata?.custom ?? {}) as {
            persistedAskUserQuestion?: AskUserQuestionPayload;
            persistedAskUserQuestionAnswers?: Record<string, AskUserQuestionAnswer>;
          };
          const stamped = rowCustom.persistedAskUserQuestion ?? payload;
          const stampedAnswers = rowCustom.persistedAskUserQuestionAnswers ?? {};
          toolPayload = payload;
          toolCard = card;
          const knownAnswers = lastUnansweredAssistantId === last.id
            ? { ...lastUnansweredAnswers, ...stampedAnswers }
            : stampedAnswers;
          // The agent asked a question the user already answered, so merging it
          // added nothing unanswered. Reopening the card would loop the user
          // through the same choice, so it stays closed on the answers it has.
          if (Object.keys(knownAnswers).length > 0 && !hasUnansweredQuestions(stamped, knownAnswers)) {
            closedCardRowIds.add(last.id);
            Object.assign(last, {
              metadata: {
                ...last.metadata,
                custom: {
                  ...(last.metadata?.custom ?? {}),
                  persistedAskUserQuestionAnswers: knownAnswers,
                },
              },
            });
            if (lastUnansweredAssistantId === last.id) closeOpenCard();
            continue;
          }
          closedCardRowIds.delete(last.id);
          // A resume that ended on another question leaves this turn answered
          // while the newly merged question is not — keep the card interactive,
          // carrying the earlier selections so it reopens on the new question.
          const answered =
            botIndex >= 0 &&
            ((isAskUserQuestionAnswered(messages, botIndex, (answer) => history.answersCard(answer, card)) &&
              !hasUnansweredQuestions(stamped, stampedAnswers)) ||
              isCardDropped(messages, botIndex, (question) => history.questionClosesCard(question, card)));
          if (!answered && !keepsOpenCard(last.id, card)) {
            // Another row's selections belong to that row's card, and an earlier card's to that card: the card that
            // opens asks only its own questions.
            const carried = lastUnansweredAssistantId === last.id ? lastUnansweredAnswers : {};
            openCardOn(last.id);
            lastUnansweredAssistantId = last.id;
            lastUnansweredPayload = payload;
            lastUnansweredAnswers = answersFor(payload, { ...carried, ...stampedAnswers });
            lastUnansweredCard = card;
          }
        } else {
          toolPayload = toolPayload
            ? mergeAskUserQuestionPayloads(toolPayload, payload)
            : payload;
          toolCard = card;
        }
      }
      continue;
    }

    if (msg.messageType === 'user_query') pendingTurnCustom = null;

    if (msg.messageType === 'error') {
      resumedRowId = undefined;
      toolPayload = null;
      pendingTurnCustom = null;
      // A saved failure names an error answer's code or a run ending's: either is worded here, with its next step.
      const code = typeof msg.errorCode === 'string' && msg.errorCode ? msg.errorCode : null;
      const answerWords = answerErrorText(code);
      // WP-89/WP-100: worded from the run's typed outcome as the live RUN_ERROR is; the message's own fields from before it.
      const failureWords = runFailureWords(code, runOutcome(msg.runOutcome), {
        servers: msg.errorServers,
        details: msg.errorStop,
      });
      const streamError: ChatStreamErrorInfo | null =
        code === null ? null : { code, source: answerWords !== null ? 'answer' : 'run' };
      const failedCustom = {
        // A cut-off answer keeps the citations its partial text numbers; the row is checked per record as any answer.
        citationMaps: buildCitationMapsFromApi(isCutOffAnswer(code) ? msg.citations || [] : []),
        // A hidden answer shows the server's notice, not a failure card: someone else's failed run looks like any
        // other hidden answer.
        ...(msg.answerHidden
          ? { answerHidden: msg.answerHidden }
          : {
              failed: true,
              // Shown as an error, not as an answer: the saved code when the row has one, a failed answer otherwise.
              streamError: streamError ?? { code: ANSWER_FAILED },
            }),
        // A failed durable run keeps the messages the user sent while it ran.
        ...(msg.parts?.length ? { persistedParts: msg.parts } : {}),
        ...(msg.runId ? { durableRunId: msg.runId } : {}),
        ...(msg.copied ? { copied: true } : {}),
        ...unavailableToolsCustom(msg),
        ...history.rowCustom(msg, options),
        ...(msg.createdAt ? { createdAt: msg.createdAt } : {}),
      };
      // A cut-off answer keeps the text the model had shown; the code's notice is drawn under it (`ChatResponse`).
      const failedText =
        isCutOffAnswer(code) && msg.content?.trim()
          ? msg.content
          : // With the provider's reason a saved error answer kept, as the live answer showed it.
            withErrorDetail(failureWords ?? (msg.content || 'An error occurred. Please try again.'), msg.errorDetail);
      if (isFailedCardResumeError(messages, i)) {
        // That answer produced no reply to merge; a later one comes after its own answer row. To a reader the card is
        // on none of the rows of, nothing of it is kept to answer again: the failure is what its turn came to.
        const onto = carriedOnUnseenCard === null ? undefined : result.find((m) => m.role === 'assistant' && m.id === carriedOnUnseenCard);
        mergeNextBotIntoId = null;
        carriedOnUnseenCard = null;
        if (onto) {
          const { answerHidden: _hidden, status: _status, ...kept } = (onto.metadata?.custom ?? {}) as Record<string, unknown>;
          Object.assign(onto, {
            content: [{ type: 'text' as const, text: failedText }],
            metadata: { ...onto.metadata, custom: { ...kept, ...failedCustom } },
          });
        }
        continue;
      }
      result.push({
        id: msg._id,
        role: 'assistant' as const,
        content: [{ type: 'text' as const, text: failedText }],
        metadata: { custom: failedCustom },
      });
      continue;
    }

    if (msg.messageType === 'bot_response' && skipStaleResumeReply) {
      skipStaleResumeReply = false;
      resumedRowId = undefined;
      toolPayload = null;
      continue;
    }

    if (msg.messageType === 'bot_response') {
      resumedRowId = undefined;
      carriedOnUnseenCard = null;
      const cardFromToolRow = toolPayload !== null;
      const capturedPayload =
        toolPayload ?? askPayloadFromParts(msg.parts) ?? askPayloadFromToolCall(msg);
      toolPayload = null;
      const botCard: AskCardRef = history.askCardFields(msg, {
        messages,
        index: i,
        ...(askPayloadFromToolCall(msg) ? { cardRowId: msg._id } : {}),
      });
      const askCard: AskCardRef = cardFromToolRow && toolCard ? toolCard : botCard;
      // Consumed here: a later answer must not take this card for its own.
      toolCard = null;

      // Its person asked something else after it instead (`questionClosesCard`): the card never opens, and its row in
      // the trail reads as replied to in the chat, as a card closed by a typed reply does.
      const dropped = capturedPayload !== null && isCardDropped(messages, i, (question) => history.questionClosesCard(question, askCard));
      const isAnswered = capturedPayload
        ? isAskUserQuestionAnswered(messages, i, (answer) => history.answersCard(answer, askCard)) || dropped
        : false;
      const repliedInChat = dropped && capturedPayload ? { payload: { ...capturedPayload, repliedInChat: true } } : null;
      // A reply merged into an earlier card row (`mergeNextBotIntoId`) never
      // becomes a row of its own, so the card must stay addressed to the row
      // that survives: a resume bound to the merged-away id cannot find it and
      // streams onto the newest turn instead. When that row is already the
      // tracked one, the `tool_call` branch above opened its card.
      const cardRowId = mergeNextBotIntoId ?? msg._id;
      if (capturedPayload) {
        cardOfRow.set(cardRowId, askCard);
        latestCardOfRow.set(cardRowId, capturedPayload);
      }
      if (
        capturedPayload &&
        !isAnswered &&
        !closedCardRowIds.has(cardRowId) &&
        cardRowId !== lastUnansweredAssistantId &&
        !keepsOpenCard(cardRowId, askCard)
      ) {
        if (lastUnansweredAssistantId && lastUnansweredPayload) {
          stampPersistedQuestionCard(
            result, lastUnansweredAssistantId, lastUnansweredPayload,
          );
        }
        openCardOn(cardRowId);
        lastUnansweredAssistantId = cardRowId;
        lastUnansweredPayload = capturedPayload;
        lastUnansweredAnswers = {};
        lastUnansweredCard = askCard;
      }

      // Each rating is appended to `feedback`, so the last entry is the one the user chose. Everyone who can read a
      // shared chat may rate its answers: only this person's own rating counts (an entry without a name is theirs).
      const feedbackHistory = ((msg.feedback as Array<{ isHelpful?: boolean; feedbackProvider?: string }> | undefined) ?? [])
        .filter((entry) => !entry.feedbackProvider || entry.feedbackProvider === getCurrentUserId());
      const feedbackEntry = feedbackHistory[feedbackHistory.length - 1];
      const feedbackInfo = feedbackEntry?.isHelpful === true
        ? { value: 'like' as const }
        : feedbackEntry?.isHelpful === false
          ? { value: 'dislike' as const }
          : undefined;

      const answerText = msg.foreignTurn
        ? i18n.t('chat.continuePrivately.foreignTurn')
        : extractFinalAnswer(msg.parts, msg.content);
      // A run stopped before any text arrived is saved as an empty stopped
      // reply. The live view drops that row (`buildStoppedMessages`); showing
      // it after a reload would add an empty "Stopped" bubble the user never saw.
      // The sign-in part alone isn't something the user saw stream. To a
      // question card's answer it is the reply: the card's row says it was stopped.
      const shownParts = msg.parts?.some((part) => part.type !== 'mcp_sign_in') ?? false;
      const stoppedUnwritten =
        msg.status === 'stopped' &&
        !answerText.trim() &&
        !shownParts &&
        !capturedPayload &&
        !peekFollowingAskPayload(messages, i);
      if (stoppedUnwritten && !(mergeNextBotIntoId && cardOfRow.has(mergeNextBotIntoId))) {
        mergeNextBotIntoId = null;
        continue;
      }

      if (mergeNextBotIntoId) {
        // A reply removed because a record it used was deleted is empty, and still carries its notice to the card's row.
        if (!answerText.trim() && !msg.parts?.length && !stoppedUnwritten && msg.sourceRemoved !== true) {
          mergeNextBotIntoId = null;
          continue;
        }
        const last = result.find((m) => m.role === 'assistant' && m.id === mergeNextBotIntoId);
        mergeNextBotIntoId = null;
        if (last?.role === 'assistant') {
          const prevCustom = (last.metadata?.custom ?? {}) as Record<string, unknown>;
          const prevCustomRest = { ...prevCustom };
          delete prevCustomRest.status;
          // The row shows this reply's answer: its not-found fact is this reply's, never the asking row's.
          delete prevCustomRest.notFound;
          delete prevCustomRest.sourceRemoved;
          delete prevCustomRest.limits;
          // Whether this reader may see the answer is the reply's own: a hidden card says nothing of it, nor a shown one.
          delete prevCustomRest.answerHidden;
          delete prevCustomRest.answerChoices;
          const prevParts = Array.isArray(prevCustomRest.persistedParts)
            ? (prevCustomRest.persistedParts as MessagePart[])
            : [];
          const nextParts = msg.parts?.length ? appendResumeParts(prevParts, msg.parts) : prevParts;
          Object.assign(last, {
            content: [{ type: 'text' as const, text: answerText }],
            metadata: {
              ...last.metadata,
              custom: {
                ...prevCustomRest,
                messageId: msg._id,
                citationMaps: buildCitationMapsFromApi(msg.citations || []),
                confidence: msg.confidence,
                modelInfo: msg.modelInfo,
                ...(msg.createdAt ? { createdAt: msg.createdAt } : {}),
                ...history.foldedRowCustom(history.rowCustom(msg, options), prevCustom as RowCustom),
                ...(feedbackInfo ? { feedbackInfo } : {}),
                ...(msg.status === 'stopped' ? { status: 'stopped' as const } : {}),
                ...(msg.truncatedBy ? { truncatedBy: msg.truncatedBy } : {}),
                ...(msg.budgetScope ? { budgetScope: msg.budgetScope } : {}),
                ...(msg.notFound !== undefined ? { notFound: msg.notFound } : {}),
                ...(msg.answerChoices !== undefined ? { answerChoices: msg.answerChoices } : {}),
                ...(msg.sourceRemoved !== undefined ? { sourceRemoved: msg.sourceRemoved } : {}),
            ...(msg.limits !== undefined ? { limits: msg.limits } : {}),
                ...(msg.limits !== undefined ? { limits: msg.limits } : {}),
                ...(msg.answerHidden ? { answerHidden: msg.answerHidden } : {}),
                ...(nextParts.length ? { persistedParts: nextParts } : {}),
                // The row shows this reply's answer, so its summary, cost and activity are this run's (FU-2).
                ...(msg.runId ? { durableRunId: msg.runId } : {}),
              },
            },
          });
          if (repliedInChat) markRepliedInChat(last, repliedInChat);
          continue;
        }
      }

      result.push({
        id: msg._id,
        role: 'assistant' as const,
        content: [{ type: 'text' as const, text: answerText }],
        metadata: {
          custom: {
            messageId: msg._id,
            citationMaps: buildCitationMapsFromApi(msg.citations || []),
            confidence: msg.confidence,
            modelInfo: msg.modelInfo,
            ...(msg.createdAt ? { createdAt: msg.createdAt } : {}),
            ...history.rowCustom(msg, options),
            ...(feedbackInfo ? { feedbackInfo } : {}),
            ...(msg.status === 'stopped' ? { status: 'stopped' as const } : {}),
            // BUDGETEND: the answer a limit cut short shows a notice (the saved message names the limit).
            ...(msg.truncatedBy ? { truncatedBy: msg.truncatedBy } : {}),
            ...(msg.budgetScope ? { budgetScope: msg.budgetScope } : {}),
            ...(msg.notFound !== undefined ? { notFound: msg.notFound } : {}),
            ...(msg.answerChoices !== undefined ? { answerChoices: msg.answerChoices } : {}),
            ...(msg.sourceRemoved !== undefined ? { sourceRemoved: msg.sourceRemoved } : {}),
            ...(msg.answerHidden ? { answerHidden: msg.answerHidden } : {}),
            ...(capturedPayload
              ? { persistedAskUserQuestion: capturedPayload }
              : {}),
            ...(pendingTurnCustom ?? {}),
            // Agent-activity transcript (`agui` protocol only — see
            // TranscriptCollector/buildAIResponseMessage). Absent for the
            // legacy protocol and every pre-existing conversation; consumers
            // fall back to plain `content` (see AgentActivityTimeline).
            ...(msg.parts?.length ? { persistedParts: msg.parts } : {}),
            ...(msg.runId ? { durableRunId: msg.runId } : {}),
            ...(msg.copied ? { copied: true } : {}),
            ...unavailableToolsCustom(msg),
          },
        },
      });
      if (repliedInChat) markRepliedInChat(result[result.length - 1], repliedInChat);
      pendingTurnCustom = null;
      continue;
    }

    const extraRow = history.mapRow(msg, options);
    if (extraRow !== undefined) {
      if (extraRow) result.push(extraRow);
      continue;
    }

    if (isToolApprovalResumeQuery(msg.content)) {
      // An answer to an approval card carried on the reply that stopped on the card: it is no
      // bubble of its own, and the reply it produced joins that row. Another person's turn may
      // have come in between.
      const row = [...result]
        .reverse()
        .find((m) => m.role === 'assistant' && history.approvalCarriesOn(msg, (m.metadata?.custom ?? {}) as RowCustom));
      mergeNextBotIntoId = typeof row?.id === 'string' ? row.id : null;
      resumedRowId = mergeNextBotIntoId;
      carriedOnUnseenCard = null;
      toolPayload = null;
      continue;
    }

    if (isAskUserQuestionResumeQuery(msg.content)) {
      carriedOnUnseenCard = null;
      const last = findQuestionAssistantRow(
        result,
        lastUnansweredAssistantId,
        (rowId) => history.answersCard(msg, cardOfRow.get(rowId) ?? {}),
      );
      resumedRowId = typeof last?.id === 'string' ? last.id : null;
      if (last?.role === 'assistant' && typeof last.id === 'string') {
        // An answer to another card leaves the open card as it was.
        const forOpenCard =
          lastUnansweredAssistantId === null ||
          last.id === lastUnansweredAssistantId ||
          history.answersCard(msg, lastUnansweredCard ?? {});
        const prevCustom = (last.metadata?.custom ?? {}) as Record<string, unknown>;
        const payload = (
          prevCustom.persistedAskUserQuestion ?? lastUnansweredPayload
        ) as AskUserQuestionPayload | undefined;
        const settled = prevCustom.persistedAskUserQuestionAnswers as
          | Record<string, AskUserQuestionAnswer>
          | undefined;
        // A reply that was stopped did not finish, so answering again is a retry, not a repeat.
        if (
          !lastUnansweredAssistantId &&
          payload &&
          settled &&
          Object.keys(settled).length > 0 &&
          !hasUnansweredQuestions(payload, settled) &&
          prevCustom.status !== 'stopped'
        ) {
          skipStaleResumeReply = nextResumeFollowUpIsBot(messages, i);
          toolPayload = null;
          resumedRowId = undefined;
          continue;
        }
        // The answers count once a run took them: it replied, it asked its next card, or (read while the server still
        // runs it) it is running now. Until then the card stays answerable, so a resume that died can be sent again.
        // Another person's card is never sent again from here: its newest answer is the one their run is taking.
        const resumesOnServer =
          messages.slice(i + 1).every(isStandaloneRow) &&
          (options.runInProgress === true || !history.cardIsAnswerable(cardOfRow.get(last.id) ?? {}));
        const taken = hasFollowUpAfterResume(messages, i) || followUpAsksAgain(messages, i) || resumesOnServer;
        mergeNextBotIntoId = nextResumeFollowUpIsBot(messages, i) ? last.id : null;
        const parsed = payload ? parseAnswerMessage(msg.content, payload, msg.answers) : {};
        const prevAnswers = (
          (prevCustom.persistedAskUserQuestionAnswers as Record<string, AskUserQuestionAnswer> | undefined)
          ?? (forOpenCard ? lastUnansweredAnswers : {})
        );
        const answers = { ...prevAnswers, ...parsed };
        // Answered, with none of what was picked in the words this reader gets (withheld from them): still answered.
        const picksWithheld = taken && Boolean(payload) && Object.keys(answers).length === 0;
        Object.assign(last, {
          // The text an earlier run saved on the row is not the reply the server is still writing.
          ...(resumesOnServer ? { content: [{ type: 'text' as const, text: '' }] } : {}),
          metadata: {
            ...last.metadata,
            custom: {
              ...prevCustom,
              // Drawn as a run in progress, the steps so far are the ended runs' own.
              ...(resumesOnServer && Array.isArray(prevCustom.persistedParts)
                ? { persistedParts: settledSteps(prevCustom.persistedParts as MessagePart[]) }
                : {}),
              // Older threads could still answer a card after chatting past it; the answer wins.
              ...(payload
                ? { persistedAskUserQuestion: payload.repliedInChat ? { ...payload, repliedInChat: undefined } : payload }
                : {}),
              ...(taken && Object.keys(answers).length
                ? { persistedAskUserQuestionAnswers: answers }
                : {}),
              ...(picksWithheld ? { persistedAskUserQuestionAnswerWithheld: true } : {}),
              ...(resumesOnServer ? { resumesOnServer: true } : {}),
            },
          },
        });
        const asked = latestCardOfRow.get(last.id) ?? payload;
        if (taken && asked) stampQuestionOnRow(last, { payload: asked, answers: answersFor(asked, answers) });
        if (forOpenCard && taken) {
          closeOpenCard();
        } else if (forOpenCard) {
          openCardOn(last.id);
          lastUnansweredAssistantId = last.id;
          lastUnansweredCard = cardOfRow.get(last.id) ?? lastUnansweredCard;
          if (payload) lastUnansweredPayload = payload;
          lastUnansweredAnswers = answers;
        }
      } else {
        // A card on none of this reader's rows (in a shared chat, one they may not see): its answer carries on the reply
        // that stopped on it, as an approval's answer does, so the run's next reply joins that turn.
        const row = [...result]
          .reverse()
          .find((m) => m.role === 'assistant' && history.approvalCarriesOn(msg, (m.metadata?.custom ?? {}) as RowCustom));
        carriedOnUnseenCard = typeof row?.id === 'string' ? row.id : null;
        mergeNextBotIntoId = carriedOnUnseenCard !== null && nextResumeFollowUpIsBot(messages, i) ? carriedOnUnseenCard : null;
        resumedRowId = mergeNextBotIntoId;
      }
      toolPayload = null;
      continue;
    }

    mergeNextBotIntoId = null;
    carriedOnUnseenCard = null;
    toolPayload = null;
    resumedRowId = undefined;
    // Typed while a card was open, the message answered it (the server treats it so): the card closes.
    if (lastUnansweredAssistantId && lastUnansweredPayload && history.typedReplyClosesCard(msg, lastUnansweredCard ?? {})) {
      const cardRowId = lastUnansweredAssistantId;
      const row = result.find((m) => m.role === 'assistant' && m.id === cardRowId);
      if (row) {
        const prevCustom = (row.metadata?.custom ?? {}) as Record<string, unknown>;
        const payload = (prevCustom.persistedAskUserQuestion as AskUserQuestionPayload | undefined)
          ?? lastUnansweredPayload;
        Object.assign(row, {
          metadata: {
            ...row.metadata,
            custom: {
              ...prevCustom,
              persistedAskUserQuestion: { ...payload, repliedInChat: true },
              ...(Object.keys(lastUnansweredAnswers).length > 0
                ? { persistedAskUserQuestionAnswers: lastUnansweredAnswers }
                : {}),
            },
          },
        });
        const asked = latestCardOfRow.get(cardRowId) ?? lastUnansweredPayload;
        stampQuestionOnRow(row, {
          payload: { ...asked, repliedInChat: true },
          answers: answersFor(asked, lastUnansweredAnswers),
        });
      }
      closeOpenCard();
    }
    // A real question: the reply after it is its own row, whatever came before.
    const sentCommand = msg.foreignTurn ? null : toSentCommand(msg.command, msg.content);
    result.push({
      id: msg._id,
      role: 'user' as const,
      content: [
        {
          type: 'text' as const,
          text: msg.foreignTurn
            ? i18n.t('chat.continuePrivately.foreignTurn')
            : (sentCommand?.typed ?? msg.content),
        },
      ],
      metadata: {
        custom: {
          createdAt: msg.createdAt,
          ...(msg.appliedFilters ? { appliedFilters: openSources(msg.appliedFilters) } : {}),
          ...(msg.withheldSources?.length ? { withheldSources: msg.withheldSources } : {}),
          ...(msg.attachments?.length ? { attachments: msg.attachments } : {}),
          ...(sentCommand ? { command: sentCommand } : {}),
          ...history.rowCustom(msg, options),
        },
      },
    });
  }

  let unanswered: PendingAskUserQuestion | null = null;
  if (lastUnansweredAssistantId && lastUnansweredPayload) {
    unanswered = {
      assistantMessageId: lastUnansweredAssistantId,
      payload: lastUnansweredPayload,
      answers: lastUnansweredAnswers,
      ...(Object.keys(lastUnansweredAnswers).length > 0
        ? { sentAnswers: lastUnansweredAnswers }
        : {}),
      status: 'pending',
      ...lastUnansweredCard,
    };
  }

  return { messages: result, unansweredAskUserQuestion: unanswered };
}

/** Attachment refs attached on send (see chat input metadata). */
export function readAttachmentsFromMessage(
  message: ThreadMessageLike
): AttachmentRef[] | undefined {
  const raw = message.metadata?.custom?.attachments;
  if (!Array.isArray(raw) || raw.length === 0) return undefined;
  const out: AttachmentRef[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const recordId = (item as { recordId?: unknown }).recordId;
    const virtualRecordId = (item as { virtualRecordId?: unknown }).virtualRecordId;
    if (typeof recordId !== 'string' || typeof virtualRecordId !== 'string') continue;
    out.push({
      recordId,
      recordName: String((item as { recordName?: unknown }).recordName ?? ''),
      mimeType: String((item as { mimeType?: unknown }).mimeType ?? ''),
      extension: String((item as { extension?: unknown }).extension ?? ''),
      virtualRecordId,
    });
  }
  return out.length > 0 ? out : undefined;
}

/** An older page's rows ahead of the rows the thread was built from. Returns
 *  `loaded` itself when the page adds nothing new. */
export function prependOlderRows(
  loaded: ConversationMessage[],
  older: ConversationMessage[],
): ConversationMessage[] {
  const have = new Set(loaded.map((m) => m._id));
  const fresh = older.filter((m) => !have.has(m._id));
  return fresh.length === 0 ? loaded : [...fresh, ...loaded];
}

function rowStatus(message: ThreadMessageLike): unknown {
  return (message.metadata?.custom as { status?: unknown } | undefined)?.status;
}

/** Whether `messages` is still exactly what `rows` build. A thread that has
 *  drifted (live rows, a stopped reply) cannot be rebuilt without losing them.
 *  A stopped resume keeps the card row's id, so its text and status count too. */
export function threadMatchesRows(
  messages: ThreadMessageLike[],
  rows: ConversationMessage[],
): boolean {
  const built = loadHistoricalMessages(rows).messages;
  return built.length === messages.length && built.every((m, i) => {
    const shown = messages[i];
    return m.id === shown.id
      && getThreadMessagePlainText(m) === getThreadMessagePlainText(shown)
      && rowStatus(m) === rowStatus(shown);
  });
}

function followCardRow(
  pending: PendingAskUserQuestion,
  messages: ThreadMessageLike[],
): PendingAskUserQuestion {
  const rows = messages.filter((m) => m.role === 'assistant');
  if (rows.some((m) => m.id === pending.assistantMessageId)) return pending;
  const ids = new Set(pending.payload.questions.map((q) => q.uuid));
  const row = rows.find((m) => {
    const card = (m.metadata?.custom as { persistedAskUserQuestion?: AskUserQuestionPayload } | undefined)
      ?.persistedAskUserQuestion;
    return card?.questions?.some((q) => q.uuid && ids.has(q.uuid));
  });
  return row && typeof row.id === 'string' ? { ...pending, assistantMessageId: row.id } : pending;
}

/** The open card after an older page joined the thread. Joining can merge the
 *  card's row into an earlier one, so the open card is re-pointed at it, and
 *  answers picked but not yet sent are kept. */
export function reconcilePendingAfterPrepend(
  current: PendingAskUserQuestion | null,
  rebuilt: PendingAskUserQuestion | null,
  messages: ThreadMessageLike[],
): PendingAskUserQuestion | null {
  if (!current) return rebuilt;
  if (rebuilt) {
    return current.status === 'pending'
      ? { ...rebuilt, answers: { ...rebuilt.answers, ...current.answers } }
      : rebuilt;
  }
  return followCardRow(current, messages);
}
/** The failed copy of a question tried again gives way to it once it goes, so the question shows once and is never lost. */
function dropFailedTurn(slotId: string, failedReply: unknown): void {
  const slot = useChatStore.getState().slots[slotId];
  const messages = slot && typeof failedReply === 'string' ? withoutFailedTurn(slot.messages, failedReply) : null;
  if (messages) useChatStore.getState().updateSlot(slotId, { messages });
}

/**
 * Build the ExternalStoreAdapter config for `useExternalStoreRuntime`.
 *
 * This function is called on every render of the chat page.
 * It reads the active slot's messages + streaming state and provides
 * `onNew` / `onCancel` callbacks routed to slot-scoped streaming.
 *
 * @param activeSlotId — current active slot key (or null for new chat screen)
 */
export function buildExternalStoreConfig(
  activeSlotId: string | null
): ExternalStoreAdapter<ThreadMessageLike> {
  const state = useChatStore.getState();
  const slot = activeSlotId ? state.slots[activeSlotId] : null;

  return {
    messages: slot?.messages ?? [],
    isRunning: slot?.isStreaming ?? false,
    // Applied with the messages, so the thread can tell whose they are (FIX-NAV).
    extras: { slotId: activeSlotId, convId: slot?.convId ?? null } satisfies ThreadOwner,

    // Required when T = ThreadMessageLike (identity — our messages are already ThreadMessageLike)
    convertMessage: (msg: ThreadMessageLike) => msg,

    onNew: async (message) => {
      // Read activeSlotId from store at invocation time — NOT from the
      // closure. ChatInputWrapper.handleSend creates a slot and sets
      // activeSlotId synchronously in Zustand before calling
      // threadRuntime.append(), but React hasn't re-rendered yet, so
      // the closure's `activeSlotId` is still stale (null for new chats).
      const targetSlotId = useChatStore.getState().activeSlotId;
      if (!targetSlotId) return;

      const displayQuery = extractTextContent(message.content).trim();
      const msgAttachmentsEarly = readAttachmentsFromMessage(message);
      if (!displayQuery && (!msgAttachmentsEarly || msgAttachmentsEarly.length === 0)) return;

      const currentState = useChatStore.getState();
      const currentSlot = currentState.slots[targetSlotId];
      if (!currentSlot) return;
      // Stop then send: `stopping` means the user already cancelled this run
      // and a follow-up is allowed to start before the grace timer settles it.
      if (currentSlot.isStreaming && !currentSlot.stopping) return;
      if (currentSlot.remoteRunInProgress) {
        showRemoteRunInProgressToast();
        return;
      }

      // Who it is sent to, before the waits below: the address may name another agent, or none, by then.
      const agentId = effectiveAgentIdForSlot(currentSlot) ?? null;

      // Closed while the send still waits below, a temporary chat must not go out, least of all as an ordinary one;
      // and whether a new chat is temporary stays as it was when it was sent.
      const waiting = (sendPending: boolean) => {
        if (!currentSlot.convId) useChatStore.getState().updateSlot(targetSlotId, { sendPending });
      };
      waiting(true);

      // Sending on without choosing keeps the primary answer and drops the branch.
      const settling = settleBeforeSend(targetSlotId);
      if (settling && !(await settling)) {
        // The compare view says why; the words go back to the box they came from.
        useChatStore.getState().updateSlot(targetSlotId, { composerRestore: displayQuery });
        return;
      }

      const msgAttachments = msgAttachmentsEarly;

      if (
        chatExtension.send.hold({
          slotId: targetSlotId,
          slot: currentSlot,
          query: displayQuery,
          attachments: msgAttachments,
          message,
        })
      ) {
        waiting(false);
        dropFailedTurn(targetSlotId, message.metadata?.custom?.failedReply);
        return;
      }

      const apiQuery =
        displayQuery ||
        (msgAttachments && msgAttachments.length > 0
          ? ATTACHMENT_ONLY_STREAM_QUERY
          : '');
      if (!apiQuery) {
        waiting(false);
        return;
      }

      // A message sent before the page's model list arrives would go out with no
      // model and be rejected; wait for the list, as regenerate does.
      const modelCtxKey = ctxKeyFromAgent(agentId);
      if (!getEffectiveModel(modelCtxKey)) {
        await fetchModelsForContext(modelCtxKey).catch((error: unknown) => {
          console.warn('[runtime] Failed to fetch models before sending:', error);
        });
      }

      waiting(false);
      if (useChatStore.getState().slots[targetSlotId]?.temporaryChatDeleted) return;

      const failedReply = message.metadata?.custom?.failedReply;
      // Tried again twice during the wait: the first one is already being answered.
      if (failedReply && useChatStore.getState().slots[targetSlotId]?.isStreaming) return;

      const request = buildStreamChatRequestForSlot(targetSlotId, apiQuery, message, undefined, {
        picks: picksLeftBehind(targetSlotId, currentState, agentId),
        agentId,
      });
      if (!request) {
        // Refused after the wait, when the box is already empty. A question tried again is still in the chat, with its files.
        if (failedReply || message.metadata?.custom?.resendFilters) return;
        const mentionIds = message.metadata?.custom?.mentionIds as string[] | undefined;
        // One with files waits above the box, since the box takes back words only.
        if (msgAttachments?.length) {
          giveBackWithFiles(
            targetSlotId,
            { query: displayQuery, attachments: msgAttachments, mentionIds, requestExtras: requestExtras() },
            nothingOpenText('picked'),
          );
        } else {
          giveBackText(targetSlotId, displayQuery);
        }
        return;
      }
      dropFailedTurn(targetSlotId, failedReply);

      if (msgAttachments) {
        request.attachments = msgAttachments;
      }
      Object.assign(request, chatExtension.send.newMessageFields(request, message));

      const compared = applyCompareToRequest(targetSlotId, request, displayQuery);

      // Fire-and-forget — streaming.ts handles all state updates.
      // Keep `displayQuery` for the slot user row + streamingQuestion so attachment-only turns still match an empty text bubble.
      const run = streamMessageForSlot(targetSlotId, displayQuery, request);
      if (compared) void run.finally(() => onPrimarySettled(targetSlotId));
    },

    onCancel: async () => {
      const targetSlotId = useChatStore.getState().activeSlotId;
      if (targetSlotId) {
        cancelStreamForSlot(targetSlotId);
      }
    },
  };
}
