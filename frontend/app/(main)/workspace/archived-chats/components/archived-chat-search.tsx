'use client';

import React, { useEffect, useRef, useState, useMemo, useCallback } from 'react';
import { Box, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { AppDialog } from '@/app/components/ui/app-dialog';
import { EmptyState } from '@/app/components/ui/empty-state';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Notice } from '@/app/components/ui/notice';
import { SearchField } from '@/app/components/ui/search-field';
import { groupConversationsByTime, getNonEmptyGroups } from '@/chat/sidebar/time-group';
import { useLocalDay } from '@/lib/hooks/use-local-day';
import type { TimeGroupKey } from '@/lib/utils/group-by-time';
import { ChatRow } from '@/chat/components/search/chat-row';
import { SearchResultRow } from '@/chat/components/search/search-result-row';
import { useDebouncedSearch } from '@/knowledge-base/hooks/use-debounced-search';
import { ArchivedChatsApi } from '../api';
import { loadFailureText } from '@/app/(main)/workspace/components/load-failure-text';
import type { Conversation } from '../types';

const TIME_GROUP_I18N: Record<TimeGroupKey, string> = {
  'Today': 'timeGroup.today',
  'Yesterday': 'timeGroup.yesterday',
  'Previous 7 Days': 'timeGroup.previous7Days',
  'Older': 'timeGroup.older',
};

interface ArchivedChatSearchProps {
  open: boolean;
  onClose: () => void;
  conversations: Conversation[];
  isLoading: boolean;
  onSelect: (conversationId: string, agentKey?: string | null) => void;
}

export function ArchivedChatSearch({
  open,
  onClose,
  conversations,
  isLoading,
  onSelect,
}: ArchivedChatSearchProps) {
  const { t } = useTranslation();

  const [searchQuery, setSearchQuery] = useState('');

  // Debounce search input (300ms)
  const debouncedSearch = useDebouncedSearch(searchQuery, 300);

  // Backend search results state
  const [searchResults, setSearchResults] = useState<
    (Conversation & { source?: 'assistant' | 'agent'; agentKey?: string })[]
  >([]);
  const [isSearching, setIsSearching] = useState(false);
  // The caught error, worded at render: `t` in the load's deps would load again on a language switch.
  // Boxed, as a caught value can itself be falsy.
  const [searchError, setSearchError] = useState<{ error: unknown } | null>(null);

  // Ref to track in-flight request for cancellation
  const abortControllerRef = useRef<AbortController | null>(null);

  const today = useLocalDay();
  const timeGroups = useMemo(() => {
    const grouped = groupConversationsByTime(conversations, today);
    return getNonEmptyGroups(grouped);
  }, [conversations, today]);

  useEffect(() => {
    if (open) {
      setSearchQuery('');
      setSearchResults([]);
      setSearchError(null);
    }
  }, [open]);

  // Fetch search results from backend when debounced query changes
  useEffect(() => {
    const query = debouncedSearch.trim();
    if (!query) {
      setSearchResults([]);
      setIsSearching(false);
      setSearchError(null);
      return;
    }

    // Abort previous in-flight request
    abortControllerRef.current?.abort();
    const controller = new AbortController();
    abortControllerRef.current = controller;

    let cancelled = false;
    setIsSearching(true);
    setSearchError(null);

    ArchivedChatsApi.searchArchivedConversations({ search: query, limit: 50 })
      .then((result) => {
        if (cancelled) return;
        setSearchResults(result.conversations);
        setIsSearching(false);
      })
      .catch((err) => {
        if (cancelled) return;
        if (err?.name === 'CanceledError' || err?.name === 'AbortError') return;
        setSearchError({ error: err });
        setIsSearching(false);
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [debouncedSearch]);

  const handleSelectConversation = useCallback(
    (id: string, agentKey?: string | null) => {
      onClose();
      onSelect(id, agentKey);
    },
    [onClose, onSelect],
  );

  const hasSearchQuery = searchQuery.trim().length > 0;
  const showSearchResults = hasSearchQuery;

  return (
    <AppDialog
      open={open}
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
      title={t('nav.searchChats')}
      hideTitle
      width="lg"
    >
      <SearchField
        autoFocus
        size="lg"
        placeholder={t('nav.searchChats') + '...'}
        value={searchQuery}
        onChange={setSearchQuery}
        loading={isSearching}
      />
      {/* One height for every state, so the dialog does not jump while results come and go. */}
      <Box mt="3" className="no-scrollbar" style={{ height: 'min(400px, 60dvh)', overflowY: 'auto' }}>
        {showSearchResults ? (
          /* Search results from backend */
          isSearching ? (
            <ListSkeleton variant="two-line" count={6} statusLabel={t('common.loading')} />
          ) : searchError ? (
            <Notice tone="danger" role="alert">
              {loadFailureText(t('workspace.archivedChats.searchError'), searchError.error)}
            </Notice>
          ) : searchResults.length > 0 ? (
            <Flex direction="column" gap="1">
              {searchResults.map((conv) => (
                <SearchResultRow
                  key={conv.id}
                  conversation={conv}
                  onClick={() =>
                    handleSelectConversation(conv.id, conv.agentKey ?? null)
                  }
                />
              ))}
            </Flex>
          ) : (
            <EmptyState title={t('message.noResults')} />
          )
        ) : (
          /* Default: time-grouped browse view */
          isLoading ? (
            <ListSkeleton variant="two-line" count={6} statusLabel={t('common.loading')} />
          ) : (
            <Flex direction="column" gap="2">
              {timeGroups.map(([groupKey, groupConversations]) => (
                <Flex key={groupKey} direction="column">
                  <Flex
                    align="center"
                    style={{
                      height: 32,
                      padding: '0 var(--space-2)',
                    }}
                  >
                    <Text
                      size="1"
                      style={{
                        color: 'var(--text-tertiary)',
                        fontWeight: 400,
                      }}
                    >
                      {t(TIME_GROUP_I18N[groupKey])}
                    </Text>
                  </Flex>
                  <Flex direction="column" gap="1">
                    {groupConversations.map((conv) => (
                      <ChatRow
                        key={conv.id}
                        conversation={conv}
                        onClick={() => handleSelectConversation(conv.id)}
                        showDate={false}
                      />
                    ))}
                  </Flex>
                </Flex>
              ))}

              {timeGroups.length === 0 && !isLoading && (
                <EmptyState title={t('workspace.archivedChats.emptyList')} />
              )}
            </Flex>
          )
        )}
      </Box>
    </AppDialog>
  );
}
