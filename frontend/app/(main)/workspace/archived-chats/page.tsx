'use client';

import React, { useEffect, useCallback, useState, useMemo, Suspense } from 'react';
import { useSearchParams, useRouter } from 'next/navigation';
import { Flex, Box, IconButton, VisuallyHidden } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SidebarExpandButton } from '@/app/components/sidebar/sidebar-expand-button';
import { touchTarget } from '@/app/components/ui/responsive';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import {
  ArchivedChatsSidebar,
  ArchivedChatView,
  ArchivedChatsEmptyState,
  ArchivedChatSearch,
} from './components';
import { useArchivedChatsStore } from './store';
import type { Conversation } from './types';
import { useChatStore } from '@/chat/store';

/**
 * /workspace/archived-chats
 *
 * Layout: fixed-width left sidebar (archived chat list) + flex content area.
 *
 * URL pattern: /workspace/archived-chats?conversationId=xxx[&agentKey=yyy]
 * - No conversationId → empty state ("Select an archived chat to preview")
 * - conversationId only → assistant archived chat
 * - conversationId + agentKey → agent archived chat
 *
 * After Restore (assistant): navigate to /chat?conversationId=xxx
 * After Restore (agent): navigate to /chat?conversationId=xxx&agentId=yyy
 * After Permanent Delete: select the next conversation in the list,
 *   or show empty state if none remain.
 */
function ArchivedChatsPageContent() {
  const router = useRouter();
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const searchParams = useSearchParams();
  const conversationId = searchParams.get('conversationId');
  const agentKey = searchParams.get('agentKey');
  const [isSearchOpen, setIsSearchOpen] = useState(false);

  // Store slices
  const conversations = useArchivedChatsStore((s) => s.conversations);
  const agentGroups = useArchivedChatsStore((s) => s.agentGroups);
  const isLoadingList = useArchivedChatsStore((s) => s.isLoadingList);
  const isLoadingAgentGroups = useArchivedChatsStore((s) => s.isLoadingAgentGroups);
  const messagesMap = useArchivedChatsStore((s) => s.messagesMap);
  const selected = useArchivedChatsStore((s) => s.selected);
  const isLoadingConversation = useArchivedChatsStore((s) => s.isLoadingConversation);
  const conversationError = useArchivedChatsStore((s) => s.conversationError);

  const loadFailed = useArchivedChatsStore((s) => Boolean(s.listError || s.agentGroupsError));

  // Pagination state
  const assistantPagination = useArchivedChatsStore((s) => s.assistantPagination);
  const agentGroupsPagination = useArchivedChatsStore((s) => s.agentGroupsPagination);

  const loadArchivedConversations = useArchivedChatsStore((s) => s.loadArchivedConversations);
  const loadAgentArchivedConversations = useArchivedChatsStore((s) => s.loadAgentArchivedConversations);
  const loadConversation = useArchivedChatsStore((s) => s.loadConversation);
  const loadMoreForAgent = useArchivedChatsStore((s) => s.loadMoreForAgent);
  const loadMoreAssistantChats = useArchivedChatsStore((s) => s.loadMoreAssistantChats);
  const loadMoreAgentGroups = useArchivedChatsStore((s) => s.loadMoreAgentGroups);
  const removeConversation = useArchivedChatsStore((s) => s.removeConversation);
  const clearSelection = useArchivedChatsStore((s) => s.clearSelection);

  const loadLists = () => {
    void loadArchivedConversations();
    void loadAgentArchivedConversations();
  };
  // ── On mount: load both assistant and agent archived conversations ─────
  useEffect(() => {
    loadLists();
    return () => clearSelection();
  }, []);

  // ── URL → store sync: load conversation when URL params change ──────
  useEffect(() => {
    if (!conversationId) {
      clearSelection();
      return;
    }
    loadConversation(conversationId, '', agentKey ?? null);
  }, [conversationId, agentKey]);

  // ── Race-condition guard for assistant conversations ───────────────────
  useEffect(() => {
    if (!conversationId || agentKey) return;
    if (selected?.id === conversationId) return;
    if (isLoadingConversation) return;
    if (Object.keys(messagesMap).length === 0) return;
    loadConversation(conversationId, '');
  }, [messagesMap]);

  // ── ⌘+K to open search modal ────────────────────────────────────────
  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
        e.preventDefault();
        setIsSearchOpen((prev) => !prev);
      }
    }
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, []);

  // ── Handlers ─────────────────────────────────────────────────────────

  const handleSelect = useCallback(
    (conversation: Conversation, selectedAgentKey?: string | null) => {
      const params = new URLSearchParams();
      params.set('conversationId', conversation.id);
      if (selectedAgentKey) params.set('agentKey', selectedAgentKey);
      router.push(`/workspace/archived-chats?${params.toString()}`);
    },
    [router]
  );

  const handleRestored = useCallback(
    (restoredId: string, restoredAgentKey: string | null) => {
      removeConversation(restoredId, restoredAgentKey);
      useChatStore.getState().bumpConversationsVersion();
      if (restoredAgentKey) {
        router.push(`/chat?conversationId=${restoredId}&agentId=${restoredAgentKey}`);
      } else {
        router.push(`/chat?conversationId=${restoredId}`);
      }
    },
    [router, removeConversation]
  );

  const handleDeleted = useCallback(
    (deletedId: string, deletedAgentKey: string | null) => {
      removeConversation(deletedId, deletedAgentKey);

      // On a phone the list and the conversation take turns, so go back to the list.
      if (isMobile) {
        router.replace('/workspace/archived-chats');
        return;
      }

      // Find the next conversation to show — prefer same section
      if (deletedAgentKey) {
        const group = agentGroups.find((g) => g.agentKey === deletedAgentKey);
        const remaining = (group?.conversations ?? []).filter((c) => c.id !== deletedId);
        if (remaining.length > 0) {
          const deletedIdx = (group?.conversations ?? []).findIndex((c) => c.id === deletedId);
          const nextIdx = Math.min(deletedIdx, remaining.length - 1);
          const params = new URLSearchParams();
          params.set('conversationId', remaining[nextIdx].id);
          params.set('agentKey', deletedAgentKey);
          router.push(`/workspace/archived-chats?${params.toString()}`);
          return;
        }
        // No more in this agent group — check other sections
      }

      const remaining = conversations.filter((c) => c.id !== deletedId);
      if (remaining.length > 0) {
        const deletedIndex = conversations.findIndex((c) => c.id === deletedId);
        const nextIndex = Math.min(deletedIndex, remaining.length - 1);
        router.push(
          `/workspace/archived-chats?conversationId=${remaining[nextIndex].id}`
        );
      } else {
        router.push('/workspace/archived-chats');
      }
    },
    [router, conversations, agentGroups, removeConversation, isMobile]
  );

  // Flatten all conversations for the search modal
  const allConversations = [
    ...conversations,
    ...agentGroups.flatMap((g) => g.conversations),
  ];

  // O(1) lookup: conversationId → agentKey, used by the search modal fallback path.
  const agentKeyById = useMemo(() => {
    const map = new Map<string, string>();
    for (const group of agentGroups) {
      for (const conv of group.conversations) {
        map.set(conv.id, group.agentKey);
      }
    }
    return map;
  }, [agentGroups]);

  // ── Render ────────────────────────────────────────────────────────────

  return (
    <Flex style={{ height: '100%', width: '100%', overflow: 'hidden' }}>
      <VisuallyHidden>
        <h1>{t('workspace.archivedChats.title')}</h1>
      </VisuallyHidden>
      {/* Left: archived chats list. On phones the list and the conversation take turns. */}
      {(!isMobile || !conversationId) && <ArchivedChatsSidebar
        fullWidth={isMobile}
        conversations={conversations}
        agentGroups={agentGroups}
        isLoading={isLoadingList}
        isLoadingAgentGroups={isLoadingAgentGroups}
        onRetry={loadFailed ? loadLists : undefined}
        selectedConversationId={conversationId}
        selectedAgentKey={agentKey}
        onSelect={handleSelect}
        onSearchClick={() => setIsSearchOpen(true)}
        onLoadMoreForAgent={loadMoreForAgent}
        assistantChatsTotalCount={assistantPagination.totalCount}
        assistantChatsHasMore={assistantPagination.hasMore}
        isLoadingMoreAssistantChats={assistantPagination.isLoadingMore}
        onLoadMoreAssistantChats={loadMoreAssistantChats}
        agentGroupsTotalCount={agentGroupsPagination.totalCount}
        agentGroupsHasMore={agentGroupsPagination.hasMore}
        isLoadingMoreAgentGroups={agentGroupsPagination.isLoadingMore}
        onLoadMoreAgentGroups={loadMoreAgentGroups}
        onRestored={handleRestored}
        onDeleted={handleDeleted}
      />}

      {/* Right: conversation preview or empty state */}
      {(!isMobile || conversationId) && (
      <Flex direction="column" style={{ flex: 1, minWidth: 0, overflow: 'hidden' }}>
        {isMobile && (
          <Flex align="center" gap="2" style={{ paddingInline: 'var(--space-3)', height: 48, flexShrink: 0, borderBottom: '1px solid var(--olive-3)' }}>
            <SidebarExpandButton placement="inline" />
            <IconButton
              variant="ghost"
              color="gray"
              aria-label={t('common.back')}
              onClick={() => router.replace('/workspace/archived-chats')}
              style={touchTarget(true)}
            >
              <MaterialIcon name="arrow_back" size={20} color="var(--gray-11)" />
            </IconButton>
          </Flex>
        )}
      <Box style={{ flex: 1, overflow: 'hidden', position: 'relative' }}>
        {!conversationId ? (
          <ArchivedChatsEmptyState />
        ) : (
          <ArchivedChatView
            conversationTitle={selected?.title ?? ''}
            messages={selected?.messages ?? []}
            isLoading={isLoadingConversation || selected?.id !== conversationId}
            error={conversationError}
          />
        )}
      </Box>
      </Flex>
      )}

      {/* Search modal */}
      <ArchivedChatSearch
        open={isSearchOpen}
        onClose={() => setIsSearchOpen(false)}
        conversations={allConversations}
        isLoading={isLoadingList || isLoadingAgentGroups}
        onSelect={(id, selectedAgentKey) => {
          if (selectedAgentKey) {
            router.push(
              `/workspace/archived-chats?conversationId=${id}&agentKey=${selectedAgentKey}`
            );
            return;
          }
          // Fallback: check local agent groups for browse-mode selections
          const foundAgentKey = agentKeyById.get(id);
          if (foundAgentKey) {
            router.push(
              `/workspace/archived-chats?conversationId=${id}&agentKey=${foundAgentKey}`
            );
            return;
          }
          router.push(`/workspace/archived-chats?conversationId=${id}`);
        }}
      />
    </Flex>
  );
}

export default function ArchivedChatsPage() {
  return (
    <Suspense>
      <ArchivedChatsPageContent />
    </Suspense>
  );
}
