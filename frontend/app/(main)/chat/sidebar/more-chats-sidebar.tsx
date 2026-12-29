'use client';

import React, { useEffect, useRef, useCallback, useMemo, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { Flex, Box, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { SearchField } from '@/app/components/ui/search-field';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { useDeferredLoading } from '@/app/components/ui/use-deferred-loading';
import { SecondaryPanel, SidebarBackHeader } from '@/app/components/sidebar';
import { useChatStore } from '@/chat/store';
import type { MoreChatsSection } from '@/chat/store';
import { useMobileSidebarStore } from '@/lib/store/mobile-sidebar-store';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { useFeatureFlagsStore, selectProjectsEnabled } from '@/lib/store/feature-flags-store';
import { debugLog } from '@/chat/debug-logger';
import { ChatApi } from '@/chat/api';
import { ProjectApi } from '@/chat/project-api';
import { isGoneError } from '@/lib/api/api-error';
import { getCurrentUserId } from '@/chat/utils/current-user-id';
import { ChatSectionElement } from './chat-section-element';
import { ListFailed } from './list-failed';
import { projectRowToConversation } from './project-rail-rows';
import type { Conversation } from '@/chat/types';
import { startListRead, withHeldTitles, withHeldTitlesBy } from '@/chat/utils/held-titles';
import { chatSlots } from '@/config';
import { MORE_CHATS_PAGE_SIZE, SIDEBAR_LISTS_STALE_MS } from '../constants';
import { buildChatHref } from '@/chat/build-chat-url';
import { useDebouncedSearch } from '@/knowledge-base/hooks/use-debounced-search';

interface MoreChatsSidebarProps {
  /** Which rail section the user opened "More" from */
  sectionType: MoreChatsSection;
  /** The project whose rail opened it: the panel lists that section of the project's chats. */
  projectId?: string;
  /** Called to navigate back to the main sidebar view */
  onBack: () => void;
}

/** One page of the list a More chats panel shows. */
interface MoreChatsPage {
  rows: Conversation[];
  page: number;
  hasNextPage: boolean;
}

/**
 * One page of a section's chats: the main rail's (`GET /conversations`), or a project's (`GET /projects/:id/conversations`,
 * Your chats being its `own` section), with the titles renamed here since the read began kept. `quiet`: a failure shows
 * no toast. A project's first page that is refused shows none either: the panel says it. The project route has no
 * search, so a project's list is never searched.
 */
async function fetchMoreChatsPage(
  page: number,
  o: { sectionType: MoreChatsSection; projectId?: string; search?: string; excludeProjectChats: boolean; quiet: boolean },
): Promise<MoreChatsPage> {
  const read = startListRead();
  const { projectId } = o;
  if (projectId) {
    const result = await ProjectApi.listConversations(
      projectId,
      { page, limit: MORE_CHATS_PAGE_SIZE, section: o.sectionType === 'your' ? 'own' : 'shared' },
      { suppressErrorToast: o.quiet ? true : isGoneError },
    );
    const userId = getCurrentUserId();
    const at = result.pagination?.page ?? page;
    return {
      rows: withHeldTitlesBy(result.conversations, read, (row) => row._id).map((row) =>
        projectRowToConversation(row, userId, projectId),
      ),
      page: at,
      hasNextPage: at < (result.pagination?.totalPages ?? at),
    };
  }
  const result = await ChatApi.fetchConversations(page, MORE_CHATS_PAGE_SIZE, {
    source: o.sectionType === 'your' ? 'owned' : 'shared',
    search: o.search,
    excludeProjectChats: o.excludeProjectChats,
    ...(o.quiet && { suppressErrorToast: true }),
  });
  return {
    rows: withHeldTitles(result.conversations, read),
    page: result.pagination.page,
    hasNextPage: result.pagination.hasNextPage,
  };
}

/** The chat row's height, so a skeleton fills the list with as many rows as fit. */
const ROW_HEIGHT = 36;
/** Skeleton rows shown when the list's height is not known yet. */
const MIN_SKELETON_ROWS = 3;

/** Skeleton rows that fill a list of this height. */
const skeletonRowsFor = (listHeight: number) => Math.max(MIN_SKELETON_ROWS, Math.ceil(listHeight / ROW_HEIGHT));

/**
 * The list this panel last started and what it asked for. The store starts a new list (a new key) for every open,
 * section and sign-out, so a panel shown again (the drawer reopened) on the same key and query still has its rows.
 */
const startedList = { key: -1, query: '' };

/**
 * MoreChatsSidebar: a secondary panel that shows ALL chats for a given section, with a search that stays
 * at the top and a list that loads the next page as you scroll.
 *
 * Fetches conversations from page 1 (page size 20), so the panel shows the complete list including chats
 * already visible in the main sidebar. The rows live in the chat store, so a change made from any row
 * (here or in the rail) shows in both at once. Shared chats and Your chats list only their unpinned ones, since every
 * pin leads its list in the rail, so a pin or an unpin moves a row out of the panel or back into it.
 *
 * Opened from a project's rail (`projectId`), it lists that section of the project's chats, with the rows the project's
 * rail gives them (their own project or agent) and no search, which the project's list does not offer.
 *
 * Wrapped in React.memo to prevent parent-cascade re-renders.
 */
export const MoreChatsSidebar = React.memo(function MoreChatsSidebar({
  sectionType,
  projectId,
  onBack,
}: MoreChatsSidebarProps) {
  debugLog.tick('[sidebar] [MoreChatsSidebar]');

  const router = useRouter();
  const searchParams = useSearchParams();
  const currentConversationId = searchParams.get('conversationId');

  const moveConversationToTop = useChatStore((s) => s.moveConversationToTop);
  const closeMobileSidebar = useMobileSidebarStore((s) => s.close);
  // The drawer layout: opening a chat closes the drawer.
  const isMobile = useIsBelowDesktop();

  const { t } = useTranslation();

  // Kept in the store, so the panel shown again (the drawer reopened) keeps what was typed.
  const searchInput = useChatStore((s) => s.moreChatsSearch);
  const setSearchInput = useChatStore((s) => s.setMoreChatsSearch);
  const debouncedSearch = useDebouncedSearch(searchInput, 300);
  const projectsEnabled = useFeatureFlagsStore(selectProjectsEnabled);

  const moreChats = useChatStore((s) => s.moreChats);
  const startMoreChatsList = useChatStore((s) => s.startMoreChatsList);
  const setMoreChatsPage = useChatStore((s) => s.setMoreChatsPage);
  const setMoreChatsLoadingMore = useChatStore((s) => s.setMoreChatsLoadingMore);
  const endMoreChatsLoad = useChatStore((s) => s.endMoreChatsLoad);
  const { rows, isLoading, isLoadingMore, hasNextPage, page } = moreChats;

  const search = projectId ? '' : debouncedSearch.trim();
  const searching = search.length > 0;
  const listedRows = useMemo(() => rows.filter((c) => c.isPinned !== true), [rows]);
  const visibleRows = chatSlots.useVisibleConversations(listedRows);
  // Nothing shows for a load faster than the show delay; past it, the skeleton fills the list.
  const listSkeleton = useDeferredLoading(isLoading);
  const moreSkeleton = useDeferredLoading(isLoadingMore);

  const listRef = useRef<HTMLDivElement>(null);
  const sentinelRef = useRef<HTMLDivElement>(null);
  // After a failed page, wait for the next scroll before asking again, so a failing server is not polled.
  const pausedAfterFailure = useRef(false);
  /** The list whose project answered 403/404: deleted, or no longer this person's to open. */
  const [goneList, setGoneList] = useState<number | null>(null);
  const gone = goneList !== null && goneList === moreChats.key;
  /** The list whose first page did not load, for another reason. */
  const [failedList, setFailedList] = useState<number | null>(null);
  const [attempt, setAttempt] = useState(0);
  const failed = failedList !== null && failedList === moreChats.key;
  const [listHeight, setListHeight] = useState(0);
  const skeletonRows = skeletonRowsFor(listHeight);

  useEffect(() => {
    const list = listRef.current;
    if (!list || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => setListHeight(list.clientHeight));
    observer.observe(list);
    setListHeight(list.clientHeight);
    return () => observer.disconnect();
  }, []);

  const excludeProjectChats = !projectId && sectionType === 'your' && projectsEnabled;

  // Fetch page 1 on mount AND when search query changes
  useEffect(() => {
    // Projects decides what Your chats leaves out, so it is part of what the list asked for, as is the project.
    const listQuery = [sectionType, projectsEnabled, search, projectId ?? ''].join('|');
    const listed = useChatStore.getState().moreChats;
    // Shown again with this query's rows still listed (or its first page still loading): they stay, and page 1 loads
    // again only once they are stale, and only while it is the one page loaded: reading page 1 again under later
    // pages could leave a page missing between them.
    const sameList = listed.key === startedList.key && startedList.query === listQuery;
    const fresh = Date.now() - listed.loadedAt < SIDEBAR_LISTS_STALE_MS;
    if (sameList && (listed.isLoading || (listed.page > 0 && (fresh || listed.page > 1)))) return;
    const reuse = sameList && listed.page > 0;
    const key = reuse ? listed.key : startMoreChatsList();
    Object.assign(startedList, { key, query: listQuery });
    pausedAfterFailure.current = false;

    (async () => {
      try {
        const first = await fetchMoreChatsPage(1, {
          sectionType,
          projectId,
          search: search || undefined,
          excludeProjectChats,
          quiet: false,
        });
        setMoreChatsPage(key, first.rows, first.page, first.hasNextPage);
      } catch (error) {
        if (projectId && isGoneError(error)) {
          // Forgotten, so the panel shown again asks again.
          startedList.query = '';
          setGoneList(key);
          setMoreChatsPage(key, [], 1, false);
        } else if (reuse) {
          // A refresh that fails keeps the rows on screen.
          useChatStore.getState().endMoreChatsLoad(key);
        } else {
          startedList.query = '';
          setFailedList(key);
          setMoreChatsPage(key, [], 1, false);
        }
      }
    })();
  }, [search, projectsEnabled, sectionType, projectId, excludeProjectChats, startMoreChatsList, setMoreChatsPage, attempt]);

  const handleSelect = (conv: Conversation) => {
    if (sectionType === 'your') {
      moveConversationToTop(conv.id);
    }
    // A project's chat opens in its project, or with its agent, as from the project's rail.
    router.push(
      projectId
        ? buildChatHref({ agentId: conv.agentKey, projectId: conv.projectId, conversationId: conv.id })
        : buildChatHref({ conversationId: conv.id }),
    );
    onBack();
    if (isMobile) closeMobileSidebar();
  };

  const loadMore = useCallback(async () => {
    const list = useChatStore.getState().moreChats;
    if (!list.hasNextPage || list.isLoading || list.isLoadingMore || pausedAfterFailure.current) return;

    const { key } = list;
    const nextPage = list.page + 1;
    setMoreChatsLoadingMore(key, true);
    try {
      const next = await fetchMoreChatsPage(nextPage, {
        sectionType,
        projectId,
        search: search || undefined,
        excludeProjectChats,
        // A later page that fails says nothing: the rows already shown stay, and scrolling asks again.
        quiet: true,
      });
      setMoreChatsPage(key, next.rows, nextPage, next.hasNextPage);
    } catch {
      // Keep the rows; scrolling again asks again.
      pausedAfterFailure.current = true;
      endMoreChatsLoad(key);
    }
  }, [sectionType, projectId, search, excludeProjectChats, setMoreChatsLoadingMore, setMoreChatsPage, endMoreChatsLoad]);

  const renderRow = (conv: Conversation) => (
    <ChatSectionElement
      key={conv.id}
      conversation={conv}
      isActive={currentConversationId === conv.id}
      onClick={() => handleSelect(conv)}
      // A project's row, as its rail draws it: its link and menu go with its project, or with its agent.
      {...(projectId && { agentId: conv.agentKey, projectId: conv.projectId })}
    />
  );

  const title = sectionType === 'shared' ? t('chat.sharedChats') : t('chat.yourChats');
  const showFirstSkeleton = listSkeleton.visible;
  // The next page's skeleton sits under the last row, and goes the moment that page's rows arrive.
  const showMoreSkeleton = isLoadingMore && moreSkeleton.visible && !showFirstSkeleton;
  // Only real rows put the sentinel in range: under the first skeleton it would ask for page after page.
  const showSentinel = hasNextPage && !isLoading && !showFirstSkeleton;

  // Ask for the next page a list height before the end, so the rows are there before you reach them.
  // The observer is made again after each page, so a sentinel that is still in range asks for the next one.
  useEffect(() => {
    const sentinel = sentinelRef.current;
    const list = listRef.current;
    if (!sentinel || !list || typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries[0]?.isIntersecting) void loadMore();
      },
      { root: list, rootMargin: '0px 0px 100% 0px' },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [loadMore, page, showSentinel, isLoadingMore]);

  // After a failed page, the next scroll asks again. A wheel or swipe counts too: a short list that does not fill
  // the panel cannot scroll, and would otherwise never ask again. The observer has already seen the sentinel in
  // range, so it will not fire again by itself.
  const retryAfterFailure = () => {
    if (!pausedAfterFailure.current) return;
    pausedAfterFailure.current = false;
    const list = listRef.current;
    const sentinel = sentinelRef.current;
    // In range is what the observer uses: no more than one list height below the list's bottom edge.
    if (list && sentinel && sentinel.getBoundingClientRect().top - list.getBoundingClientRect().bottom <= list.clientHeight) {
      void loadMore();
    }
  };

  return (
    <SecondaryPanel
      header={<SidebarBackHeader title={title} onBack={onBack} backgroundColor="var(--surface-raised)" />}
    >
      {/* A full-height column: the search stays put and only the list below it scrolls */}
      <Flex direction="column" gap="3" style={{ height: '100%', minHeight: 0 }}>
        {!projectId && (
          <SearchField
            placeholder={t('nav.searchChatsPlaceholder')}
            aria-label={t('nav.searchChats')}
            value={searchInput}
            onChange={setSearchInput}
          />
        )}

        {/* Chat list: rows sit flush, one 36px row after another, like the skeleton */}
        <Flex
          ref={listRef}
          direction="column"
          className="no-scrollbar"
          aria-busy={isLoading || isLoadingMore || undefined}
          onScroll={retryAfterFailure}
          onWheel={retryAfterFailure}
          onTouchMove={retryAfterFailure}
          style={{ flex: 1, minHeight: 0, overflowY: 'auto' }}
        >
          {showFirstSkeleton ? (
            <ListSkeleton
              variant="sidebar-row"
              count={skeletonRows}
              statusLabel={t('nav.loadingChats')}
              exiting={listSkeleton.exiting}
            />
          ) : isLoading ? null : failed ? (
            <ListFailed onRetry={() => setAttempt((n) => n + 1)} />
          ) : visibleRows.length > 0 ? (
            visibleRows.map(renderRow)
          ) : hasNextPage ? null : (
            <Flex
              align="center"
              justify="center"
              style={{ padding: 'var(--space-4) var(--space-3)' }}
            >
              <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                {gone ? t('chat.projects.unavailable') : searching ? t('message.noResults') : t('chat.noChatsYet')}
              </Text>
            </Flex>
          )}

          {showMoreSkeleton && (
            <ListSkeleton variant="sidebar-row" count={skeletonRows} statusLabel={t('nav.loadingChats')} />
          )}

          {/* Sentinel for infinite scroll */}
          {showSentinel && <Box ref={sentinelRef} aria-hidden style={{ height: 1, flexShrink: 0 }} />}
        </Flex>
      </Flex>
    </SecondaryPanel>
  );
});
