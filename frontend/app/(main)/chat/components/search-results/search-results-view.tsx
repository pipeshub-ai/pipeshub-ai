'use client';

import React from 'react';
import { Flex, Box, Text, Badge, IconButton, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { SearchResultsExtras } from '@/config';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { withCurrentOrgId } from '@/lib/navigation';
import { SearchDegradedNote } from '../message-area/search-degraded-note';
import { AccessNotices, readAccessNotices } from '@/app/components/feedback/access-notice';
import { LimitedSourcesNote } from '@/app/components/license-notices/limited-sources-note';
import { ICON_SIZES } from '@/lib/constants/icon-sizes';
import { useChatStore } from '@/chat/store';
import { useCitationActions } from '../message-area/response-tabs/citations/use-citation-actions';
import { SearchResultCard } from './search-result-card';
import { searchResultToCitationData } from './search-result-to-citation';
import { useDemoDataActive } from '@/app/(main)/workspace/connectors/demo-data/use-demo-data';
import { ConnectorIcon } from '@/app/components/ui';
import type { SearchResultItem, UnindexedMatch } from '@/chat/types';

/**
 * Skeleton card for loading state.
 */
function SearchResultSkeleton() {
  return (
    <Flex
      direction="column"
      gap="3"
      style={{
        backgroundColor: 'var(--olive-2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-1)',
        padding: 'var(--space-4)',
      }}
    >
      <Flex align="center" justify="between">
        <Flex align="center" gap="2">
          <Box
            style={{
              width: 16,
              height: 16,
              borderRadius: 'var(--radius-1)',
              backgroundColor: 'var(--olive-4)',
              animation: 'pulse 1.5s ease-in-out infinite',
            }}
          />
          <Box
            style={{
              width: 80,
              height: 12,
              borderRadius: 'var(--radius-1)',
              backgroundColor: 'var(--olive-4)',
              animation: 'pulse 1.5s ease-in-out infinite',
            }}
          />
        </Flex>
        <Box
          style={{
            width: 40,
            height: 12,
            borderRadius: 'var(--radius-1)',
            backgroundColor: 'var(--olive-4)',
            animation: 'pulse 1.5s ease-in-out infinite',
          }}
        />
      </Flex>
      <Box
        style={{
          width: '70%',
          height: 16,
          borderRadius: 'var(--radius-1)',
          backgroundColor: 'var(--olive-4)',
          animation: 'pulse 1.5s ease-in-out infinite',
        }}
      />
      <Box
        style={{
          width: '100%',
          height: 12,
          borderRadius: 'var(--radius-1)',
          backgroundColor: 'var(--olive-4)',
          animation: 'pulse 1.5s ease-in-out infinite',
        }}
      />
      <Box
        style={{
          width: '90%',
          height: 12,
          borderRadius: 'var(--radius-1)',
          backgroundColor: 'var(--olive-4)',
          animation: 'pulse 1.5s ease-in-out infinite',
        }}
      />
      <Box
        style={{
          width: 100,
          height: 22,
          borderRadius: 'var(--radius-2)',
          backgroundColor: 'var(--olive-4)',
          animation: 'pulse 1.5s ease-in-out infinite',
        }}
      />
    </Flex>
  );
}

/**
 * Search results view — rendered when in search mode with results or a search in progress.
 * Width is owned by the shared chat content column in page.tsx.
 */
export function SearchResultsView() {
  // Once per page, so each card's Demo badge is a cheap lookup.
  useDemoDataActive();
  const { t } = useTranslation();
  const searchResults = useChatStore((s) => s.searchResults);
  const searchQuery = useChatStore((s) => s.searchQuery);
  const isSearching = useChatStore((s) => s.isSearching);
  const searchError = useChatStore((s) => s.searchError);
  const searchResponseMeta = useChatStore((s) => s.searchResponseMeta);
  const serverEmptyMessage =
    typeof searchResponseMeta?.message === 'string' ? searchResponseMeta.message : '';
  const unindexedMatches =
    (searchResponseMeta?.searchResponse as { unindexedMatches?: UnindexedMatch[] } | undefined)
      ?.unindexedMatches ?? [];
  const accessNotices = readAccessNotices(
    (searchResponseMeta?.searchResponse as { accessNotices?: unknown } | undefined)?.accessNotices
  );
  const rawSearchIncomplete = (
    searchResponseMeta?.searchResponse as { searchIncomplete?: unknown } | undefined
  )?.searchIncomplete;
  const searchIncomplete =
    typeof rawSearchIncomplete === 'string' && rawSearchIncomplete.trim().length > 0
      ? rawSearchIncomplete.trim()
      : '';
  const emptyStateMessage =
    searchIncomplete && serverEmptyMessage.startsWith(searchIncomplete)
      ? serverEmptyMessage.slice(searchIncomplete.length).trim()
      : serverEmptyMessage;
  // "Nothing to search yet" is only true of a connector that has never finished a sync; a resync gets the banner and the usual no-match text.
  const syncing = accessNotices.find((n) => n.code === 'connector_syncing' && n.firstSync === true);
  const showsEmptyState =
    !isSearching && !searchError && searchResults.length === 0 && unindexedMatches.length === 0 && !!searchQuery;
  const setMode = useChatStore((s) => s.setMode);
  const { onPreview } = useCitationActions();

  const handleOpenSource = (_result: SearchResultItem) => {
    // webUrl is already opened in SearchResultCard via window.open
  };

  const handlePreview = (result: SearchResultItem) => {
    onPreview(searchResultToCitationData(result));
  };

  const backToChatLabel = t('chat.backToChat', { defaultValue: 'Back to chat' });
  const handleBackToChat = () => {
    setMode('chat');
    useChatStore.getState().clearSearchResults();
  };

  return (
    <Flex
      direction="column"
      style={{
        flex: 1,
        width: '100%',
        minHeight: 0,
        position: 'relative',
        zIndex: 10,
        overflow: 'hidden',
        paddingTop: 'var(--space-6)',
      }}
    >
      {/* Query heading */}
      {searchQuery && (
        <Box style={{ marginBottom: 'var(--space-4)', padding: '0 var(--space-2)' }}>
          <Text
            size="6"
            weight="medium"
            style={{
              color: 'var(--slate-12)',
              lineHeight: 'var(--line-height-6)',
            }}
          >
            {searchQuery}
          </Text>
        </Box>
      )}

      {/* "Results" tab header with count + close/back-to-chat button */}
      <Flex
        align="center"
        justify="between"
        gap="2"
        style={{
          height: 'var(--space-7)',
          padding: '0 var(--space-2)',
          marginBottom: 'var(--space-2)',
        }}
      >
        <Flex align="center" gap="2">
          <Box
            style={{
              height: '100%',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              paddingLeft: 'var(--space-2)',
              paddingRight: 'var(--space-2)',
              position: 'relative',
            }}
          >
            <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('chat.results')}
            </Text>
            {/* Active tab underline */}
            <Box
              style={{
                position: 'absolute',
                bottom: 0,
                left: 0,
                right: 0,
                height: '2px',
                backgroundColor: 'var(--accent-10)',
              }}
            />
          </Box>
          {!isSearching && searchResults.length > 0 && (
            <Badge
              size="1"
              variant="soft"
              style={{
                background: 'var(--accent-a3)',
                color: 'var(--accent-a11)',
                fontWeight: 500,
                borderRadius: 'var(--radius-1)',
              }}
            >
              {searchResults.length}
            </Badge>
          )}
        </Flex>

        <Flex align="center" gap="2">
          {!isSearching && !searchError && <SearchResultsExtras meta={searchResponseMeta} />}
          <Tooltip content={backToChatLabel} side="top">
            <IconButton
              variant="ghost"
              color="gray"
              size="2"
              aria-label={backToChatLabel}
              onClick={handleBackToChat}
              style={{ margin: 0 }}
            >
              <MaterialIcon name="close" size={ICON_SIZES.PRIMARY} color="var(--slate-11)" />
            </IconButton>
          </Tooltip>
        </Flex>
      </Flex>

      {/* Separator */}
      <Box
        style={{
          height: '1px',
          backgroundColor: 'var(--slate-a6)',
          marginLeft: 'var(--space-2)',
          marginRight: 'var(--space-2)',
          marginBottom: 'var(--space-4)',
        }}
      />

      {/* Results list */}
      <Flex
        direction="column"
        gap="2"
        className="no-scrollbar"
        style={{
          flex: 1,
          overflowY: 'auto',
          padding: '0 var(--space-2)',
          // As tall as the fade below, so the last result can scroll clear of it.
          paddingBottom: 'var(--space-7)',
          // The list fades out above the composer, as a chat's transcript does, instead of a hard cut.
          maskImage: 'linear-gradient(to bottom, black calc(100% - var(--space-7)), transparent)',
        }}
      >
        {!isSearching && !searchError &&
          (searchResponseMeta?.searchResponse as { searchDegraded?: boolean } | undefined)?.searchDegraded === true && (
            <SearchDegradedNote />
          )}

        {!isSearching && !searchError && searchIncomplete && (
          <Flex align="center" gap="1" role="status" style={{ marginBlock: 'var(--space-2)', color: 'var(--slate-11)' }}>
            <MaterialIcon name="info" size={14} color="var(--slate-11)" />
            <Text size="1">{searchIncomplete}</Text>
          </Flex>
        )}

        {!isSearching && !searchError && <LimitedSourcesNote />}

        {!isSearching && !searchError && (
          <AccessNotices
            // The empty state below already says this source is syncing; don't say it twice.
            notices={showsEmptyState && syncing ? accessNotices.filter((n) => n !== syncing) : accessNotices}
          />
        )}

        {/* Loading state */}
        {isSearching && (
          <>
            <SearchResultSkeleton />
            <SearchResultSkeleton />
            <SearchResultSkeleton />
          </>
        )}

        {/* Error state */}
        {!isSearching && searchError && (
          <Flex
            align="center"
            justify="center"
            style={{
              padding: 'var(--space-6)',
              color: 'var(--red-11)',
            }}
          >
            <Text size="2">{searchError}</Text>
          </Flex>
        )}

        {/* Empty state */}
        {showsEmptyState && (
          <Flex
            direction="column"
            align="center"
            justify="center"
            gap="2"
            style={{ padding: 'var(--space-6)' }}
          >
            <Text size="2" style={{ color: 'var(--slate-11)' }}>
              {syncing
                ? t(syncing.connectorName ? 'accessNotice.emptySyncing' : 'accessNotice.emptySyncing_unnamed', { name: syncing.connectorName })
                : emptyStateMessage || t('chat.noResultsFor', { query: searchQuery })}
            </Text>
            {syncing ? <Text size="1" style={{ color: 'var(--slate-11)' }}>{t('accessNotice.noAccess.justGotAccess')}</Text> : null}
          </Flex>
        )}

        {/* Result cards */}
        {!isSearching && !searchError &&
          searchResults.map((result, index) => (
            <SearchResultCard
              key={`${result.metadata.recordId}-${result.block_index}-${index}`}
              result={result}
              onOpenSource={handleOpenSource}
              onPreview={handlePreview}
            />
          ))}
        {/* Name-only matches: records whose content is not indexed yet */}
        {!isSearching && !searchError && unindexedMatches.length > 0 && (
          <Flex direction="column" gap="2" style={{ marginTop: 'var(--space-3)' }}>
            <Text size="2" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {t('chat.matchedByName')}
            </Text>
            {unindexedMatches.map((m) => (
              <a
                key={m.recordId}
                // In the workspace the search ran in (the tab may open signed in to another).
                href={withCurrentOrgId(`/record/${encodeURIComponent(m.recordId)}/`)}
                target="_blank"
                rel="noreferrer"
                style={{ textDecoration: 'none' }}
              >
                <Flex
                  align="center"
                  gap="3"
                  style={{
                    backgroundColor: 'var(--olive-2)',
                    border: '1px solid var(--olive-3)',
                    borderRadius: 'var(--radius-1)',
                    padding: 'var(--space-3) var(--space-4)',
                  }}
                >
                  <ConnectorIcon type={(m.connector ?? '').toLowerCase()} size={16} />
                  <Flex direction="column" style={{ minWidth: 0 }}>
                    <Text size="2" weight="medium" truncate style={{ color: 'var(--slate-12)' }}>
                      {m.recordName}
                    </Text>
                    <Text size="1" style={{ color: 'var(--slate-11)' }}>
                      {t('chat.contentNotIndexedYet')}
                    </Text>
                  </Flex>
                </Flex>
              </a>
            ))}
          </Flex>
        )}
      </Flex>
    </Flex>
  );
}
