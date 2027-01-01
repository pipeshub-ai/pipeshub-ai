'use client';

import React, { useEffect, useCallback, useLayoutEffect, useRef, useMemo, useState, Suspense } from 'react';
import { useSearchParams, useRouter } from 'next/navigation';
import { AssistantRuntimeProvider, useExternalStoreRuntime, useAui } from '@assistant-ui/react';
import { DemoSuggestions, MessageList, ChatInputWrapper, SearchResultsView, ContinuePrivately, forkMode } from './components';
import { ChatProjectSharing } from '@/chat/components/chat-project-sharing';
import { CHAT_TOP_FADE_HEIGHT_PX, CHAT_TOP_FADE_INSET, ChatFrameTopContext } from './components/message-area/chat-top-bar';
import { AgentNotFound } from './components/agent-not-found';
import { useDemoDataActive, useDemoDataStatus } from '@/app/(main)/workspace/connectors/demo-data/use-demo-data';
import { DemoDataRemovalNotice } from '@/app/(main)/workspace/connectors/demo-data/components';
import { SourcesSettingUpNotice } from './components/sources-setting-up-notice';
import { AgentChatHeader, chatSlots, chatExtension } from '@/config';
import { ChatTitleBar } from './components/chat-title-bar';
import { useLingeringValue } from '@/lib/hooks/use-lingering-value';
import { getAgentSidebarRowMenuAccess } from './sidebar/agent-sidebar-row-access';
import { ConversationHeaderOverlay } from '@/config';
import { useChatStore, ctxKeyFromAgent, movedSince, newProjectChatFields, whereAsked } from '@/chat/store';
import { onLeaveChat, onNewChat } from './compare/compare-controller';
import {
  applyConversationModelInfoToStore,
  findModelInfoInConversationLists,
  pickModelInfoFromConversationBundle,
} from '@/chat/utils/apply-conversation-model-info';
import { ChatSuggestion, type AppliedFilters } from '@/chat/types';
import { checkSources } from '@/chat/utils/check-sources';
import { appliedFiltersFromNodes, filtersToRestore, noteDeletedSources, opensTurn, replayComposerFilters, restoreAppliedFilters } from '@/chat/utils/restore-applied-filters';
import { mentionMeta } from '@/chat/utils/node-mentions';
import { useComposerFiltersStore } from '@/chat/stores/composer-filters-store';
import { ChatApi } from '@/chat/api';
import { resumeActiveDurableRunForSlot } from '@/chat/streaming';
import { buildChatHref, chatHrefWithProject } from '@/chat/build-chat-url';
import {
  clearTemporaryChatSession,
  closedTemporaryChats,
  markTemporaryChatPurgePending,
  readTemporaryChatSession,
  leavesTemporaryChat,
  writeTemporaryChatSession,
} from '@/chat/utils/temporary-chat-session';
import { deleteTemporaryChat, temporaryChatStarted } from '@/chat/utils/delete-temporary-chat';
import { purgeTemporaryChat } from '@/chat/utils/purge-temporary-chat';
import { useAuthStore } from '@/config';
import { restoreSession } from '@/lib/store/auth-store';
import {
  AgentsApi,
  buildAgentChatToolGroups,
  buildAgentChatMcpGroups,
  buildAgentChatUnusableMcpServers,
  extractAgentKnowledgeDefaults,
  extractAgentKnowledgeConnectors,
  extractAgentKnowledgeCollectionRows,
} from '@/app/(main)/agents/api';
import type { GetAgentResult } from '@/app/(main)/agents/types';
import { useAgentDetail } from '@/chat/hooks/use-agent-detail';
import { useMovableNode } from '@/chat/hooks/use-movable-node';
import { showErrorToast } from '@/lib/api/error-toast';
import { buildExternalStoreConfig, loadHistoricalMessages } from '@/chat/runtime';
import { debugLog } from '@/chat/debug-logger';
import { useCommandStore } from '@/lib/store/command-store';
import { useNotificationStore } from '@/app/(main)/notifications/store';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { useSidebarWidthStore } from '@/lib/store/sidebar-width-store';
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button';
import { pressable } from '@/app/components/ui/pressable';
import { useEscapeToClose } from '@/lib/hooks/use-escape-to-close';
import { useIsMobile, useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { Flex, Box, Text, Tooltip, IconButton, Button } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { i18n } from '@/lib/i18n';
import { FilePreviewInlinePanel, FilePreviewFullscreen, FilePreviewSidebar } from '@/app/components/file-preview';
import { FilePreviewMobile } from '@/app/components/file-preview/file-preview-mobile';
import { ShareSidebar, ShareHeaderGroup } from '@/app/components/share';
import type { SharedAvatarMember } from '@/app/components/share';
import { createChatShareAdapter, toChatSharedMembers } from './share-adapter';
import { ChatSearch } from './components/search';
import { ActivityPanelHost, useActivityPanelLayout, useActivityPanelStore, useJobPanelUrl } from './components/activity-panel';
import { BackgroundAgentsButton, BackgroundAgentsHost, useBackgroundAgentsOpen } from './components/background-agents';
import { ChatGrantsButton } from './components/chat-grants';
import { isCommandKey } from '@/lib/utils/platform';
import { forFirstScreen } from '@/lib/utils/page-opening';
import { LottieLoader } from '@/app/components/ui/lottie-loader';
import { ComposerSkeleton, ConversationSkeletonColumn } from './components/message-area/conversation-skeleton';
import { EmptyState } from '@/app/components/ui/empty-state';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { useGitHubStars } from '@/app/components/workspace-menu/hooks/use-github-stars';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SharedReadOnlyNote, sharerName } from './components/shared-read-only-note';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import { toast } from '@/lib/store/toast-store';
import { isGoneError, isProcessedError, isRequestCancelledError, isTransientError } from '@/lib/api/api-error';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { useBrand } from '@/lib/branding';
import { CHAT_MIN_WIDTH_PX, ONLY_ME_PARAM, chatContentColumnStyle, clampSplitWidth } from './constants';
import { useChatPageOptions } from './chat-page-options';
import { useColumnOpensPerChat } from './components/answer-panel/answer-panel-store';
import { usePanelStart } from './components/answer-panel/panel-preference';
import { ContextButton } from './components/answer-panel/panel-toggle';
import { useSplitWidth } from '@/chat/hooks/use-split-width';
import { userDisplayName } from '@/lib/utils/formatters';
import {
  useFeatureFlagsStore,
  selectDashboardsEnabled, selectProjectsEnabled,
  selectApiToolsetsEnabled,
  selectContinuePrivatelyEnabled,
} from '@/lib/store/feature-flags-store';
import { ApiToolsetsApi } from '@/app/(main)/workspace/api-toolsets/api';
import { buildApiActionGroups } from '@/chat/tool-groups';
import { useOpenProjectDetail } from '@/chat/hooks/use-project-detail';
import { continueOpenAsChat, currentOpenSeq, expectAddress, useOpenEndsOnLeave } from '@/chat/chat-open';
import {
  projectIdOf,
  useConfirmChatProject,
  useOpenInProject,
  useShownProject,
} from '@/chat/hooks/use-open-in-project';
import { useProjectScopeHydration } from '@/chat/hooks/use-project-scope-hydration';
import { useRemoteRunPoll } from '@/chat/hooks/use-remote-run-poll';
import { useLoadRetry } from '@/chat/hooks/use-load-retry';
import { loadAgain } from '@/chat/utils/load-retry';
import { remoteRunIdOf } from '@/chat/utils/remote-run';
import { useHydrateUnreadConversations } from '@/chat/hooks/use-hydrate-unread-conversations';
import { engineKinds } from '@/chat/sandbox-commands';
import { agentGatesOf } from '@/app/(main)/agents/agent-gates';
import { chatPreviewProps } from './preview-props';
import { scheduleOriginOf } from './schedule-origin';
import { useSetupChat } from './setup-chat/use-setup-chat';
import { SetupConversation } from './setup-chat/setup-conversation';
import { SetupStepCard } from './setup-chat/setup-step-card';
import { MemberWelcome } from './member-welcome';

/** Empties the agent fields the chat page fills from the agent detail. */
function clearAgentContext(): void {
  const store = useChatStore.getState();
  store.hydrateAgentChatResources(null);
  store.setAgentContextDisplayName(null);
  store.setAgentContextAccess(null);
}

function deprecatedAgentToolNames(agent: GetAgentResult['agent']): string[] {
  return (agent?.toolsets ?? [])
    .flatMap((ts) => ts.tools ?? [])
    .filter((tool) => tool.deprecated === true)
    .map((tool) => tool.name);
}

const footerLinkStyle: React.CSSProperties = {
  display: 'inline-flex',
  alignItems: 'center',
  gap: 'var(--space-1)',
  opacity: 0.7,
  textDecoration: 'none',
  color: 'inherit',
};

function ChatFooterLinks() {
  const { t } = useTranslation();
  const stars = useGitHubStars();
  const brand = useBrand();
  const githubUrl = brand.githubUrl;
  const docsUrl = brand.docsHref('introduction');

  if (!githubUrl && !docsUrl) return null;

  return (
    <Flex
      align="center"
      justify="center"
      gap="3"
      style={{ marginTop: 'var(--space-1)', paddingBottom: 0 }}
    >
      {githubUrl ? (
      <a
        href={githubUrl}
        target="_blank"
        rel="noopener noreferrer"
        className="touch-hit"
        style={footerLinkStyle}
        onMouseEnter={(e) => { e.currentTarget.style.opacity = '1'; }}
        onMouseLeave={(e) => { e.currentTarget.style.opacity = '0.7'; }}
      >
        <img
          src="/icons/logos/github-logo.svg"
          width={14}
          height={14}
          alt=""
          style={{ flexShrink: 0 }}
        />
        <span style={{ fontSize: 12, color: 'var(--olive-11)', whiteSpace: 'nowrap' }}>
          GitHub
        </span>
        {stars && (
          <>
            <Text style={{ color: 'var(--olive-11)', fontSize: 12 }}>·</Text>
            <span style={{ fontSize: 12, fontWeight: 500, color: 'var(--slate-11)', whiteSpace: 'nowrap' }}>
              {stars}
              <MaterialIcon
                name="star"
                size={11}
                color="var(--slate-11)"
                style={{ marginLeft: 1, verticalAlign: 'middle' }}
              />
            </span>
          </>
        )}
      </a>
      ) : null}

      {githubUrl && docsUrl ? (
      <Text style={{ color: 'var(--olive-11)', fontSize: 12 }}>·</Text>
      ) : null}

      {docsUrl ? (
      <a
        href={docsUrl}
        target="_blank"
        rel="noopener noreferrer"
        className="touch-hit"
        style={footerLinkStyle}
        onMouseEnter={(e) => { e.currentTarget.style.opacity = '1'; }}
        onMouseLeave={(e) => { e.currentTarget.style.opacity = '0.7'; }}
      >
        <img
          src="/icons/common/reader.svg"
          width={14}
          height={14}
          alt=""
          style={{ flexShrink: 0 }}
        />
        <span style={{ fontSize: 12, color: 'var(--olive-11)', whiteSpace: 'nowrap' }}>
          {t('common.docs')}
        </span>
      </a>
      ) : null}
    </Flex>
  );
}

/**
 * Inner content component that uses assistant-ui hooks.
 * Must be inside AssistantRuntimeProvider.
 *
 * Responsibilities:
 * - URL ↔ store sync (bi-directional)
 * - Slot lifecycle (create, init, evict)
 * - Command registration (newChat)
 * - Renders new-chat view or MessageList
 */

// ── Split-pane constants (module scope — never re-declared on re-render) ────
const CHAT_PANEL_LS_KEY = 'chat-split-panel-width-px';
const CHAT_PANEL_MIN_PX = CHAT_MIN_WIDTH_PX;
const CHAT_PANEL_DEFAULT_PX = 420;
/** What the job panel reads in the embed, whose frame URL is not the chat's. */
const NO_URL_PARAMS = new URLSearchParams();

/** The text of a cached user row. */
const rowText = (msg: { content?: unknown }): string | undefined => {
  const part = Array.isArray(msg.content) ? (msg.content as Array<{ type?: string; text?: string }>).find((p) => p.type === 'text') : null;
  return typeof msg.content === 'string' ? msg.content : part?.text;
};

function ChatContent() {
  const searchParams = useSearchParams();
  const router = useRouter();
  const { t } = useTranslation();
  const { embedded, viewerName } = useChatPageOptions();
  // Embedded, the frame's address carries no chat, agent or project: each is ignored.
  const conversationId = embedded ? null : searchParams.get('conversationId');
  const rawAgentParam = embedded ? null : searchParams.get('agentId');
  const agentId = rawAgentParam?.trim() ? rawAgentParam : null;
  /** The agent in the link does not exist or is not the person's to open. */
  const [agentGone, setAgentGone] = useState(false);
  /** The address's agent when the server refused it to this person (a 403 or 404), for the `newChat` command. */
  const refusedAgentIdRef = useRef<string | null>(null);
  const projectsEnabled = useFeatureFlagsStore(selectProjectsEnabled);
  const continuePrivatelyServed = useFeatureFlagsStore(selectContinuePrivatelyEnabled);
  const apiActionsEnabled = useFeatureFlagsStore(selectApiToolsetsEnabled);
  // A thread can't be scoped to both an agent and a project — agentId wins.
  // When the feature flag is off, projectId is always null so the UI degrades
  // to a normal chat without project context.
  const rawProjectParam = embedded ? null : searchParams.get('projectId');
  const addressProjectId = !agentId && projectsEnabled && rawProjectParam?.trim() ? rawProjectParam : null;
  // The project whose view shows: with a chat open, only once the chat is known to be in it and it loads for this
  // person. Everything below that draws or scopes the project reads this, not the address. While this open waits for
  // either answer, the chat's messages are not drawn: the page shows its loader.
  const { projectId, waiting: shownWaiting } = useShownProject(conversationId, addressProjectId);
  // Before the flags load (a full page load from a notice), a chat link naming a project waits too, not in the plain view.
  const flagsPending = useFeatureFlagsStore((s) => s.flags === null);
  const projectViewWaiting = shownWaiting || (flagsPending && !agentId && Boolean(conversationId && rawProjectParam?.trim()));
  // "Edit in chat": a new chat of the assistant's that is about one dashboard.
  const dashboardsEnabled = useFeatureFlagsStore(selectDashboardsEnabled);
  const rawDashboardParam = embedded || agentId || conversationId || !dashboardsEnabled ? null : searchParams.get('dashboardId');
  const addressDashboardId = rawDashboardParam?.trim() ? rawDashboardParam : null;
  // Read when the chat's history answers (see the history load).
  const addressProjectIdRef = useRef(addressProjectId);
  useEffect(() => {
    addressProjectIdRef.current = addressProjectId;
  }, [addressProjectId]);

  const aui = useAui();
  useHydrateUnreadConversations();

  // ── Narrow selectors: only re-render when the selected value changes ──
  // Actions are stable refs in Zustand — selecting them individually
  // prevents this component from re-rendering on background slot updates.
  const previewFile = useChatStore((s) => s.previewFile);
  const lingeringPreview = useLingeringValue(previewFile);
  const previewMode = useChatStore((s) => s.previewMode);
  const panelPreview = useLingeringValue(previewMode === 'panel' ? previewFile : null);
  const setPreviewMode = useChatStore((s) => s.setPreviewMode);
  const clearPreview = useChatStore((s) => s.clearPreview);
  // The slide-over ('panel') is a dialog, which closes on Escape by itself.
  useEscapeToClose(previewFile !== null && previewMode !== 'panel', clearPreview);

  // Nav sidebar collapse state — used to show the expand button when collapsed
  const isNavCollapsed = useSidebarWidthStore((s) => s.isNavCollapsed);

  // Slot-scoped state for rendering decisions.
  // CRITICAL: select individual PRIMITIVE fields — never select the full
  // slot object. `updateSlot(slotId, { streamingContent })` creates a new
  // slot reference on every rAF flush; selecting the object would re-render
  // this component ~60×/sec during streaming.
  const activeSlotId = useChatStore((s) => s.activeSlotId);
  const hasActiveSlot = useChatStore((s) =>
    s.activeSlotId ? !!s.slots[s.activeSlotId] : false
  );
  const activeSlotIsTemp = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.isTemp ?? false : false
  );
  const showsTemporaryChat = useChatStore((s) => {
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return Boolean(slot?.isTemporaryChat || slot?.openedTemporaryChat);
  });
  const activeSlotIsTemporaryChat = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.isTemporaryChat ?? false : false
  );
  const activeSlotIsInitialized = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.isInitialized ?? false : false
  );
  /** Its history is to be loaded: the first time, again (`invalidateConversation`), or again after a load that failed. */
  const activeSlotToLoad = useChatStore((s) => {
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return slot !== undefined && (!slot.isInitialized || slot.failedLoad?.trying === true);
  });
  /** Its history could not be loaded yet, so there is nothing to draw of it. */
  const activeSlotLoadFailed = useChatStore((s) => {
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return Boolean(slot?.failedLoad && slot.isInitialized && !slot.hasLoaded && slot.messages.length === 0 && !slot.isStreaming);
  });
  /** The server has no such chat for this person: there is nothing to draw and nothing to try again. */
  const activeSlotLoadRefused = useChatStore((s) => {
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return Boolean(slot?.loadRefused && slot.isInitialized && !slot.hasLoaded && slot.messages.length === 0 && !slot.isStreaming);
  });
  const activeSlotLoadBusy = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.failedLoad?.busy === true : false));
  const activeSlotIsStreaming = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.isStreaming ?? false : false
  );
  const activeSlotConvId = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.convId ?? null : null
  );
  const activeSlotRemoteRunInProgress = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.remoteRunInProgress ?? false : false
  );
  const activeSlotMsgCount = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.messages.length ?? 0 : 0
  );
  const activeSlotThreadAgentId = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.threadAgentId ?? null : null
  );
  const activeSlotIsOwner = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.isOwner ?? null : null
  );
  const activeSlotIsShared = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.isShared === true : false
  );
  const conversationAccess = chatSlots.useChatAccess(activeSlotId);
  chatSlots.usePageEffects(activeSlotId);
  // The column beside the chat starts afresh in every chat, and again on coming back to one: shut, unless the
  // reader's setting opens it or it opens once to introduce itself.
  useColumnOpensPerChat(activeSlotId);
  usePanelStart(activeSlotId);
  const activeSlotConversationModelInfo = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.conversationModelInfo : undefined
  );
  /** Prefer slot scope so history/share stay correct if URL query is missing agentId. */
  const historyAndShareAgentId =
    (activeSlotThreadAgentId?.trim() || null) ?? agentId;

  // ── Render-reason tracking ──────────────────────────────────────
  debugLog.tick('[chat] [ChatContent]');
  const prevChatContentRef = useRef<Record<string, unknown>>({});
  const currentChatContentVals: Record<string, unknown> = {
    conversationId, agentId, previewFile, previewMode,
    activeSlotId, hasActiveSlot, activeSlotIsTemp,
    activeSlotIsInitialized, activeSlotIsStreaming, activeSlotConvId,
    activeSlotMsgCount,
  };
  const chatContentReasons: string[] = [];
  for (const [k, v] of Object.entries(currentChatContentVals)) {
    if (!Object.is(v, prevChatContentRef.current[k])) chatContentReasons.push(k);
  }
  if (chatContentReasons.length > 0) {
    debugLog.reason('[chat] [ChatContent]', chatContentReasons);
  }
  prevChatContentRef.current = currentChatContentVals;

  // ── Command palette state ──
  const [isCommandPaletteOpen, setIsCommandPaletteOpen] = useState(false);
  /** `/resume text` (SLASH2) opens the palette already filtered by the text. */
  const [paletteQuery, setPaletteQuery] = useState('');

  useEffect(() => {
    const mountedAt = window.location.pathname;
    return () => onLeaveChat(mountedAt);
  }, []);

  // Register the 'newChat' command so any trigger (CMD+N, buttons) works
  useEffect(() => {
    const { register, unregister } = useCommandStore.getState();
    register('newChat', () => {
      onNewChat();
      useNotificationStore.getState().closePanel();
      const store = useChatStore.getState();

      // 0. Reset search mode if active (URL won't change since both are /chat)
      if (store.settings.mode === 'search') {
        store.setMode('chat');
        store.clearSearchResults();
      }

      const urlParams =
        typeof window !== 'undefined'
          ? new URLSearchParams(window.location.search)
          : null;
      const rawAgentInUrl = urlParams?.get('agentId');
      const agentIdInUrl = rawAgentInUrl?.trim() ? rawAgentInUrl : null;
      // A chat shared with someone may belong to an agent they can't open: that agent's new chat could only fail,
      // so New chat opens a plain one. A transient failure keeps the agent.
      const agentRefused = agentIdInUrl !== null && agentIdInUrl === refusedAgentIdRef.current;
      const rawProjectInUrl = urlParams?.get('projectId');
      const projectIdInUrl = !agentIdInUrl && rawProjectInUrl?.trim() ? rawProjectInUrl : null;

      const leaving = store.activeSlotId ? store.slots[store.activeSlotId] : null;
      if (store.activeSlotId && leaving?.isTemporaryChat) deleteTemporaryChat(store.activeSlotId);

      // 1. Detach visible thread only — background streams keep running (parallel chats)
      store.clearActiveSlot();
      // Embedded, the address is the frame's own and stays as it is.
      if (embedded) return;

      // 2–3. Sync URL: stay on agent/project new-chat when scoped, else main home
      if (agentIdInUrl && !agentRefused) {
        const href = buildChatHref({ agentId: agentIdInUrl });
        window.history.replaceState(null, '', href);
        router.replace(href);
      } else if (projectIdInUrl) {
        const href = buildChatHref({ projectId: projectIdInUrl });
        window.history.replaceState(null, '', href);
        router.replace(href);
      } else {
        const href = '/chat/';
        window.history.replaceState(null, '', href);
        router.replace(href);
      }
    });

    // Register 'openCommandPalette' command for sidebar / external triggers
    register('openCommandPalette', (query) => {
      setPaletteQuery(typeof query === 'string' ? query : '');
      setIsCommandPaletteOpen(true);
    });

    // Global keyboard shortcuts
    const handleKeyDown = (e: KeyboardEvent) => {
      if (!isCommandKey(e)) return;
      // Another dialog is open: nothing may open over it or change behind it.
      if (document.querySelector('.rt-BaseDialogContent[data-state="open"]:not(.cmdk-dialog)')) return;

      // ⌘+Shift+K → New Chat
      if (e.shiftKey && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        // Close command palette if open, then create new chat
        setIsCommandPaletteOpen(false);
        useCommandStore.getState().dispatch('newChat');
        return;
      }

      // ⌘+K → Open/close command palette (chat search over the history, which an embed has not)
      if (!e.shiftKey && e.key.toLowerCase() === 'k' && !embedded) {
        e.preventDefault();
        setPaletteQuery('');
        setIsCommandPaletteOpen((prev) => !prev);
        return;
      }

      // ⌘+N → New Chat
      if (e.key === 'n') {
        e.preventDefault();
        useCommandStore.getState().dispatch('newChat');
      }
    };
    window.addEventListener('keydown', handleKeyDown);

    return () => {
      unregister('newChat');
      unregister('openCommandPalette');
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, [router, embedded]);

  // Populate agent side-effects (tools, display name) from the shared agent
  // detail. Models for the composer are loaded by `ChatInputWrapper`.
  const {
    detail: agentDetail,
    unavailable: agentUnavailable,
    error: agentDetailError,
  } = useAgentDetail(agentId);
  useEffect(() => {
    refusedAgentIdRef.current = agentUnavailable && isGoneError(agentDetailError) ? agentId : null;
  }, [agentId, agentUnavailable, agentDetailError]);

  // Opening an existing chat: a chat shared with the user may belong to an agent they cannot
  // open, and the chat itself loads without it, so only a new agent chat reports the failure.
  useEffect(() => {
    if (!agentUnavailable || conversationId) return;
    // A gone agent gets its own page instead (`agentGone`).
    if (isProcessedError(agentDetailError) && !isGoneError(agentDetailError)) showErrorToast(agentDetailError);
  }, [agentUnavailable, agentDetailError]);

  useEffect(() => {
    let cancelled = false;
    const store = useChatStore.getState();
    setAgentGone(false);

    if (!agentId?.trim()) {
      clearAgentContext();
      return;
    }
    if (agentUnavailable) {
      console.error('Failed to fetch agent details:', agentDetailError);
      clearAgentContext();
      // A link to an agent that is gone loads nothing else: say so instead of an endless "Loading".
      // An open chat keeps its own view (a chat shared with someone may belong to an agent they cannot open).
      if (!conversationId && isProcessedError(agentDetailError) && isGoneError(agentDetailError)) setAgentGone(true);
      return;
    }
    // Still loading this agent: show none of the previous agent's tools or knowledge meanwhile.
    if (!agentDetail) {
      clearAgentContext();
      return;
    }

    const load = async () => {
      try {
        const { agent, toolFullNames } = agentDetail;
        const knowledgeDefaults = extractAgentKnowledgeDefaults(agent);
        const collectionRows = extractAgentKnowledgeCollectionRows(agent);
        const wholeCollections = collectionRows.filter((r) => !r.nodeType);
        const kbIds =
          wholeCollections.length > 0
            ? wholeCollections.map((r) => r.id)
            : knowledgeDefaults.kb;
        const knowledgeDefaultsForStore = {
          ...knowledgeDefaults,
          kb: kbIds,
        };
        const connectors = extractAgentKnowledgeConnectors(agent);
        const attachedApiTools = apiActionsEnabled ? (agent?.apiToolsetTools ?? []) : [];
        // Without the list there is nothing to name the operations by: treat it as no API actions.
        const apiActionGroups = attachedApiTools.length
          ? buildApiActionGroups(await ApiToolsetsApi.listInstances().catch(() => []), attachedApiTools)
          : [];
        if (cancelled) return;
        store.hydrateAgentChatResources({
          toolCatalogFullNames: [...toolFullNames, ...apiActionGroups.flatMap((g) => g.fullNames)],
          toolGroups: [...buildAgentChatToolGroups(agent), ...apiActionGroups],
          mcpGroups: buildAgentChatMcpGroups(agent),
          unusableMcpServers: buildAgentChatUnusableMcpServers(agent),
          connectors,
          kbIds,
          knowledgeCollectionRows: collectionRows,
          knowledgeDefaults: knowledgeDefaultsForStore,
          deprecatedToolNames: deprecatedAgentToolNames(agent),
          hasWebSearch: agent?.webSearch != null,
          needsHarness: agent?.engineProfile != null,
          engines: engineKinds(agent?.engineProfile),
          gates: agentGatesOf(agent?.gates),
          isServiceAccount: agent?.isServiceAccount === true,
        });
        store.setAgentContextDisplayName(agent?.name?.trim() || null);
        store.setAgentContextAccess(
          agent ? getAgentSidebarRowMenuAccess(agent) : null,
        );

        // hydrateAgentChatResources always resets agentKnowledgeScope to null.
        // On page reload with an existing conversationId, loadHistory may have
        // already set the scope from the last message's appliedFilters before
        // the agent arrived. Re-apply it so the race doesn't wipe it out.
        if (conversationId) {
          const freshStore = useChatStore.getState();
          const existing = freshStore.getSlotByConvId(conversationId, { forAgentId: agentId });
          if (existing?.slot.isInitialized) {
            // The latest question decides: one sent with no scope ran on the agent's own sources.
            const latest = [...existing.slot.messages].reverse().find(
              (msg) =>
                msg.role === 'user' &&
                opensTurn(rowText(msg)) &&
                chatExtension.history.restoresFiltersOf(msg.metadata?.custom ?? {}, { isOwner: existing.slot.isOwner === true })
            );
            const af = (
              latest?.metadata as {
                custom?: { appliedFilters?: import('./types').AppliedFilters };
              }
            )?.custom?.appliedFilters;
            // Every bucket, not only apps and collections: a folder or record
            // the agent chat was narrowed to stays in its scope.
            if (latest) restoreAppliedFilters(af, true);
          }
        }
      } catch (error) {
        if (!cancelled) {
          console.error('Failed to apply agent details:', error);
          clearAgentContext();
        }
      }
    };

    load();

    return () => {
      cancelled = true;
    };
  }, [agentId, agentDetail, agentUnavailable, apiActionsEnabled, router, t]);

  // Leaving the chat page drops the agent's fields, as the agent sidebar's unmount used to.
  // Unmount only: clearing in the effect above would also run before each re-fill.
  useEffect(() => clearAgentContext, []);

  // Warn when any tool attached to this agent has been removed from server code
  // since the agent was last saved (deprecated=true is stamped by the GET
  // /agent/:id handler at read time). Keyed on the loaded detail only: once per
  // detail SWR hands over (a new agent always brings a new one), never per
  // re-hydration from `apiActionsEnabled` or `t` changes.
  useEffect(() => {
    if (!agentId || !agentDetail || deprecatedAgentToolNames(agentDetail.agent).length === 0) return;
    toast.error(t('chat.toasts.deprecatedTools'), {
      action: {
        label: t('chat.toasts.openAgentBuilder'),
        onClick: () => router.push(`/agents/edit?agentKey=${encodeURIComponent(agentId)}`),
      },
    });
  }, [agentDetail]);

  // Keep the store's `activeProjectId` (read by ProjectsSection /
  // ProjectConversationsSidebar to highlight the open project) in sync with the URL.
  useEffect(() => {
    useChatStore.getState().setActiveProjectId(projectId);
  }, [projectId]);
  // Whose saved switches count while the chat's own project is not known (`chatSwitches`).
  useEffect(() => {
    useChatStore.setState({ addressProjectId });
    return () => useChatStore.setState({ addressProjectId: null });
  }, [addressProjectId]);
  useEffect(() => {
    useChatStore.setState({ addressDashboardId });
    const { activeSlotId, slots, updateSlot } = useChatStore.getState();
    const draft = activeSlotId ? slots[activeSlotId] : undefined;
    // A draft that had another one, or none any more, goes by the address again.
    if (addressDashboardId && activeSlotId && draft && !draft.convId && !draft.isStreaming) {
      updateSlot(activeSlotId, { dashboardId: undefined, dashboardProblem: null });
    }
    return () => useChatStore.setState({ addressDashboardId: null });
  }, [addressDashboardId]);

  // ── URL → Store sync ──────────────────────────────────────────────
  // When URL changes (sidebar click, browser back), create/reuse a slot.
  // useRef flag prevents the store→URL effect from bouncing back.
  const urlSyncingRef = useRef(false);
  // The chat the address named the last time the effect below ran. It runs again for the same address when only the
  // shown project changes, and the store can be ahead of the address by then: the open chat deleted, archived, left or
  // replaced by a new one here, before Next draws the address that leaves it. That chat must not open again (the read
  // of a deleted one fails with a "Not found" toast).
  const syncedChatRef = useRef<string | null>(null);
  // A click on the row of the chat the address names, while another view is open (`addressAsk`): that chat opens.
  const addressAsk = useChatStore((s) => s.addressAsk);
  const addressAskSeenRef = useRef(0);
  const syncedKeyRef = useRef<string | null>(null);

  useEffect(() => {
    // Embedded, there is no address to follow: the page starts as the frame set it up (a search embed in search mode).
    if (embedded) return;
    const askedNow = addressAsk !== null && addressAsk.n !== addressAskSeenRef.current;
    if (addressAsk) addressAskSeenRef.current = addressAsk.n;
    const asked = askedNow && addressAsk.convId === conversationId;
    const key = `${conversationId}\n${agentId}\n${projectId}`;
    // Only an ask for another chat, with nothing else changed: Next draws that chat's address.
    if (askedNow && !asked && syncedKeyRef.current === key) return;
    syncedKeyRef.current = key;
    urlSyncingRef.current = true;
    const store = useChatStore.getState();
    const addressChat = conversationId ? `${agentId ?? ''}/${conversationId}` : null;
    const sameChat = syncedChatRef.current === addressChat && !asked;

    // Exit search mode on any navigation (sidebar click, new chat, etc.)
    if (store.settings.mode === 'search') {
      store.setMode('chat');
      store.clearSearchResults();
    }

    const leaving = store.activeSlotId ? store.slots[store.activeSlotId] : null;
    const leavesTemporary = leavesTemporaryChat({
      leavingIsTemporary: Boolean(leaving?.isTemporaryChat),
      leavingStarted: Boolean(leaving && temporaryChatStarted(leaving)),
      leavingConvId: leaving?.convId,
      conversationId,
      scopedNewChat: Boolean(agentId || projectId),
    });
    if (store.activeSlotId && leavesTemporary) deleteTemporaryChat(store.activeSlotId);

    if (!conversationId) {
      const activeSlot = store.activeSlotId ? store.slots[store.activeSlotId] : null;
      if (agentId) {
        const keepInFlight =
          !!activeSlot &&
          (activeSlot.isStreaming || activeSlot.stopping) &&
          activeSlot.threadAgentId === agentId;
        if (store.activeSlotId && !keepInFlight) {
          debugLog.flush('chat-switch', { from: store.activeSlotId, to: null, reason: 'agent-new-chat-url' });
          store.clearActiveSlot();
        }
      } else if (store.activeSlotId && activeSlot?.threadAgentId) {
        debugLog.flush('chat-switch', { from: store.activeSlotId, to: null, reason: 'leave-agent-for-main-home' });
        useChatStore.setState({ activeSlotId: null });
        // The main assistant starts unscoped, not with what was picked before the agent.
        store.setFilters({ apps: [], kb: [] });
      } else if (
        store.activeSlotId &&
        activeSlot?.isTemp &&
        activeSlot.projectId !== projectId
      ) {
        // Switched project workspace (or left it) while a draft new-chat slot
        // for a *different* project scope was active — don't leak it here.
        debugLog.flush('chat-switch', { from: store.activeSlotId, to: null, reason: 'switch-project-scope' });
        store.clearActiveSlot();
      } else if (
        store.activeSlotId &&
        (!activeSlot ||
          (!activeSlot.isTemporaryChat && (!activeSlot.isTemp || activeSlot.convId)))
      ) {
        // A first turn that has its id is a chat, not the new-chat draft: /chat/ without that id means the person
        // left it (the new interface's New chat is a plain link), and its answer keeps streaming in its slot.
        debugLog.flush('chat-switch', { from: store.activeSlotId, to: null });
        useChatStore.setState({ activeSlotId: null });
      } else if (!agentId && !projectId && !store.activeSlotId) {
        const stored = readTemporaryChatSession();
        if (stored) {
          const existing = stored.conversationId
            ? store.getSlotByConvId(stored.conversationId, { forAgentId: null })
            : null;
          if (existing) {
            store.updateSlot(existing.slotId, { isTemporaryChat: true });
            store.setActiveSlot(existing.slotId);
          } else {
            const slotId = store.createSlot(stored.conversationId);
            store.updateSlot(slotId, { isTemporaryChat: true });
            store.setActiveSlot(slotId);
          }
        }
      }
    } else {
      const urlAgentId = agentId;
      const existing = store.getSlotByConvId(conversationId, { forAgentId: urlAgentId });
      if (sameChat && store.activeSlotId !== (existing?.slotId ?? null)) {
        // The store is ahead of the address: left as it is.
      } else if (existing) {
        const toolsPatch = urlAgentId
          ? {
              agentStreamTools:
                store.agentStreamTools === null ? null : [...store.agentStreamTools],
            }
          : {};
        store.updateSlot(existing.slotId, {
          threadAgentId: urlAgentId || null,
          ...toolsPatch,
        });
        if (store.activeSlotId !== existing.slotId) {
          debugLog.flush('chat-switch', { from: store.activeSlotId, to: existing.slotId, convId: conversationId });
          // Access may have come back since the server refused it: opening it again asks again.
          if (store.slots[existing.slotId]?.loadRefused) store.updateSlot(existing.slotId, { isInitialized: false });
          store.setActiveSlot(existing.slotId);
        }

        // For already-initialized slots loadHistory won't run again, so restore
        // filters directly from the messages cached in the slot. The latest question decides, even with
        // no scope (an agent chat's own sources, elsewhere none narrowed).
        const cachedSlot = store.slots[existing.slotId];
        if (cachedSlot?.isInitialized) {
          const asked = cachedSlot.messages.filter(
            (msg) =>
              msg.role === 'user' &&
              opensTurn(rowText(msg)) &&
              chatExtension.history.restoresFiltersOf(msg.metadata?.custom ?? {}, { isOwner: cachedSlot.isOwner === true })
          );
          const af = filtersToRestore(
            asked.map((msg) => (msg.metadata as { custom?: { appliedFilters?: AppliedFilters } } | undefined)?.custom?.appliedFilters),
            !urlAgentId && Boolean(projectId)
          );
          if (af) {
            restoreAppliedFilters(af, Boolean(urlAgentId), projectId);
            if (!urlAgentId && !projectId) void checkSources(useChatStore.getState().settings.filters);
          } else {
            if (urlAgentId) {
              store.setAgentKnowledgeScope(null);
            } else {
              store.setFilters({ apps: [], kb: [] });
              if (projectId) store.setProjectKnowledgeScope(null);
            }
          }
        } else {
          // Slot not yet initialized — history will restore filters when it
          // loads, but clear stale filters from the previous conversation now
          // so the badge doesn't flash incorrectly.
          if (urlAgentId) {
            store.setAgentKnowledgeScope(null);
          } else {
            store.setFilters({ apps: [], kb: [] });
          }
        }
      } else if (!sameChat) {
        if (urlAgentId) {
          store.setAgentKnowledgeScope(null);
        } else {
          store.setFilters({ apps: [], kb: [] });
        }
        const newSlotId = store.createSlot(conversationId);
        if (urlAgentId) {
          store.updateSlot(newSlotId, {
            threadAgentId: urlAgentId,
            agentStreamTools:
              store.agentStreamTools === null ? null : [...store.agentStreamTools],
          });
        }
        debugLog.flush('chat-switch', { from: store.activeSlotId, to: newSlotId, convId: conversationId, newSlot: true });
        store.setActiveSlot(newSlotId);
      }
    }

    // Pre-fill per-thread model from sidebar/list rows (GET /conversations) before history GET finishes
    if (conversationId) {
      const st = useChatStore.getState();
      const targetSid = st.activeSlotId;
      if (targetSid) {
        const fromList = findModelInfoInConversationLists(st, conversationId, agentId);
        if (fromList) {
          st.updateSlot(targetSid, { conversationModelInfo: fromList });
        }
      }
    }

    syncedChatRef.current = addressChat;

    // Allow store→URL sync again after a tick
    requestAnimationFrame(() => {
      urlSyncingRef.current = false;
    });
  }, [conversationId, agentId, projectId, embedded, addressAsk]);

  // After the effect above and `setActiveProjectId`, which both drop the choice: the address keeps it, so a reload, or
  // the one render that still names the chat the + was pressed on, can't turn a private chat into the project's default.
  const onlyMeProject = !conversationId && !agentId && searchParams.get(ONLY_ME_PARAM) === '1' ? projectId : null;
  useEffect(() => {
    if (onlyMeProject) useChatStore.setState({ onlyMeChatIn: onlyMeProject });
  }, [onlyMeProject]);

  // ── Store → URL sync ──────────────────────────────────────────────
  // When streaming completes and assigns a convId to a temp slot, update URL.
  // Uses window.history.replaceState so the URL bar updates without a full
  // navigation. NOTE: Next.js 15 intercepts replaceState — useSearchParams
  // DOES update, which can re-trigger the URL→Store effect above. The
  // urlSyncingRef flag plus the newChat handler's URL cleanup prevent
  // infinite loops and stale re-activation. On page reload the
  // conversationId will be picked up from the URL as expected.
  useEffect(() => {
    if (embedded) return;
    const unsubscribe = useChatStore.subscribe((state, prev) => {
      if (urlSyncingRef.current) return;

      const slotId = state.activeSlotId;
      if (!slotId) return;

      const slot = state.slots[slotId];
      const prevSlot = prev.activeSlotId === slotId ? prev.slots[slotId] : null;

      // If convId changed from null to a real value, update URL
      if (slot?.isTemporaryChat) return;
      if (slot?.convId && (!prevSlot || prevSlot.convId !== slot.convId)) {
        // A chat started on a project's home goes on with the home's open: its project's answer still holds.
        if (prevSlot && !prevSlot.convId) continueOpenAsChat(slot.convId, slot.conversationProjectId ?? null);
        const loc = new URLSearchParams(window.location.search);
        const rawAid = slot.threadAgentId ?? loc.get('agentId');
        const aid = rawAid?.trim() ? rawAid : null;
        // A thread can't be scoped to both an agent and a project — agentId wins,
        // mirroring buildChatHref()'s precedence.
        const rawPid = aid ? null : (slot.projectId ?? loc.get('projectId'));
        const pid = rawPid?.trim() ? rawPid : null;
        const q = new URLSearchParams();
        if (aid) q.set('agentId', aid);
        else if (pid) q.set('projectId', pid);
        q.set('conversationId', slot.convId);
        window.history.replaceState(null, '', `/chat/?${q.toString()}`);
      }
    });
    return unsubscribe;
  }, [embedded]);

  // ── Slot initialization (load history for non-temp slots) ─────────
  useEffect(() => {
    if (!activeSlotId || !hasActiveSlot) return;
    if (!activeSlotToLoad) return; // already loaded or new chat
    if (activeSlotIsTemp) return; // temp slots don't have history

    const convId = activeSlotConvId;
    if (!convId) return;

    let cancelled = false;
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    const generationOf = () => useChatStore.getState().slots[activeSlotId]?.refreshGeneration ?? 0;
    // A notification can invalidate the conversation while this request is in flight; a response
    // fetched before that is stale. Refetch at once a few times; past that, back off and start over,
    // so a stale response (or error) never marks the slot initialized.
    const MAX_REFETCHES = 3;
    const RETRY_DELAY_MS = 500;

    const retryStale = (attempt: number): Promise<void> | undefined => {
      if (attempt < MAX_REFETCHES) return loadHistory(attempt + 1);
      retryTimer = setTimeout(() => {
        if (!cancelled) void loadHistory(0);
      }, RETRY_DELAY_MS);
      return undefined;
    };

    const loadHistory = async (attempt = 0): Promise<void> => {
      const generation = generationOf();
      // Where the chat is counts only in the open this read is asked in (`conversationProjectOpen`).
      const askedInOpen = currentOpenSeq();
      const askedWhere = whereAsked();
      try {
        // A failure that may pass is tried again, and the page says so: no toast for it.
        const options = { ...chatExtension.history.loadOptions(), quietWhenTransient: true };
        const detail = await forFirstScreen(
          historyAndShareAgentId
            ? AgentsApi.fetchAgentConversation(historyAndShareAgentId, convId, options)
            : ChatApi.fetchConversation(convId, undefined, undefined, options),
        );
        if (cancelled) return;
        if (generationOf() !== generation) {
          return retryStale(attempt);
        }
        const slotBefore = useChatStore.getState().slots[activeSlotId];
        // An answer is being written here by now: its rows stay, and the history loads again once it has ended.
        if (slotBefore?.isStreaming || slotBefore?.stopping) {
          useChatStore.getState().updateSlot(activeSlotId, {
            isInitialized: true,
            failedLoad: { count: slotBefore.failedLoad?.count ?? 1, at: Date.now() },
          });
          return;
        }

        const messages = detail.messages;
        const isOwner = detail.conversation.access?.isOwner ?? false;
        // Agent threads are not shared from the UI; only a shared chat can be continued privately.
        const isShared =
          !historyAndShareAgentId && (detail.conversation as { isShared?: boolean }).isShared === true;
        const apiPagination = detail.pagination;
        const modelInfo = pickModelInfoFromConversationBundle({
          modelInfo: detail.conversation.modelInfo,
          messages: detail.messages,
        });

        // Always reset filters so pills from a previously viewed conversation
        // don't persist if this conversation carries no filter history.
        useChatStore.getState().setFilters({ apps: [], kb: [] });
        // The address's project when the chat is in it, read now: what the view shows meanwhile must not restart this read.
        const restoreProjectId =
          addressProjectIdRef.current && projectIdOf(detail.conversation) === addressProjectIdRef.current
            ? addressProjectIdRef.current
            : null;
        if (restoreProjectId) useChatStore.getState().setProjectKnowledgeScope(null);

        // Restore filter state from the latest question, which brings back the selected
        // connectors/collections after a hard refresh. It decides even when it carried no scope (an API
        // caller that sent no filters): in an agent chat it ran on the agent's own sources, elsewhere on
        // none narrowed, which the reset above already holds. In a project chat one before it may (`filtersToRestore`).
        const forAgentChat = Boolean(historyAndShareAgentId);
        const asked = messages.filter(
          (msg) =>
            msg.messageType === 'user_query' && opensTurn(msg.content) && chatExtension.history.restoresFiltersOf(msg, { isOwner })
        );
        const lastAsked = asked.at(-1);
        const latest = lastAsked && {
          ...lastAsked,
          appliedFilters: filtersToRestore(asked.map((msg) => msg.appliedFilters), !forAgentChat && Boolean(restoreProjectId)),
        };

        if (latest) restoreAppliedFilters(latest.appliedFilters, forAgentChat, restoreProjectId);
        // Access may have changed since the question was asked: a source the person can't open now shows as one, and is
        // not sent. An agent's and a project's sources are the server's to say.
        if (!forAgentChat && !restoreProjectId) {
          noteDeletedSources(messages.map((msg) => msg.appliedFilters));
          void checkSources(useChatStore.getState().settings.filters);
        }
        // The effort the last question was sent with, unless one was chosen since the page opened. From the question,
        // not the chat: the chat keeps an old effort when a later question is sent without one.
        const effortCtx = ctxKeyFromAgent(historyAndShareAgentId);
        const sentEffort = isOwner ? latest?.modelInfo?.reasoningEffort : undefined;
        if (sentEffort && useChatStore.getState().settings.reasoningEffort[effortCtx] === undefined) {
          useChatStore.getState().setReasoningEffortForCtx(effortCtx, sentEffort);
        }
        replayComposerFilters(activeSlotId, messages, (msg) => chatExtension.history.restoresFiltersOf(msg, { isOwner }));

        const { messages: formattedMessages, unansweredAskUserQuestion } = loadHistoricalMessages(messages, {
          runInProgress: detail.conversation.status === 'Inprogress',
        });
        const remoteRunId = detail.conversation.status === 'Inprogress' && isOwner ? remoteRunIdOf(messages) : null;
        const isTemporary = (detail.conversation as { isTemporary?: boolean }).isTemporary === true;
        useChatStore.getState().updateSlot(activeSlotId, {
          messages: formattedMessages,
          rawMessages: messages,
          isInitialized: true,
          hasLoaded: true,
          failedLoad: null,
          loadRefused: false,
          remoteRunInProgress: detail.conversation.status === 'Inprogress',
          remoteRunId,
          // A reload while the Stop already sent is pending keeps it pending, so the same run is not cancelled twice.
          remoteStopRequested: Boolean(remoteRunId && slotBefore?.remoteStopRequested && slotBefore.remoteRunId === remoteRunId),
          isOwner,
          isShared,
          openedTemporaryChat: isTemporary,
          // This tab's own, opened by its address again: leaving it deletes it as before.
          ...(isTemporary && readTemporaryChatSession()?.conversationId === convId ? { isTemporaryChat: true } : {}),
          durable: (detail.conversation as { durable?: boolean }).durable === true,
          ...(typeof detail.conversation.access?.accessLevel === 'string'
            ? { accessLevel: detail.conversation.access.accessLevel }
            : {}),
          sharedByName: sharerName(detail.conversation.sharedBy),
          sharedWith: detail.conversation.sharedWith ?? null,
          projectVisibility: detail.conversation.projectVisibility ?? null,
          forkedFrom: detail.conversation.forkedFrom ?? null,
          scheduleOrigin: scheduleOriginOf(detail.conversation),
          forks: detail.conversation.forks ?? [],
          ...chatExtension.history.detailFields(detail.conversation, slotBefore),
          conversationTitle: detail.conversation.title || undefined,
          messagePagination: {
            currentPage: apiPagination.page,
            hasOlderMessages: apiPagination.hasNextPage,
            isLoadingOlder: false,
          },
          ...(modelInfo ? { conversationModelInfo: modelInfo } : {}),
          // A move made here while this read was out is newer than what it says.
          ...(movedSince(convId, askedWhere)
            ? {}
            : {
                // A project conversation opened from anywhere stays project-scoped (UX3 PS-2), one in none is in none.
                projectId:
                  'projectId' in detail.conversation && detail.conversation.projectId
                    ? String(detail.conversation.projectId)
                    : null,
                conversationProjectId: projectIdOf(detail.conversation),
                conversationProjectOpen: askedInOpen,
              }),
          pendingAskUserQuestion: unansweredAskUserQuestion,
        });
        // Not asked here whether runs are followed: the flags may not have answered yet, and this load runs only once.
        void resumeActiveDurableRunForSlot(
          activeSlotId,
          historyAndShareAgentId ?? undefined,
          convId,
          detail.conversation.activeRunId,
        );
      } catch (error) {
        if (!cancelled && generationOf() !== generation) {
          return retryStale(attempt);
        }
        const failureFields = chatExtension.history.loadFailureFields(error);
        const failedBefore = useChatStore.getState().slots[activeSlotId]?.failedLoad;
        if (!failureFields && !failedBefore) console.error('Failed to load conversation history:', error);
        if (!cancelled) {
          // Where the chat is stays unknown in this open: the plain view shows now.
          useChatStore.getState().chatProjectNotLearnt(convId, askedInOpen);
          // Marked as initialized, and tried again by itself when it may pass (`useLoadRetry`). isOwner is
          // left untouched: a transient fetch failure shouldn't flip the share
          // button off for an actual owner.
          useChatStore.getState().updateSlot(activeSlotId, {
            isInitialized: true,
            failedLoad:
              !failureFields && isTransientError(error)
                ? { count: (failedBefore?.count ?? 0) + 1, at: Date.now(), ...(isProcessedError(error) && error.statusCode === 429 ? { busy: true } : {}) }
                : null,
            loadRefused: !failureFields && !isTransientError(error) && isProcessedError(error) && !isRequestCancelledError(error),
            ...failureFields,
          });
          // The API client already explains HTTP failures in its own toast.
          if (!failedBefore && !isProcessedError(error) && useServicesHealthStore.getState().apiServerReachable) {
            toast.error(t('chat.toasts.loadConversationFailed'));
          }
        }
      }
    };

    loadHistory();

    return () => {
      cancelled = true;
      if (retryTimer !== undefined) clearTimeout(retryTimer);
    };
  }, [activeSlotId, hasActiveSlot, activeSlotToLoad, activeSlotIsTemp, activeSlotConvId, historyAndShareAgentId, t]);
  useLoadRetry(activeSlotId);

  // A run that outlived a refresh finishes on the server; reload once it has.
  useRemoteRunPoll(
    activeSlotId,
    activeSlotConvId,
    historyAndShareAgentId,
    activeSlotRemoteRunInProgress && activeSlotIsInitialized && !activeSlotIsStreaming,
  );

  // When sidebar/list rows arrive after the URL+slot are ready, backfill
  // `modelInfo` from GET /conversations (before history fetch completes)
  const conversations = useChatStore((s) => s.conversations);
  const sharedConversations = useChatStore((s) => s.sharedConversations);
  const agentConversations = useChatStore((s) => s.agentConversations);
  useEffect(() => {
    if (!conversationId || !activeSlotId) return;
    const store = useChatStore.getState();
    const slot = store.slots[activeSlotId];
    if (!slot || slot.convId !== conversationId) return;
    if (slot.conversationModelInfo) return;
    const fromList = findModelInfoInConversationLists(store, conversationId, historyAndShareAgentId);
    if (fromList) {
      store.updateSlot(activeSlotId, { conversationModelInfo: fromList });
    }
  }, [
    conversations,
    sharedConversations,
    agentConversations,
    conversationId,
    activeSlotId,
    historyAndShareAgentId,
  ]);

  // Restore model + mode for the active thread (per-slot `conversationModelInfo`)
  const modelCtxKey = useMemo(
    () => ctxKeyFromAgent(historyAndShareAgentId),
    [historyAndShareAgentId]
  );
  const prevSlotStreamingRef = useRef(false);
  useEffect(() => {
    if (!activeSlotId || !activeSlotConversationModelInfo) return;
    // Skip mode restoration when modelInfo was set by a stream that just completed —
    // the user's chosen mode should persist across turns in the same session.
    const wasStreaming = prevSlotStreamingRef.current;
    prevSlotStreamingRef.current = activeSlotIsStreaming;
    // Restoring would also bring back agent mode, which an embed does not have.
    if (wasStreaming || activeSlotIsStreaming || embedded) return;
    applyConversationModelInfoToStore(activeSlotConversationModelInfo, modelCtxKey);
  }, [activeSlotId, activeSlotConversationModelInfo, modelCtxKey, activeSlotIsStreaming, embedded]);

  // Handle suggestion click - send message through runtime
  const handleSuggestionClick = (suggestion: ChatSuggestion) => {
    // If no slot exists yet (new chat), create one first
    if (!activeSlotId) {
      const store = useChatStore.getState();
      const newSlotId = store.createSlot(null);
      store.setActiveSlot(newSlotId);
      useComposerFiltersStore.getState().adoptNewChat(newSlotId);
      if (agentId) {
        store.updateSlot(newSlotId, {
          threadAgentId: agentId,
          agentStreamTools:
            store.agentStreamTools === null ? null : [...store.agentStreamTools],
        });
      } else if (projectId) {
        store.updateSlot(newSlotId, newProjectChatFields(projectId, store.onlyMeChatIn));
      }
    }

    aui.thread().append({
      role: 'user',
      content: [{ type: 'text', text: suggestion.text }],
      startRun: true,
    });
  };

  // ── Project new-chat resting state ──────────────────────────────────
  // `/chat/?projectId=…` with no conversationId is the project's new-chat
  // view. The composer lives in `ChatInputWrapper` (same as normal chat)
  // and sends in-place — no navigation, no page transition. The project
  // settings workspace (Instructions, Files, Tools, Members) is at
  // `/projects?projectId=…` and linked from the sidebar.
  //
  // The loaded detail also drives the composer's allow-list (connectors,
  // collections, tools) via `useProjectScopeHydration`. The project workspace
  // writes its edits into the shared cache, so the composer follows them.
  // What this open of the chat or project was told decides, not what an earlier open read: the person may have been
  // added or removed since (see `useOpenProjectDetail`).
  useOpenEndsOnLeave();
  const {
    project: projectDetail,
    unavailable: projectUnavailable,
    gone: projectGone,
  } = useOpenProjectDetail(addressProjectId);
  // The page's own rewrite of the address (the chat's project added, corrected or dropped): the same open goes on.
  const replaceAddress = useCallback(
    (href: string) => {
      expectAddress(href);
      window.history.replaceState(null, '', href);
      router.replace(href);
    },
    [router],
  );
  useEffect(() => {
    if (!projectUnavailable) return;
    // An open chat whose project this person can't open (a link that names it, sent to someone outside it) stays open
    // in the plain view, and nothing says there was a project.
    if (projectGone && conversationId) {
      replaceAddress(chatHrefWithProject(window.location.search, null));
      return;
    }
    // A project the user can't open (deleted, left, never theirs) left them a working composer inside a nameless
    // project: back to a plain chat, saying nothing. Only a real failure (5xx, no network) says it failed.
    if (projectGone) {
      router.replace(buildChatHref({ conversationId }));
      return;
    }
    toast.error(t('chat.projects.workspace.failedToLoad'));
  }, [addressProjectId, projectUnavailable, projectGone]);
  useOpenInProject({
    conversationId,
    addressProjectId,
    enabled: !embedded && projectsEnabled && !agentId,
    replace: replaceAddress,
  });
  useConfirmChatProject({ conversationId, addressProjectId, enabled: !embedded && projectsEnabled && !agentId });
  const shownProjectDetail = projectId ? projectDetail : null;
  // The composer is scoped to the project only once this open confirmed the chat is in it and was told yes.
  useProjectScopeHydration(shownProjectDetail);
  const projectName = shownProjectDetail?.name ?? null;
  const projectColor = shownProjectDetail?.color ?? null;

  // ── Consume pending chat context from widget ──────────────────────
  const pendingConsumedRef = useRef(false);
  useEffect(() => {
    if (conversationId || pendingConsumedRef.current) return;

    const pending = usePendingChatStore.getState().consumePending();
    if (!pending) return;
    pendingConsumedRef.current = true;

    const store = useChatStore.getState();

    // A fresh slot unless the active one is an idle, empty new chat: reusing a
    // running or finished thread would show its Stop button and append there.
    let slotId = store.activeSlotId;
    const activeSlot = slotId ? store.slots[slotId] : undefined;
    if (!slotId || !activeSlot || activeSlot.isStreaming || activeSlot.stopping || activeSlot.messages.length > 0) {
      slotId = store.createSlot(null);
      store.setActiveSlot(slotId);
    }
    if (agentId) {
      store.updateSlot(slotId, {
        threadAgentId: agentId,
        agentStreamTools:
          store.agentStreamTools === null ? null : [...store.agentStreamTools],
      });
    } else if (projectId) {
      store.updateSlot(slotId, { projectId });
      // Before the send below, which goes out before this page has read the project.
      if (pending.projectPick) {
        const { knowledge, tools } = pending.projectPick;
        store.restoreProjectKnowledgeScope(projectId, knowledge, tools, knowledge !== null);
      }
    }

    // 1. Set collection filters so they scope the AI query
    // The handed-over scope replaces whatever an earlier chat left in the
    // filters; with no scope the question searches everything.
    const collections = pending.pageContext.collections ?? [];
    const selectedNodes = pending.pageContext.selectedNodes ?? [];
    if (collections.length === 0 && selectedNodes.length === 0) {
      store.setFilters({ apps: [], kb: [] });
    }
    if (collections.length > 0) {
      store.setFilters({ apps: [...new Set(collections.map((c) => c.id))], kb: [] });

      const cache = { ...store.collectionNamesCache };
      collections.forEach((c) => {
        cache[c.id] = c.name;
      });
      store.setCollectionNamesCache(cache);

      // Store for the streaming UI (pending collection cards on the message)
      store.updateSlot(slotId, {
        pendingCollections: collections.map((c) => ({
          id: c.id,
          name: c.name,
          kind: 'collectionRoot' as const,
        })),
      });
    }

    if (selectedNodes.length > 0) {
      restoreAppliedFilters(appliedFiltersFromNodes(selectedNodes), false);
    }

    // 2. Apply any settings overrides from the widget
    if (pending.settings) {
      if (pending.settings.mode) store.setMode(pending.settings.mode);
      if (pending.settings.queryMode) store.setQueryMode(pending.settings.queryMode);
      if (pending.settings.agentStrategy) store.setAgentStrategy(pending.settings.agentStrategy);
    }

    if (!pending.message.trim() && !pending.attachments?.length) return;

    // The sources the message named scope this question, and show as chips in it: the request reads their kinds and
    // names from the caches.
    const named = pending.mentions ?? [];
    if (named.length > 0) {
      const { names, meta } = mentionMeta(named);
      const now = useChatStore.getState();
      now.setCollectionNamesCache({ ...now.collectionNamesCache, ...names });
      now.setCollectionMetaCache({ ...now.collectionMetaCache, ...meta });
    }

    // 3. Auto-send the message through the runtime. Attachments arrive
    // pre-uploaded (the widget triggered the upload at attach-time), so we
    // forward the refs verbatim — same shape as a regular send from the
    // main composer.
    aui.thread().append({
      role: 'user',
      content: [{ type: 'text', text: pending.message }],
      metadata: {
        custom: {
          collections: collections.length > 0 ? collections : undefined,
          attachments:
            pending.attachments && pending.attachments.length > 0
              ? pending.attachments
              : undefined,
          mentionIds: named.length > 0 ? named.map((node) => node.id) : undefined,
          ...chatExtension.send.handoffCustom(pending.extra),
        },
      },
      startRun: true,
    });
  }, [conversationId, aui, activeSlotId, agentId, projectId]);

  const isMobile = useIsMobile();
  const isBelowDesktop = useIsBelowDesktop();
  const agentContextDisplayName = useChatStore((s) => s.agentContextDisplayName);

  // Render decisions
  /** Profile from GET /api/v1/users/:id — auth-store `user` is often null (not persisted with tokens). */
  const profile = useUserStore((s) => s.profile);
  const isAdmin = useUserStore(selectIsAdmin);
  const setupChat = useSetupChat(!embedded);
  const demoDataActive = useDemoDataActive();
  // Unknown reads as shown, as before the switch existed.
  const demoHidden = useDemoDataStatus({ shown: !conversationId })?.include === false;
  const greetingName = useMemo(() => {
    const fallback = viewerName?.trim() ?? '';
    if (!profile) return fallback;
    const full = profile.fullName?.trim();
    if (full) return full;
    const first = profile.firstName?.trim();
    if (first) return first;
    const email = profile.email?.trim();
    if (email?.includes('@')) {
      const local = email.split('@')[0];
      if (local) return local;
    }
    return fallback;
  }, [profile, viewerName]);

  // Share state. The panel belongs to the chat it was opened on: this page shows one chat after another, and a panel left
  // open (Back on a phone) must not go on to share the next.
  const [shareOpenFor, setShareOpenFor] = useState<string | null>(null);
  const isShareSidebarOpen = shareOpenFor !== null && shareOpenFor === conversationId;
  const setIsShareSidebarOpen = useCallback(
    (open: boolean) => setShareOpenFor(open ? conversationId ?? null : null),
    [conversationId],
  );
  const shownConversation = useRef(conversationId);
  useEffect(() => {
    if (shownConversation.current === conversationId) return;
    shownConversation.current = conversationId;
    setShareOpenFor(null);
  }, [conversationId]);
  const [sharedMembers, setSharedMembers] = useState<SharedAvatarMember[]>([]);

  const chatShareAdapter = chatSlots.useConversationShareAdapter(conversationId, historyAndShareAgentId);

  // Share follows the access view: the owner by default, plain and agent chats alike. An edition may keep agent
  // threads (historyAndShareAgentId, set for both URL and restored threads) out of it.
  const showConversationShare =
    Boolean(
      conversationId &&
        chatShareAdapter &&
        conversationAccess.canShare &&
        (conversationAccess.shareAgentChats || !historyAndShareAgentId) &&
        !showsTemporaryChat
    );

  // A chat in a project: its owner sets in the Share panel whether the project's people can read it. An agent's chat is
  // in no project.
  const openChatInProject = useChatStore((s) =>
    Boolean(s.activeSlotId && s.slots[s.activeSlotId]?.conversationProjectId),
  );
  const showProjectSharing =
    projectsEnabled && openChatInProject && conversationAccess.isOwner === true && !historyAndShareAgentId;

  useEffect(() => {
    if (!showConversationShare && isShareSidebarOpen) {
      setIsShareSidebarOpen(false);
    }
  }, [showConversationShare, isShareSidebarOpen, setIsShareSidebarOpen]);

  const forkDialog = forkMode({
    served: continuePrivatelyServed,
    conversationId: conversationId ?? null,
    isOwner: activeSlotIsOwner,
    isShared: activeSlotIsShared,
    agentThread: Boolean(historyAndShareAgentId),
  });

  const handleContinuedPrivately = useCallback(
    (copyId: string) => {
      useChatStore.getState().bumpConversationsVersion();
      // A fork of an agent conversation is that agent's conversation: it opens only under its agent.
      router.push(buildChatHref({ conversationId: copyId, agentId: historyAndShareAgentId }));
    },
    [router, historyAndShareAgentId]

  );

  const chatHeader = chatSlots.useChatHeader({
    slotId: activeSlotId,
    conversationId,
    threadAgentId: historyAndShareAgentId,
    pageAgentId: agentId,
    showConversationShare,
    openShare: () => setIsShareSidebarOpen(true),
  });
  const onHeaderShareOpenChange = chatHeader.onShareOpenChange;
  const handleShareOpenChange = useCallback(
    (open: boolean) => {
      setIsShareSidebarOpen(open);
      onHeaderShareOpenChange?.(open);
    },
    [onHeaderShareOpenChange, setIsShareSidebarOpen],
  );

  const handleShareClick = useCallback(() => {
    if (!chatShareAdapter) return;
    setIsShareSidebarOpen(true);
  }, [chatShareAdapter, setIsShareSidebarOpen]);

  // ── Load shared members for header avatars ───────────────────────
  // From the `sharedWith` the open conversation was loaded with (or the last
  // share/unshare answer), built the same way as the share sidebar's rows.
  // Only the slot the URL names: while switching chats the previous slot is
  // still active for a render.
  const activeSlotSharedWith = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.sharedWith ?? null : null
  );
  const headerSharedWith =
    showConversationShare && activeSlotConvId === conversationId ? activeSlotSharedWith : null;
  useEffect(() => {
    // The owner is not in the avatar row, so a chat shared with nobody needs no lookup.
    if (!headerSharedWith?.length) {
      setSharedMembers([]);
      return;
    }

    let cancelled = false;

    toChatSharedMembers(headerSharedWith).then((members) => {
      if (cancelled) return;
      setSharedMembers(
        members
          .filter((m) => !m.isOwner)
          .map((m) => ({
            id: m.id,
            name: m.name,
            avatarUrl: m.avatarUrl || undefined,
            type: m.type,
          }))
      );
    }).catch(() => {
      // Non-fatal — header just shows without avatars
    });

    return () => {
      cancelled = true;
    };
  }, [headerSharedWith]);

  const emptyState = chatSlots.useEmptyState({
    slotId: activeSlotId,
    onPick: (text) => handleSuggestionClick({ id: 'empty-state', text, icons: [] }),
  });

  useEffect(() => {
    return useChatStore.subscribe((state, prev) => {
      const slot = state.activeSlotId ? state.slots[state.activeSlotId] : null;
      if (!slot?.isTemporaryChat || !slot.convId) return;
      const prevSlot =
        prev.activeSlotId === state.activeSlotId ? prev.slots[prev.activeSlotId] : null;
      // Only persist when this thread first gets an id. Writing on every
      // store update re-saves a purged id while URL-sync still has the
      // temporary slot active, so F5 would reopen a deleted chat.
      if (prevSlot?.convId === slot.convId) return;
      writeTemporaryChatSession(slot.convId);
    });
  }, []);

  // Tab close vs refresh: pagehide fires for both. Mark a pending purge on
  // hide; on the next load, sessionStorage still present means F5 (cancel),
  // empty means the tab closed (hard-delete).
  useEffect(() => {
    const closedIds = closedTemporaryChats();
    if (closedIds.length > 0) {
      // The access token lives in memory only, so on a fresh load it exists once the session is restored.
      void restoreSession().then(() => {
        // Signed out: the marks stay for a later visit.
        if (useAuthStore.getState().accessToken) closedIds.forEach((id) => void purgeTemporaryChat(id));
      });
    }

    const onPageHide = (event: PageTransitionEvent) => {
      if (event.persisted) return;
      const store = useChatStore.getState();
      const slot = store.activeSlotId ? store.slots[store.activeSlotId] : null;
      if (!slot?.isTemporaryChat || !slot.convId) return;
      markTemporaryChatPurgePending(slot.convId);
    };
    window.addEventListener('pagehide', onPageHide);
    return () => window.removeEventListener('pagehide', onPageHide);
  }, []);

  // Show new chat view when no active slot, or slot is new with no messages
  const showNewChatView = !activeSlotId || (
    hasActiveSlot &&
    activeSlotIsTemp &&
    activeSlotMsgCount === 0 &&
    !activeSlotIsStreaming
  );
  // Search mode: show the results view once a query is submitted, so empty and failed
  // searches show their state instead of falling back to the welcome screen.
  const mode = useChatStore((s) => s.settings.mode);
  const hasSearchQuery = useChatStore((s) => s.searchQuery !== '');
  const isSearching = useChatStore((s) => s.isSearching);
  const showSearchView = mode === 'search' && (hasSearchQuery || isSearching) && !conversationId;

  // Sending a message leaves the new-chat view, so the normal chat takes over.
  const showSetupChat =
    setupChat.visible && showNewChatView && !showSearchView && !agentId && !projectId && !activeSlotIsTemporaryChat && !embedded;

  // Show loading state when slot exists but hasn't loaded history yet, or while this open still waits to learn
  // whether the project the address names may show (`useShownProject`).
  const showLoading = hasActiveSlot && (!activeSlotIsInitialized || projectViewWaiting);

  // Initial-load gate: when the URL carries a conversationId on first render,
  // the URL → store sync effect hasn't attached the slot yet, so we'd briefly
  // flash the "new chat" view. Render a full-page loader until the slot
  // attaches AND its history has finished loading.
  const showInitialLoading =
    conversationId != null && (!activeSlotId || !activeSlotIsInitialized);

  // Hide chat input when the access view says the user cannot send. While ownership is not yet
  // known, an existing chat that is still loading must not show the composer, or a recipient sees
  // it until the chat arrives. Otherwise (a new chat, or a chat whose ownership could not be read)
  // it stays visible.
  const sharedByName = useChatStore((s) => (activeSlotId ? s.slots[activeSlotId]?.sharedByName ?? null : null));
  const showLoadRefused = activeSlotLoadRefused && !showInitialLoading && !showLoading && !showSearchView && !showNewChatView;
  const showChatInput =
    conversationAccess.showComposer &&
    !showLoadRefused &&
    !(conversationAccess.isOwner === null && (showInitialLoading || showLoading));
  // Its empty box holds the place meanwhile, so nothing moves when the composer arrives.
  const showComposerSkeleton = conversationAccess.showComposer && !showChatInput && !showLoadRefused;

  // ── Split-pane layout: chat left | drag handle | preview right ────────────
  // Desktop only: on phones and tablets the two columns leave the document too narrow.
  const showSplitPane = !!previewFile && previewMode === 'sidebar' && !isBelowDesktop;
  const backgroundAgentsOpen = useBackgroundAgentsOpen(conversationId);
  const activityPanel = useActivityPanelLayout(isMobile, showSplitPane);
  // Kept a moment after they close, so the activity and background agents panels slide out.
  const activityShown = useLingeringValue(activityPanel.visible || null);
  const backgroundAgentsShown = useLingeringValue((backgroundAgentsOpen && !activityPanel.visible) || null);
  // The split keeps its preview a moment after it closes, so the preview slides out before the chat widens.
  const splitShown = useLingeringValue(showSplitPane || null);
  // The docked viewer slides out only when the preview closed from it. A fullscreen Close has already let the file go
  // (a byte-range source is destroyed), so the docked viewer must not mount on it again.
  const [wasDocked, setWasDocked] = useState(false);
  const dockedShown = showSplitPane || (!previewFile && wasDocked);
  if (dockedShown !== wasDocked) setWasDocked(dockedShown);
  // Fullscreen hands back to whichever preview it was opened from.
  const exitFullscreenModeRef = useRef<'sidebar' | 'panel'>('sidebar');

  // ── Auto-close preview when the active conversation changes ──────────────
  // Tracks the previous conversationId so we only clear on actual changes,
  // not on the initial mount.
  // Embedded, the URL names no conversation: the active slot (it keeps its id once its chat is saved) stands in.
  const openChatKey = embedded ? activeSlotId : conversationId;
  const prevConversationIdRef = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    if (prevConversationIdRef.current === undefined) {
      // First render — just record the current value, no action
      prevConversationIdRef.current = openChatKey;
      return;
    }
    if (prevConversationIdRef.current !== openChatKey) {
      prevConversationIdRef.current = openChatKey;
      clearPreview();
      // The drawer shows one answer's run; another conversation opens with it closed (CTL-3).
      useActivityPanelStore.setState({ open: false, sheetOpen: false, run: null });
    }
  }, [openChatKey, clearPreview]);

  // CJ-3: the job details panel follows the URL (`&job=…[&section=…]`, `&ask=…`); after the close above on purpose.
  // Embedded, the frame's URL is not the chat's: no `job` or `ask` is read from it or written back.
  useJobPanelUrl(embedded ? NO_URL_PARAMS : searchParams, { conversationId, agentId, isMobile });

  // ── Collapse nav sidebar when split-pane preview opens, restore on close ──
  const didAutoCollapseNavRef = useRef(false);
  useEffect(() => {
    const store = useSidebarWidthStore.getState();
    if (showSplitPane) {
      if (!store.isNavCollapsed) {
        store.setNavCollapsed(true);
        didAutoCollapseNavRef.current = true;
      }
    } else {
      if (didAutoCollapseNavRef.current) {
        store.setNavCollapsed(false);
        didAutoCollapseNavRef.current = false;
      }
    }
  }, [showSplitPane]);

  // If the user manually expands the sidebar while the preview is open, forget
  // that we auto-collapsed it so closing the preview doesn't re-collapse it.
  const prevIsNavCollapsedRef = useRef(isNavCollapsed);
  useEffect(() => {
    const wasCollapsed = prevIsNavCollapsedRef.current;
    prevIsNavCollapsedRef.current = isNavCollapsed;
    if (
      showSplitPane &&
      didAutoCollapseNavRef.current &&
      wasCollapsed &&
      !isNavCollapsed
    ) {
      // User manually expanded → relinquish ownership of the collapsed state
      didAutoCollapseNavRef.current = false;
    }
  }, [isNavCollapsed, showSplitPane]);
  // ─────────────────────────────────────────────────────────────────────────

  // A smaller window (or a width saved on a bigger screen) must still leave the preview room.
  const [chatPanelWidthPx, setChatPanelWidthPx] = useSplitWidth(() => {
    if (typeof window === 'undefined') return CHAT_PANEL_DEFAULT_PX;
    const saved = parseInt(localStorage.getItem(CHAT_PANEL_LS_KEY) ?? '', 10);
    return Number.isFinite(saved) && saved >= CHAT_PANEL_MIN_PX ? saved : CHAT_PANEL_DEFAULT_PX;
  });
  const chatPanelWidthRef = useRef(chatPanelWidthPx);
  useLayoutEffect(() => {
    chatPanelWidthRef.current = chatPanelWidthPx;
  }, [chatPanelWidthPx]);

  // Holds the in-progress drag cleanup so useEffect can cancel it if the
  // component unmounts while the user is dragging the resize handle.
  const splitResizeCleanupRef = useRef<(() => void) | null>(null);

  const beginSplitResize = useCallback((e: React.PointerEvent) => {
    e.preventDefault();
    const startX = e.clientX;
    const startW = chatPanelWidthRef.current;
    document.body.style.cursor = 'col-resize';
    document.body.style.userSelect = 'none';
    let finalW = startW;
    const move = (ev: PointerEvent) => {
      finalW = clampSplitWidth(Math.max(CHAT_PANEL_MIN_PX, startW + (ev.clientX - startX)), window.innerWidth);
      setChatPanelWidthPx(finalW);
    };
    const cleanup = () => {
      window.removeEventListener('pointermove', move);
      window.removeEventListener('pointerup', cleanup);
      document.body.style.cursor = '';
      document.body.style.userSelect = '';
      splitResizeCleanupRef.current = null;
      try {
        localStorage.setItem(CHAT_PANEL_LS_KEY, String(finalW));
      } catch {
        /* ignore */
      }
    };
    splitResizeCleanupRef.current = cleanup;
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', cleanup);
  }, []);

  // Cancel any in-flight drag if the component unmounts mid-gesture
  useEffect(() => () => { splitResizeCleanupRef.current?.(); }, []);
  // ─────────────────────────────────────────────────────────────────────────

  // Nothing of the chat could be loaded yet: the page says so, with Try again, while it tries again by itself.
  const showLoadFailed = activeSlotLoadFailed && !showInitialLoading && !showLoading && !showSearchView && !showNewChatView;
  // A chat drawn by an extension's own list keeps that list, the composer docked in it, while it loads again: the
  // list shows its own loader, and the composer stays as it is, with what is typed in it.
  const keepOwnList = conversationAccess.ownMessageList === true && hasActiveSlot && !projectViewWaiting && !showSearchView && !showNewChatView && !showLoadFailed && !showLoadRefused;
  const showMessageList = keepOwnList || (!(showInitialLoading || showLoading || showLoadFailed || showLoadRefused) && !showSearchView && !showNewChatView);
  // The list docks the composer at its foot, its own or an extension's; an extension's empty state stands in for the
  // list, so the composer keeps its own row then.
  const dockComposer = showMessageList && emptyState == null;
  // The list scrolls under the top bar, from the pane's top edge, and dissolves into its fade. Not in an agent chat,
  // whose own header sits there, nor where an extension draws its own list.
  const listUnderBar = dockComposer && !historyAndShareAgentId && !conversationAccess.ownMessageList;
  // How far below the bar's top the frame starts the list: an agent chat's header and a shared chat's list keep the
  // room the bar takes. The question outline reads it to find where the bar's fade ends.
  const frameTop = showNewChatView || listUnderBar
    ? undefined
    : isMobile
      ? historyAndShareAgentId
        ? '76px'
        : '60px'
      : historyAndShareAgentId
        ? '56px'
        : '40px';
  // A panel opened from the composer (filters, models) grows it upward over the page, as over an open chat's
  // list, instead of pushing the page down: the row keeps the height it has while no panel is open.
  const composerRowRef = useRef<HTMLDivElement>(null);
  const [composerRowHeight, setComposerRowHeight] = useState<number>();
  useEffect(() => {
    const row = composerRowRef.current;
    if (!row || dockComposer) return;
    const measure = () => {
      if (row.querySelector('[data-chat-expansion-panel]')) return;
      // The box animates down as a panel closes: take the height it settles at, or the page behind it jumps.
      const settling = (row.getAnimations?.({ subtree: true }) ?? []).filter(
        (animation) => animation.playState === 'running' && animation.effect?.getComputedTiming().endTime !== Infinity,
      );
      if (settling.length > 0) {
        void Promise.all(settling.map((animation) => animation.finished)).then(measure, measure);
        return;
      }
      setComposerRowHeight(row.offsetHeight);
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(row);
    return () => observer.disconnect();
  }, [dockComposer]);
  const composerColumn = (
    <Box
      // Side gutter from the shared column class, as the message column's.
      className="chat-column-gutter chat-composer-column"
      style={{
        ...chatContentColumnStyle(),
        paddingLeft: undefined,
        paddingRight: undefined,
        paddingTop: showChatInput || showComposerSkeleton ? 'var(--space-3)' : undefined,
        paddingBottom: 'var(--space-4)',
        // Its padding passes touches and clicks to the list under it, as the dock's gutters do; only what is in it
        // takes them (globals.css), so on a phone the strip above the box scrolls the chat.
        pointerEvents: 'none',
      }}
    >
      <chatSlots.ComposerBanners slotId={activeSlotId} hasMessages={activeSlotMsgCount > 0} />
      {/* Docked at the bottom on every view, a new chat included, so the composer
          does not move when the first message is sent. */}
      {showSetupChat && setupChat.current && (
        <SetupStepCard
          step={setupChat.current}
          mailDone={setupChat.mailDone}
          locked={setupChat.steps?.find((s) => s.id === setupChat.current)?.locked}
          onSkip={setupChat.skip}
          onSaved={setupChat.refresh}
        />
      )}
      {showChatInput && <ChatInputWrapper />}
      {showComposerSkeleton && <ComposerSkeleton />}
      {/* A new chat shows it under the greeting; a phone keeps the room for the conversation. */}
      {!showNewChatView && showChatInput && !isMobile && (
        <SourcesSettingUpNotice style={{ marginTop: 'var(--space-2)' }} />
      )}
      {conversationAccess.readOnlyNote && (
        <SharedReadOnlyNote ownerName={sharedByName} onNewChat={() => useCommandStore.getState().dispatch('newChat')} />
      )}
      {/* Phones show no links, so nothing under the composer appears or goes at Send. */}
      {!isMobile && !embedded && <ChatFooterLinks />}
    </Box>
  );
  // The composer stands under the page until the chat has a list, then docks in the list it has: its own, or an
  // extension's. The same box moves there, so nothing typed meanwhile is lost: another person's first message can land,
  // or an own chat become a shared one, in the middle of a word.
  const { place: composerPlace, node: composerNode } = useMovableNode(composerColumn);

  // Empty chat: just switch the mode off. With messages: the same exit as New chat, which deletes it.
  const closeTemporaryChat = () => {
    const store = useChatStore.getState();
    const slotId = store.activeSlotId;
    const current = slotId ? store.slots[slotId] : undefined;
    if (!slotId || !current) return;
    if (current.isTemporaryChat && !temporaryChatStarted(current)) {
      store.setTemporaryChat(slotId, false);
      clearTemporaryChatSession();
      return;
    }
    // New chat deletes one that was started here; one opened by its address is deleted by this button alone.
    if (!current.isTemporaryChat) deleteTemporaryChat(slotId);
    useCommandStore.getState().dispatch('newChat');
    // An answer being regenerated may still wait for the frame that names the run to stop: the stream needs its slot.
    if (!current.isTemporaryChat && !current.regenerateMessageId) store.evictSlot(slotId);
  };

  // ── Chat column body (shared between split-pane and full-width modes) ──────
  const chatColumnBody = (
    <>
      {/* Top-left of the chat column (position:relative parent) so it never
          overlaps the agent header or share buttons on the right. An open chat's
          title sits beside it; an agent chat's header names it. */}
      {!embedded && <SidebarExpandButton />}
      {/* The list runs under the top bar: the chat's title on its left, and the fade the transcript dissolves into. */}
      {listUnderBar && <ChatTitleBar />}

      {historyAndShareAgentId && (
        <AgentChatHeader
          agentId={historyAndShareAgentId}
          displayName={agentContextDisplayName}
          isMobile={isMobile}
          hasExpandButton={isBelowDesktop || isNavCollapsed}
          readOnly={conversationAccess.isOwner === false}
          hasShareGroup={!!showConversationShare}
        />
      )}

      {/* Share group, top-right. */}
      <ConversationHeaderOverlay
        conversationId={conversationId}
        backgroundAgents={conversationId ? <BackgroundAgentsButton isMobile={isMobile} onClosePreview={clearPreview} /> : null}
        grants={conversationId ? <ChatGrantsButton isMobile={isMobile} /> : null}
        shareGroup={chatHeader.render(
          showConversationShare || forkDialog === 'shared' ? (
            /* Share header group (owners only) and "Continue privately" (any participant of a shared chat) */
            <Flex align="center" gap="4">
              {forkDialog === 'shared' && conversationId && (
                <ContinuePrivately
                  conversationId={conversationId}
                  isOwner={activeSlotIsOwner === true}
                  onContinued={handleContinuedPrivately}
                />
              )}
              {showConversationShare && (
                <ShareHeaderGroup members={sharedMembers} onShareClick={handleShareClick} peopleCount={chatHeader.peopleCount} />
              )}
            </Flex>
          ) : null,
        )}
        panelToggle={<ContextButton slotId={activeSlotId} />}
        temporaryToggle={
          !agentId && !projectId && (showNewChatView || showsTemporaryChat) ? (
            showsTemporaryChat ? (
              // On: a state chip in the temporary chat's orange, saying what this is; its × closes it.
              <Button
                variant="soft"
                color="orange"
                size="1"
                radius="full"
                aria-label={t('chat.temporaryChatClose')}
                onClick={closeTemporaryChat}
                style={{ margin: 0, paddingInline: '8px 6px', gap: 4 }}
              >
                <MaterialIcon name="history_toggle_off" size={14} color="currentColor" />
                {t('chat.temporaryChat')}
                <MaterialIcon name="close" size={14} color="currentColor" />
              </Button>
            ) : (
              <Tooltip content={t('chat.temporaryChatTooltip')}>
                <IconButton
                  variant="ghost"
                  color="gray"
                  size="1"
                  aria-label={t('chat.temporaryChatToggleAria')}
                  aria-pressed={false}
                  style={{ margin: 0 }}
                  onClick={() => {
                    const store = useChatStore.getState();
                    let slotId = store.activeSlotId;
                    if (!slotId) {
                      slotId = store.createSlot(null);
                      store.setActiveSlot(slotId);
                    }
                    store.setTemporaryChat(slotId, true);
                    // Refused while an ordinary first question is on its way: that chat stays an ordinary one.
                    const slot = useChatStore.getState().slots[slotId];
                    if (slot?.isTemporaryChat) writeTemporaryChatSession(slot.convId ?? null);
                  }}
                >
                  <MaterialIcon name="history_toggle_off" size={16} color="var(--text-secondary)" />
                </IconButton>
              </Tooltip>
            )
          ) : null
        }
      />
      {forkDialog === 'own' && conversationId && (
        <ContinuePrivately
          conversationId={conversationId}
          isOwner
          onContinued={handleContinuedPrivately}
          mode="own"
          agentKey={historyAndShareAgentId}
        />
      )}

      {/* Full-width pane: message list scrolls here (scrollbar on the pane edge).
          Message content + composer share chatContentColumnStyle so widths match. */}
      {/* Room for the floating header. The transcript takes it as scroll padding instead,
          so it runs under the header and dissolves there (see MessageList). */}
      <Flex
        direction="column"
        style={{
          flex: 1,
          minHeight: 0,
          width: '100%',
          position: 'relative',
          zIndex: 10,
          overflow: 'hidden',
          // A chat's own list runs under the top bar and starts below its fade (`listUnderBar`).
          paddingTop: frameTop,
        }}
      >
        {(showInitialLoading || showLoading) && !keepOwnList ? (
          <ConversationSkeletonColumn />
        ) : showLoadFailed ? (
          <Flex role="alert" style={{ flex: 1, minHeight: 0, width: '100%' }}>
            <EmptyState
              icon={<MaterialIcon name="cloud_off" size={40} color="var(--slate-11)" />}
              title={t('chat.loadFailedTitle')}
              // A 429 is a busy server, not a lost connection; it is tried again by itself either way.
              description={activeSlotLoadBusy ? t('apiError.busy') : t('chat.loadFailedDescription')}
              action={
                <LoadingButton
                  variant="soft"
                  color="gray"
                  loading={activeSlotToLoad}
                  onClick={() => {
                    if (activeSlotId) loadAgain(activeSlotId);
                  }}
                >
                  {t('action.tryAgain')}
                </LoadingButton>
              }
            />
          </Flex>
        ) : showLoadRefused ? (
          <Flex role="alert" style={{ flex: 1, minHeight: 0, width: '100%' }}>
            <EmptyState
              icon={<MaterialIcon name="speaker_notes_off" size={40} color="var(--slate-11)" />}
              title={t('chat.loadRefusedTitle')}
              description={t('chat.loadRefusedDescription')}
              action={
                <Button variant="soft" color="gray" onClick={() => useCommandStore.getState().dispatch('newChat')}>
                  {t('chat.newChat')}
                </Button>
              }
            />
          </Flex>
        ) : showSearchView ? (
          <Flex
            direction="column"
            align="center"
            style={{ flex: 1, minHeight: 0, width: '100%', overflow: 'hidden' }}
          >
            <Box style={{ ...chatContentColumnStyle(), flex: 1, minHeight: 0, display: 'flex' }}>
              <SearchResultsView />
            </Box>
          </Flex>
        ) : showSetupChat ? (
          <Box style={{ flex: 1, minHeight: 0, width: '100%', overflowY: 'auto', display: 'flex', flexDirection: 'column', alignItems: 'center' }}>
            {/* Pinned to the foot, as a chat's newest line is. */}
            {/* Clear of the floating header's fade, or a short screen leaves the title under it. */}
            <Box style={{ ...chatContentColumnStyle(), marginTop: 'auto', paddingTop: CHAT_TOP_FADE_HEIGHT_PX, paddingBottom: 'var(--space-4)' }}>
              <SetupConversation lines={setupChat.lines} onClose={() => void setupChat.close()} />
            </Box>
          </Box>
        ) : showNewChatView ? (
          <Flex
            direction="column"
            align="center"
            justify="center"
            // Embedded, the frame can be short: the greeting gives way to the composer and its
            // panels (container queries in the embed's layout hide its parts as room runs out).
            className={embedded ? 'chat-welcome-embedded' : undefined}
            style={{
              flex: 1,
              width: '100%',
              marginTop: isMobile || embedded ? '0' : '-40px',
              ...(embedded ? { minHeight: 0, overflow: 'hidden', containerType: 'size' } : {}),
            }}
          >
            <Box style={{ ...chatContentColumnStyle() }}>
              <Flex direction="column" align="center" style={{ width: '100%' }}>
                {projectId ? (
                  <>
                    <Flex
                      align="center"
                      gap="2"
                      style={{ marginBottom: 'var(--space-4)', cursor: 'pointer' }}
                      {...pressable(() => router.push(`/projects/?projectId=${encodeURIComponent(projectId)}`))}
                    >
                      <MaterialIcon
                        name="folder"
                        size={28}
                        color={projectColor || 'var(--accent-11)'}
                      />
                      <Text size="5" weight="bold" style={{ color: 'var(--text-primary)' }}>
                        {projectName ?? '…'}
                      </Text>
                      <MaterialIcon name="settings" size={16} color="var(--slate-11)" />
                    </Flex>
                  </>
                ) : activeSlotIsTemporaryChat ? (
                  <Flex direction="column" align="center" gap="2" style={{ textAlign: 'center', marginBottom: 'var(--space-5)' }}>
                    <MaterialIcon name="history_toggle_off" size={isMobile ? 40 : 48} color="var(--orange-11)" />
                    <Text size="4" weight="medium" style={{ color: 'var(--text-primary)' }}>
                      {t('chat.temporaryChat')}
                    </Text>
                    <Text size="2" style={{ color: 'var(--text-secondary)', maxWidth: 420 }}>
                      {t('chat.temporaryChatNoticeSaved')}
                    </Text>
                    <Text size="2" style={{ color: 'var(--text-secondary)', maxWidth: 420 }}>
                      {t('chat.temporaryChatNoticeDeleted')}
                    </Text>
                  </Flex>
                ) : (
                  <>
                    <Box className="chat-welcome-mark" style={{ marginBottom: 'var(--space-4)' }}>
                      <LottieLoader
                        autoplay
                        loop
                        style={{ width: isMobile ? 64 : 80, height: isMobile ? 64 : 80 }}
                      />
                    </Box>
                    <Box
                      className="chat-welcome-greeting"
                      style={{
                        textAlign: 'center',
                        marginBottom: isMobile ? 'var(--space-5)' : 'var(--space-6)',
                        fontFamily: 'Manrope, sans-serif',
                      }}
                    >
                      <Text
                        size="4"
                        weight="medium"
                        style={{ color: 'var(--text-primary)', display: 'block', marginBottom: 'var(--space-1)' }}
                      >
                        {t('chat.heyUser', { name: greetingName || t('chat.heyUserDefaultName') })}
                      </Text>
                      <Text
                        as="p"
                        size="4"
                        weight="medium"
                        style={{
                          color: 'var(--text-primary)',
                          margin: 0,
                          whiteSpace: 'pre-wrap',
                          overflowWrap: 'anywhere',
                          maxHeight: '40vh',
                          overflowY: 'auto',
                        }}
                      >
                        {agentDetail?.agent?.startMessage?.trim() || t('chat.greeting')}
                      </Text>
                      {/* Not true of a service agent, which does not search as the reader. */}
                      {(!agentId || (agentDetail?.agent && agentDetail.agent.isServiceAccount !== true)) && <MemberWelcome />}
                    </Box>
                  </>
                )}
                {showChatInput && (
                  // Shows itself only when it applies, including for a disabled demo
                  // whose records are still searchable. Not tied to this admin's own
                  // switch: others may still show it, and its sample accounts can sign in.
                  <DemoDataRemovalNotice isAdmin={isAdmin} style={{ marginTop: 'var(--space-5)' }} />
                )}
                {showChatInput && <SourcesSettingUpNotice style={{ marginTop: 'var(--space-3)' }} />}
                {demoDataActive && showChatInput && !demoHidden && (
                  <DemoSuggestions isAdmin={isAdmin} isMobile={isMobile} onPick={handleSuggestionClick} />
                )}
              </Flex>
            </Box>
          </Flex>
        ) : (
          <Box style={{ flex: 1, minHeight: 0, width: '100%', overflow: 'hidden', display: 'flex' }}>
            {emptyState ?? (
              <ChatFrameTopContext.Provider value={frameTop ?? '0px'}>
                <chatSlots.MessageList
                  composer={dockComposer ? composerPlace : undefined}
                  renderDefault={() => (
                    <MessageList
                      composer={dockComposer ? composerPlace : undefined}
                      topInset={listUnderBar ? CHAT_TOP_FADE_INSET : undefined}
                    />
                  )}
                />
              </ChatFrameTopContext.Provider>
            )}
          </Box>
        )}

        {!dockComposer && (
          <Box
            style={{
              position: 'relative',
              width: '100%',
              flexShrink: 0,
              height: composerRowHeight,
              zIndex: 1,
            }}
          >
            <Flex
              ref={composerRowRef}
              direction="column"
              align="center"
              className="chat-composer-row"
              style={{
                width: '100%',
                paddingBottom: isMobile ? 'max(var(--space-2), env(safe-area-inset-bottom, 0px))' : 0,
                ...(composerRowHeight !== undefined && {
                  position: 'absolute',
                  bottom: 0,
                  left: 0,
                  maxHeight: '100dvh',
                }),
              }}
            >
              {composerPlace}
            </Flex>
          </Box>
        )}
      </Flex>
    </>
  );
  // ─────────────────────────────────────────────────────────────────────────

  // Props for the full-screen / phone preview overlay.
  const previewProps = previewFile ? chatPreviewProps(previewFile) : null;
  // The slide-over keeps its file a moment after it clears (which also resets the mode), so it slides out.
  const panelPreviewProps = panelPreview.value ? chatPreviewProps(panelPreview.value) : null;

  if (agentGone && agentId && !conversationId) {
    return <AgentNotFound onBack={() => router.replace(buildChatHref({}))} />;
  }

  return (
    <Flex
      direction="column"
      style={{
        height: '100%',
        width: '100%',
        position: 'relative',
        overflow: 'hidden',
        background: 'var(--surface-canvas)',
      }}
    >
      {/*
       * The chat column is ALWAYS the first child of this row so React keeps
       * the same DOM node across split-pane transitions — this preserves the
       * MessageList scroll position when the preview opens or closes.
       * Only the flex sizing and the presence of the right-side panels change.
       */}
      <Flex direction="row" style={{ flex: 1, minHeight: 0, overflow: 'hidden' }}>
        {/* Chat column — stable DOM node */}
        <Flex
          direction="column"
          align="stretch"
          style={{
            flex: splitShown.value ? `0 0 ${chatPanelWidthPx}px` : '1',
            minWidth: splitShown.value ? `${CHAT_PANEL_MIN_PX}px` : undefined,
            height: '100%',
            position: 'relative',
            overflow: 'hidden',
            // A size container: what sits in the chat can follow this pane's width, which narrows when a preview opens beside it.
            containerType: 'inline-size',
            containerName: 'chat-pane',
          }}
        >
          {chatColumnBody}
        </Flex>

        {activityShown.value && activityPanel.run && !isMobile && (
          <ActivityPanelHost run={activityPanel.run} isMobile={false} open={activityShown.open} />
        )}

        {backgroundAgentsShown.value && !showSplitPane && !isMobile && (
          <BackgroundAgentsHost isMobile={false} open={backgroundAgentsShown.open} />
        )}

        {/* Drag handle + preview panel — appear when split-pane is active */}
        {splitShown.value ? (
          <>
            {/* Drag handle — 8px visible bar inside a 16px hit area */}
            <Box
              role="separator"
              aria-orientation="vertical"
              aria-label={t('chat.resizePanels')}
              onPointerDown={beginSplitResize}
              style={{
                width: '16px',
                margin: '0 -4px',
                padding: '0 4px',
                boxSizing: 'border-box',
                backgroundClip: 'content-box',
                flexShrink: 0,
                alignSelf: 'stretch',
                cursor: 'col-resize',
                touchAction: 'none',
                zIndex: 10,
                position: 'relative',
                backgroundColor: 'var(--border-subtle)',
              }}
              onPointerEnter={(ev) => {
                ev.currentTarget.style.backgroundColor = 'var(--border-strong)';
              }}
              onPointerLeave={(ev) => {
                ev.currentTarget.style.backgroundColor = 'var(--border-subtle)';
              }}
            />

            {/* Right panel — slides in from right on mount */}
            <Box
              style={{
                flex: 1,
                minWidth: 0,
                height: '100%',
                overflow: 'hidden',
                position: 'relative',
                animation: splitShown.open
                  ? 'slideInFromRight var(--motion-surface) var(--motion-ease)'
                  : 'side-panel-out 180ms ease-in both',
              }}
            >
              {/* The file stays while the pane slides out, but not while fullscreen shows it: a hidden second viewer of a
                  large PDF would cost its own pdf.js worker and fetch the same pages again. */}
              {lingeringPreview.value && dockedShown && (
                <FilePreviewInlinePanel
                  {...chatPreviewProps(lingeringPreview.value)}
                  onToggleFullscreen={() => {
                    exitFullscreenModeRef.current = 'sidebar';
                    setPreviewMode('fullscreen');
                  }}
                  onClose={() => clearPreview()}
                />
              )}
            </Box>
          </>
        ) : (
          !isMobile && <chatSlots.SidePanel slotId={activeSlotId} />
        )}
      </Flex>

      {/* File Preview - full-screen overlay.
          Shown when the user entered fullscreen, and below desktop in place of
          the split pane. Phones get the mobile layout (citations in a sheet). */}
      {previewProps && (previewMode === 'fullscreen' || (isBelowDesktop && previewMode === 'sidebar')) && (
        isMobile ? (
          <FilePreviewMobile
            {...previewProps}
            open
            onOpenChange={(open) => {
              if (!open) clearPreview();
            }}
          />
        ) : (
          <FilePreviewFullscreen
            {...previewProps}
            onExitFullscreen={isBelowDesktop ? undefined : () => setPreviewMode(exitFullscreenModeRef.current)}
            onClose={() => clearPreview()}
          />
        )
      )}

      {activityShown.value && activityPanel.run && isMobile && (
        <ActivityPanelHost run={activityPanel.run} isMobile open={activityShown.open} />
      )}

      {backgroundAgentsShown.value && isMobile && <BackgroundAgentsHost isMobile open={backgroundAgentsShown.open} />}


      {/* File Preview - slide-over panel (attachments and file chips), as in All records */}
      {panelPreviewProps && (
        <FilePreviewSidebar
          {...panelPreviewProps}
          open={panelPreview.open}
          onOpenChange={(open) => {
            if (!open) clearPreview();
          }}
          onToggleFullscreen={() => {
            exitFullscreenModeRef.current = 'panel';
            setPreviewMode('fullscreen');
          }}
        />
      )}

      {/* Share Sidebar */}
      {showConversationShare && chatShareAdapter && (
        <ShareSidebar
          key={conversationId}
          open={isShareSidebarOpen}
          onOpenChange={handleShareOpenChange}
          initialSearch={chatHeader.shareInitialSearch}
          adapter={chatShareAdapter}
          headerContent={
            showProjectSharing && conversationId ? (
              <ChatProjectSharing key={conversationId} conversationId={conversationId} />
            ) : undefined
          }
          onShareSuccess={() => {
            chatShareAdapter.getSharedMembers().then((members) => {
              if (shownConversation.current !== conversationId) return;
              chatHeader.onShareMembers?.(members);
              setSharedMembers(
                members
                  .filter((m) => !m.isOwner)
                  .map((m) => ({
                    id: m.id,
                    name: m.name,
                    avatarUrl: m.avatarUrl || undefined,
                    type: m.type,
                  }))
              );
            });
          }}
        />
      )}

      {chatHeader.sidebars}

      {composerNode}

      {/* Command palette overlay (⌘+K) */}
      {!embedded && (
        <ChatSearch
          open={isCommandPaletteOpen}
          initialQuery={paletteQuery}
          onClose={() => setIsCommandPaletteOpen(false)}
        />
      )}
    </Flex>
  );
}

/**
 * Main chat page component.
 *
 * Uses a single `useExternalStoreRuntime` that reads from the active
 * slot in Zustand. Thread switching = swap activeSlotId → runtime
 * reactively picks up new slot's messages. One rerender per switch.
 */
export default function ChatPage() {
  debugLog.tick('[chat] [ChatPage]');

  const activeSlotId = useChatStore((s) => s.activeSlotId);

  // Re-build config when active slot's messages or streaming state changes
  const activeMessages = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.messages : undefined
  );
  const activeIsStreaming = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.isStreaming : false
  );
  // A new chat gets its server id on the same slot: the thread's owner must follow it.
  const activeConvId = useChatStore((s) =>
    s.activeSlotId ? s.slots[s.activeSlotId]?.convId : null
  );

  const liveConfig = useMemo(
    () => buildExternalStoreConfig(activeSlotId),
    [activeSlotId, activeMessages, activeIsStreaming, activeConvId]
  );

  const runtime = useExternalStoreRuntime(liveConfig);

  return (
    <ServiceGate services={['query']}>
      <AssistantRuntimeProvider runtime={runtime}>
        <Suspense>
          <ChatContent />
        </Suspense>
      </AssistantRuntimeProvider>
    </ServiceGate>
  );
}
