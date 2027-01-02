'use client';

import React, { useEffect, useState } from 'react';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { SidebarBase } from '@/app/components/sidebar';
import { SIDEBAR_FOCUS_CLASS, SidebarFocusStyle } from '@/app/components/sidebar/sidebar-focus-style';
import { useChatStore } from '@/chat/store';
import { debugLog } from '@/chat/debug-logger';
import { useMobileSidebarStore } from '@/lib/store/mobile-sidebar-store';
import { useFeatureFlagsStore, selectProjectsEnabled } from '@/lib/store/feature-flags-store';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useCommandStore } from '@/lib/store/command-store';
import { isCommandKey } from '@/lib/utils/platform';
import { ChatSidebarFooter, chatSlots } from '@/config';
import { ChatSidebarHeader } from './header';
import { StaticNavSection } from './static-nav-section';
import { ChatSections } from './chat-sections';
import { PinnedItemsSection } from './pinned-items-section';
import { MoreChatsSidebar } from './more-chats-sidebar';
import { AgentScopedChatSidebar } from './agent-scoped-chat-sidebar';
import { AgentMoreChatsSidebar } from './agent-more-chats-sidebar';
import { ProjectConversationsRail } from './project-conversations-sidebar';
import { ChatItemSkeleton } from './chat-section-element';
import { useSidebarConversations } from './use-sidebar-conversations';
import { useOpenChatSeenMark } from '@/lib/harness-jobs/use-seen-marks';
import { PROJECT_VIEW_WAIT_MS, useShownProject } from '@/chat/hooks/use-open-in-project';
import { useRailFocus } from './use-rail-focus';

const OPENING_SKELETON_COUNT = 3;

/** A click on a row of the project rail on screen: the address it goes to. */
interface RailClick {
  address: string;
}

/**
 * An address's query, in one order, to compare a click's link with what Next draws. `orgId` is left out: a link may
 * carry it and the app drop it from the address once read, and it does not change which chat or project opens.
 */
function searchKey(params: URLSearchParams | null): string {
  if (!params) return '';
  return [...params.entries()]
    .filter(([k]) => k !== 'orgId')
    .sort(([a, x], [b, y]) => (a === b ? x.localeCompare(y) : a.localeCompare(b)))
    .map(([k, v]) => `${k}=${v}`)
    .join('&');
}

/**
 * The rail while the open waits to learn whether the project the address names may show: placeholder rows, announced
 * as loading. It holds keyboard focus when a row it replaced had it (`useRailFocus`).
 */
function RailOpening({ focusRef }: { focusRef: (el: HTMLElement | null) => void }) {
  const { t } = useTranslation();
  return (
    <Flex
      ref={focusRef}
      direction="column"
      role="status"
      aria-busy="true"
      aria-label={t('loading.default')}
      tabIndex={-1}
      className={SIDEBAR_FOCUS_CLASS}
    >
      <SidebarFocusStyle />
      <Flex direction="column" gap="1" aria-hidden="true">
        {Array.from({ length: OPENING_SKELETON_COUNT }, (_, i) => (
          <ChatItemSkeleton key={i} />
        ))}
      </Flex>
    </Flex>
  );
}

/**
 * The chat rail: one for every page that shows it (the app's layout keeps it, see `chat-rail-routes.ts`). Its header,
 * footer and scroll area stay; only the middle swaps with the URL: the main chats, an agent's (`agentId`) or a
 * project's (`projectId`). "More" opens a secondary panel to the right of it, through `secondaryPanel`.
 *
 * Wrapped in React.memo to prevent parent-cascade re-renders from the layout re-rendering during navigation.
 */
function ChatSidebarRoot() {
  debugLog.tick('[sidebar] [ChatSidebar]');
  useOpenChatSeenMark();

  const pathname = usePathname();
  const router = useRouter();
  const searchParams = useSearchParams();
  const agentId = searchParams.get('agentId');
  const projectsEnabled = useFeatureFlagsStore(selectProjectsEnabled);
  // A thread can't be scoped to both an agent and a project — agentId wins.
  const rawProjectId = searchParams.get('projectId');
  // `/chat/?projectId=…` is both the new-chat resting state and the
  // in-conversation state. Show the project's chats in either case, but with a chat open only once it is known to be
  // in that project and the project loads for this person (as the chat page does).
  const addressProjectId = !agentId && projectsEnabled && rawProjectId?.trim() ? rawProjectId : null;
  const conversationId = searchParams.get('conversationId');
  const { projectId, waiting } = useShownProject(conversationId, addressProjectId);
  // Before the flags load (a full page load from a notice), a chat link naming a project waits too, not in the main view.
  const flagsPending = useFeatureFlagsStore((s) => s.flags === null) && Boolean(conversationId && rawProjectId?.trim());

  // While this open waits to learn whether the project the address names may show (`waiting`), the rail is neutral:
  // nothing of that project, and no other list either.
  const opening = !agentId && !projectId && ((Boolean(addressProjectId) && waiting) || flagsPending);
  // A click on a row of the project's rail on screen, or of its More panel, keeps that rail while the chat's open waits
  // for its answers, as the main rail stays when a chat opens from it: no placeholder rows, no new rail, nothing drawn
  // that was not on screen. The chat itself still waits (the page reads `useShownProject` too), and a refusal or the
  // chat found elsewhere ends the hold in the plain view. Only that click's own address holds, and only for the wait: a
  // notice, Back or a pasted link naming the project waits in the neutral state.
  const [railShown, setRailShown] = useState<string | null>(null);
  const [railClick, setRailClick] = useState<RailClick | null>(null);
  const addressKey = searchKey(searchParams);
  const clickHolds = railClick !== null && railClick.address === addressKey;
  const held = opening && !flagsPending && addressProjectId !== null && railShown === addressProjectId && clickHolds;
  const railProjectId = projectId ?? (held ? addressProjectId : null);
  if (!agentId && railShown !== railProjectId) setRailShown(railProjectId);
  // Its address reached and the wait over (or no wait: the chat on screen), the click holds nothing more.
  if (railClick !== null && railClick.address === addressKey && !opening) setRailClick(null);
  const noteRailClick = (e: React.MouseEvent) => {
    if (!railShown || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const href = (e.target as Element | null)?.closest?.('a[href]')?.getAttribute('href') ?? '';
    const query = href.indexOf('?');
    if (query < 0) return;
    const params = new URLSearchParams(href.slice(query + 1));
    if (params.get('projectId') !== railShown || !params.get('conversationId')) return;
    setRailClick({ address: searchKey(params) });
  };
  // A click holds no longer than the open waits.
  useEffect(() => {
    if (!railClick) return;
    const timer = setTimeout(() => setRailClick((c) => (c === railClick ? null : c)), PROJECT_VIEW_WAIT_MS);
    return () => clearTimeout(timer);
  }, [railClick]);
  const contentKey = agentId ? `agent:${agentId}` : railProjectId ? `project:${railProjectId}` : opening ? 'opening' : 'main';
  const { listRef, neutralRef } = useRailFocus(conversationId, contentKey);
  // The main lists load where they show: not for an agent's or a project's chats, nor while the rail is neutral.
  useSidebarConversations(!agentId && !projectId && !opening);
  // `chatSlots` never changes while the app runs, so this hook runs on every render or on none.
  chatSlots.useRailEffects?.();

  const isMoreChatsPanelOpen = useChatStore((s) => s.isMoreChatsPanelOpen);
  const moreChatsSectionType = useChatStore((s) => s.moreChatsSectionType);
  const moreChatsProjectId = useChatStore((s) => s.moreChatsProjectId);
  const toggleMoreChatsPanel = useChatStore((s) => s.toggleMoreChatsPanel);
  const closeMoreChatsPanel = useChatStore((s) => s.closeMoreChatsPanel);
  const isAgentMoreChatsPanelOpen = useChatStore((s) => s.isAgentMoreChatsPanelOpen);
  const closeAgentMoreChatsPanel = useChatStore((s) => s.closeAgentMoreChatsPanel);

  const isMobileOpen = useMobileSidebarStore((s) => s.isOpen);
  const closeMobileSidebar = useMobileSidebarStore((s) => s.close);
  // Below desktop the sidebar is the navigation drawer.
  const isMobile = useIsBelowDesktop();

  // More stays open from page to page here; pages with a rail of their own never show it, so it closes with this one.
  useEffect(() => () => useChatStore.getState().closeMoreChatsPanel(), []);
  // A project's More lists that project's chats: it closes once the rail shows anything else (another project, an
  // agent's chats or the main ones), so it never opens again under a rail it was not opened from. The neutral wait
  // shows no other list yet, so it decides nothing.
  useEffect(() => {
    if (moreChatsProjectId !== null && (agentId || (!opening && moreChatsProjectId !== railProjectId))) closeMoreChatsPanel();
  }, [moreChatsProjectId, agentId, opening, railProjectId, closeMoreChatsPanel]);

  useEffect(() => {
    if (pathname === '/chat' || pathname === '/chat/' || pathname.startsWith('/chat/')) {
      return;
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (!isCommandKey(e)) return;
      if (e.shiftKey && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        if (!useCommandStore.getState().dispatch('newChat')) router.push('/chat/');
        return;
      }
      if (!e.shiftKey && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        if (!useCommandStore.getState().dispatch('openCommandPalette')) {
          router.push('/chat/');
        }
        return;
      }
      if (e.key === 'n') {
        e.preventDefault();
        if (!useCommandStore.getState().dispatch('newChat')) router.push('/chat/');
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [pathname, router]);

  const isMain = !agentId && !projectId && !opening;
  let secondaryPanel: React.ReactNode;
  let onDismissSecondaryPanel: (() => void) | undefined;
  if (agentId) {
    if (isAgentMoreChatsPanelOpen) {
      secondaryPanel = <AgentMoreChatsSidebar agentId={agentId} onBack={closeAgentMoreChatsPanel} />;
      onDismissSecondaryPanel = closeAgentMoreChatsPanel;
    }
  } else if (isMoreChatsPanelOpen && moreChatsSectionType) {
    // The main rail's sections, or the project's whose rail is on screen.
    const projectMore = moreChatsProjectId !== null && moreChatsProjectId === railProjectId;
    if ((isMain && moreChatsProjectId === null) || projectMore) {
      const panel = (
        <MoreChatsSidebar
          sectionType={moreChatsSectionType}
          projectId={projectMore ? moreChatsProjectId : undefined}
          onBack={closeMoreChatsPanel}
        />
      );
      // A chat picked in a project's panel keeps the project's rail on screen while its open waits, as a click on a
      // row of the rail does. The wrapper draws no box of its own.
      secondaryPanel = projectMore ? (
        <div style={{ display: 'contents' }} onClickCapture={noteRailClick}>
          {panel}
        </div>
      ) : (
        panel
      );
      onDismissSecondaryPanel = closeMoreChatsPanel;
    }
  }

  return (
    <SidebarBase
      header={<ChatSidebarHeader />}
      // The navigation rows stay put; only the lists below them scroll.
      pinned={isMain ? <StaticNavSection /> : undefined}
      footer={<ChatSidebarFooter />}
      // The setup list sits above the org button while an admin has steps left.
      footerHeight="auto"
      contentKey={contentKey}
      scrollEdgeDivider={isMain}
      secondaryPanel={secondaryPanel}
      onDismissSecondaryPanel={onDismissSecondaryPanel}
      isMobile={isMobile}
      mobileOpen={isMobileOpen}
      onMobileClose={closeMobileSidebar}
    >
      {/* A plain block around the list, for keyboard focus (`useRailFocus`). */}
      <div ref={listRef} data-chat-rail-list="" data-rail-held={held ? '' : undefined} onClickCapture={noteRailClick}>
        {agentId ? (
          <AgentScopedChatSidebar agentId={agentId} />
        ) : railProjectId ? (
          <ProjectConversationsRail projectId={railProjectId} held={held} />
        ) : opening ? (
          <RailOpening focusRef={neutralRef} />
        ) : (
          <>
            <PinnedItemsSection />
            <ChatSections onOpenMoreChats={toggleMoreChatsPanel} />
          </>
        )}
      </div>
    </SidebarBase>
  );
}

export default React.memo(ChatSidebarRoot);
