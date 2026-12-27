'use client';

import { overlayWidth } from '@/app/components/ui/responsive';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import React, { useEffect, useRef, useState, useMemo, useCallback } from 'react';
import { createPortal } from 'react-dom';
import { Box, Flex, Text, TextField, Theme } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { useThemeAppearance } from '@/app/components/theme-provider';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { groupConversationsByTime, getNonEmptyGroups } from '@/chat/sidebar/time-group';
import { useLocalDay } from '@/lib/hooks/use-local-day';
import type { TimeGroupKey } from '@/lib/utils/group-by-time';
import { TimeGroupedSkeleton } from '@/chat/components/search/skeleton';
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
  const isMobile = useIsMobile();
  const { appearance } = useThemeAppearance();
  const { t } = useTranslation();
  const inputRef = useRef<HTMLInputElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);

  const [searchQuery, setSearchQuery] = useState('');
  const [contentLeft, setContentLeft] = useState(0);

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

  // Measure main content area offset
  useEffect(() => {
    if (!open) return;

    function measure() {
      const contentArea = document.querySelector('[data-main-content]');
      if (contentArea) {
        setContentLeft(contentArea.getBoundingClientRect().left);
      }
    }

    measure();
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  }, [open]);

  // Focus input on open
  useEffect(() => {
    if (open) {
      setSearchQuery('');
      setSearchResults([]);
      setSearchError(null);
      requestAnimationFrame(() => {
        inputRef.current?.focus();
      });
    }
  }, [open]);

  // Escape to close
  useEffect(() => {
    if (!open) return;

    function handleKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
      }
    }

    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [open, onClose]);

  // Body scroll lock
  useEffect(() => {
    if (!open) return;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = '';
    };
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

  const handleSearchChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    setSearchQuery(e.target.value);
  }, []);

  const hasSearchQuery = searchQuery.trim().length > 0;
  const showSearchResults = hasSearchQuery;

  if (!open) return null;

  const overlay = (
    <Theme
      accentColor="jade"
      grayColor="olive"
      appearance={appearance}
      radius="medium"
    >
      <div
        onClick={(e: React.MouseEvent) => {
          if (e.target === e.currentTarget) onClose();
        }}
        style={{
          position: 'fixed',
          top: 0,
          left: isMobile ? 0 : contentLeft,
          right: 0,
          bottom: 0,
          zIndex: 50,
          display: 'flex',
          alignItems: 'flex-start',
          justifyContent: 'center',
          paddingTop: isMobile ? 0 : '15vh',
        }}
      >
        <Flex
          ref={panelRef}
          direction="column"
          onClick={(e: React.MouseEvent) => e.stopPropagation()}
          style={{
            width: isMobile ? '100%' : overlayWidth(600),
            maxHeight: isMobile ? '100dvh' : '512px',
            backdropFilter: 'var(--frost-filter)',
            WebkitBackdropFilter: 'var(--frost-filter)',
            backgroundColor: 'var(--frost-bg-strong)',
            border: '1px solid var(--olive-3)',
            borderRadius: 'var(--radius-2)',
            boxShadow: '0px 20px 48px 0px var(--black-a6)',
            overflow: 'hidden',
          }}
        >
          {/* Search input */}
          <form onSubmit={(e) => e.preventDefault()}>
            <Box style={{ padding: 'var(--space-3) var(--space-3) 0' }}>
              <TextField.Root
                ref={inputRef}
                size="3"
                placeholder={t('nav.searchChats') + '...'}
                value={searchQuery}
                onChange={handleSearchChange}
                style={{ width: '100%' }}
              >
                <TextField.Slot>
                  <MaterialIcon name="search" size={18} color="var(--slate-a11)" />
                </TextField.Slot>
              </TextField.Root>
            </Box>
          </form>

          {/* Scrollable content area */}
          <Box
            className="no-scrollbar"
            style={{
              flex: 1,
              overflowY: 'auto',
              padding: 'var(--space-3)',
            }}
          >
            {showSearchResults ? (
              /* Search results from backend */
              isSearching ? (
                <TimeGroupedSkeleton />
              ) : searchError ? (
                <Flex align="center" justify="center" style={{ padding: 'var(--space-6)' }}>
                  <Text size="2" style={{ color: 'var(--red-11)' }}>
                    {loadFailureText(t('workspace.archivedChats.searchError'), searchError.error)}
                  </Text>
                </Flex>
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
                <Flex align="center" justify="center" style={{ padding: 'var(--space-6)' }}>
                  <Text size="2" style={{ color: 'var(--slate-a11)' }}>
                    {t('message.noResults')}
                  </Text>
                </Flex>
              )
            ) : (
              /* Default: time-grouped browse view */
              isLoading ? (
                <TimeGroupedSkeleton />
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
                            color: 'var(--slate-a11)',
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
                    <Flex align="center" justify="center" style={{ padding: 'var(--space-6)' }}>
                      <Text size="2" style={{ color: 'var(--slate-a11)' }}>
                        {t('workspace.archivedChats.emptyList')}
                      </Text>
                    </Flex>
                  )}
                </Flex>
              )
            )}
          </Box>
        </Flex>
      </div>

      <style>{`
        @keyframes pulse {
          0%, 100% { opacity: 0.4; }
          50% { opacity: 0.8; }
        }
      `}</style>
    </Theme>
  );

  return createPortal(overlay, document.body);
}
