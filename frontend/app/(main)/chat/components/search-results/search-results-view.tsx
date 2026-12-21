'use client';

import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Flex, Box, Text, Badge, Button, IconButton, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { SearchResultsExtras, useSearchFilterRowExtras } from '@/config';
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
import { ChatApi } from '@/chat/api';
import {
  type RecordPerson,
  type SearchResponse,
  type SearchResultItem,
  type UnindexedMatch,
} from '@/chat/types';
import { isRequestCancelledError } from '@/lib/api';
import { searchScopeOf } from '@/chat/utils/search-scope';
import { currentSearchGeneration, latestSearchRefines, runSearch } from '@/chat/utils/run-search';
import { SearchFilterRow } from './search-filter-row';
import { HiddenForNoPersonNote } from './narrowing-notes';
import {
  EMPTY_NARROWING,
  SEARCH_FETCH_LIMIT,
  SEARCH_PAGE_SIZE,
  narrowResults,
  narrowingCount,
  narrowingToSearchFields,
  sameNarrowing,
  sourceKeyOf,
  type ResultNarrowing,
} from './narrowing';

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

interface Widened {
  narrowing: ResultNarrowing;
  results: SearchResultItem[];
  response: SearchResponse['searchResponse'] | undefined;
  sourcesInBrowser: boolean;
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

  // Filters narrow the results already fetched; a new search starts unfiltered.
  const [narrowing, setNarrowing] = useState<ResultNarrowing>(EMPTY_NARROWING);
  const [visibleCount, setVisibleCount] = useState(SEARCH_PAGE_SIZE);
  // "Search everything with these filters": the server's answer for exactly the filters it was asked with, with its
  // own notices, and whether the Source filter is still the page's to apply.
  const [widened, setWidened] = useState<Widened | null>(null);
  const [widening, setWidening] = useState(false);
  const [widenError, setWidenError] = useState<string | null>(null);
  const widenAbort = useRef<AbortController | null>(null);
  const widenedNow = widened !== null && sameNarrowing(widened.narrowing, narrowing) ? widened : null;

  // The notices describe the answer on screen: the first search's, or the one from searching everything.
  const responseNow = (widenedNow ? widenedNow.response : searchResponseMeta?.searchResponse) as
    | { unindexedMatches?: UnindexedMatch[]; accessNotices?: unknown; searchDegraded?: boolean }
    | undefined;
  // A Source filter the page applies itself applies to the name-only matches too, by the apps of the results that
  // showed it: a name-only match names its app by the app's own name, not by its type.
  const allUnindexed = responseNow?.unindexedMatches ?? [];
  const pickedApps =
    widenedNow?.sourcesInBrowser && narrowing.sources.length
      ? new Set(
          [...searchResults, ...widenedNow.results]
            .filter((r) => narrowing.sources.includes(sourceKeyOf(r.metadata)))
            .map((r) => r.metadata.connectorId),
        )
      : null;
  const unindexedMatches = pickedApps
    ? allUnindexed.filter(
        (m) => (m.connectorId && pickedApps.has(m.connectorId)) || narrowing.sources.includes(m.connector ?? ''),
      )
    : allUnindexed;
  const accessNotices = readAccessNotices(responseNow?.accessNotices);
  // "Nothing to search yet" is only true of a connector that has never finished a sync; a resync gets the banner and the usual no-match text.
  const syncing = accessNotices.find((n) => n.code === 'connector_syncing' && n.firstSync === true);
  const showsEmptyState =
    !isSearching && !searchError && searchResults.length === 0 && unindexedMatches.length === 0 && !!searchQuery;
  const setMode = useChatStore((s) => s.setMode);
  const { onPreview } = useCitationActions();

  // Every result of this search and its refinements: a Source kept through a refinement still knows all the sources it
  // stood for when searching everything, even those the refined answer no longer shows.
  const resultsSinceSearch = useRef<SearchResultItem[]>(searchResults);
  useEffect(() => {
    widenAbort.current?.abort();
    widenAbort.current = null;
    resultsSinceSearch.current = latestSearchRefines() ? [...resultsSinceSearch.current, ...searchResults] : searchResults;
    // Asking the same search again with a build's filter keeps the person's own; a new search starts unfiltered.
    if (!latestSearchRefines()) setNarrowing(EMPTY_NARROWING);
    setVisibleCount(SEARCH_PAGE_SIZE);
    setWidened(null);
    setWidening(false);
    setWidenError(null);
  }, [searchResults]);
  useEffect(() => () => widenAbort.current?.abort(), []);

  const changeNarrowing = (next: ResultNarrowing) => {
    setNarrowing(next);
    setVisibleCount(SEARCH_PAGE_SIZE);
    setWidenError(null);
  };

  const activeFilters = narrowingCount(narrowing);
  // Changing a filter after searching everything goes back to narrowing what the first search fetched. The server's
  // answer is shown as it came: a match whose author could not be read stays. Only a Source filter the request could
  // not carry is applied here, and on the connector, which every result has.
  const shown = useMemo(() => {
    if (!widenedNow) return narrowResults(searchResults, narrowing);
    return widenedNow.sourcesInBrowser
      ? narrowResults(widenedNow.results, { ...EMPTY_NARROWING, sources: narrowing.sources })
      : widenedNow.results;
  }, [widenedNow, searchResults, narrowing]);
  const visible = shown.slice(0, visibleCount);
  const showingFiltered = !isSearching && !searchError && searchResults.length > 0;
  // A callback kept from an earlier render does nothing once a newer search has started or search was closed, so it
  // cannot cancel that search or bring a closed one back.
  const generationAtRender = currentSearchGeneration();
  const rowExtras = useSearchFilterRowExtras(() => {
    const unchanged = currentSearchGeneration() === generationAtRender;
    if (unchanged && searchQuery && useChatStore.getState().searchQuery === searchQuery) void runSearch(searchQuery, true);
  });
  // A filter the server applied can leave nothing, or be mid-search: its row stays so it can be changed or cleared, and
  // while a refinement runs, so the control just changed keeps its focus.
  const showsFilterRow =
    showingFiltered || (!!searchQuery && (rowExtras.active || (isSearching && latestSearchRefines())));

  const searchEverything = async () => {
    widenAbort.current?.abort();
    const controller = new AbortController();
    widenAbort.current = controller;
    const asked = narrowing;
    setWidenError(null);
    // The scope the first search ran in: inside a project, the project's sources and its id (`searchScopeOf`). Search
    // is never offered with an agent, so the agent is read from the open chat alone.
    const state = useChatStore.getState();
    const activeSlot = state.activeSlotId ? state.slots[state.activeSlotId] : undefined;
    const scope = searchScopeOf(state, activeSlot?.threadAgentId?.trim() || null);
    // Inside a project, what it lists (nothing known before its details load).
    const project = scope.projectId
      ? state.projectScope?.projectId === scope.projectId
        ? state.projectScope
        : { connectors: [], knowledgeCollectionRows: [], knowledgeDefaults: { apps: [], kb: [] } }
      : undefined;
    const request = narrowingToSearchFields(scope.filters, asked, resultsSinceSearch.current, project);
    // The picked sources are all outside what this search may read: nothing can match, so nothing is asked.
    if (request === null) {
      widenAbort.current = null;
      setWidened({ narrowing: asked, results: [], response: undefined, sourcesInBrowser: false });
      setVisibleCount(SEARCH_PAGE_SIZE);
      return;
    }
    setWidening(true);
    try {
      const response = await ChatApi.search(
        // A refinement of the search already in history, not a new one.
        {
          query: searchQuery,
          limit: SEARCH_FETCH_LIMIT,
          ...request.fields,
          ...(scope.projectId ? { projectId: scope.projectId } : {}),
          ...(scope.noSources ? { noSources: true } : {}),
          saveHistory: false,
        },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      setWidened({
        narrowing: asked,
        results: response.searchResponse?.searchResults ?? [],
        response: response.searchResponse,
        sourcesInBrowser: request.sourcesInBrowser,
      });
      setVisibleCount(SEARCH_PAGE_SIZE);
    } catch (error: unknown) {
      if (isRequestCancelledError(error) || controller.signal.aborted) return;
      setWidenError(t('search.filters.searchFailed'));
    } finally {
      if (widenAbort.current === controller) {
        widenAbort.current = null;
        setWidening(false);
      }
    }
  };

  const pickAuthor = (p: RecordPerson) => changeNarrowing({ ...narrowing, authorIds: [p.id] });
  const pickModifier = (p: RecordPerson) => changeNarrowing({ ...narrowing, modifierIds: [p.id] });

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
        // No z-index: the composer row below this panel (z-index 1 in the chat page) grows its inline panels, such
        // as the model picker, up over the results. A z-index here painted the results over those panels.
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
              data-testid="results-count"
              size="1"
              variant="soft"
              style={{
                background: 'var(--accent-a3)',
                color: 'var(--accent-a11)',
                fontWeight: 500,
                borderRadius: 'var(--radius-1)',
              }}
            >
              {/* The answer on screen: after searching everything, the server's count, not the first search's. */}
              {widenedNow ? shown.length : searchResults.length}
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
          marginBottom: showsFilterRow ? 'var(--space-3)' : 'var(--space-4)',
        }}
      />

      {showsFilterRow && (
        <Flex direction="column" gap="2" style={{ marginBottom: 'var(--space-3)' }}>
          <SearchFilterRow results={searchResults} value={narrowing} onChange={changeNarrowing} extras={rowExtras} />
          {showingFiltered && activeFilters > 0 && (
            <Flex
              align="center"
              gap="3"
              wrap="wrap"
              role="status"
              style={{ padding: '0 var(--space-2)', rowGap: 'var(--space-1)' }}
            >
              <Text size="1" weight="medium" style={{ color: 'var(--gray-12)' }} data-testid="narrowing-count">
                {widenedNow
                  ? t('search.filters.searchedEverything', { count: shown.length })
                  : t('search.filters.showing', { shown: shown.length, count: searchResults.length })}
              </Text>
              {/* The server's answer hides nothing; only the first search's narrowing does. */}
              {!widenedNow && <HiddenForNoPersonNote results={searchResults} narrowing={narrowing} />}
            </Flex>
          )}
        </Flex>
      )}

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
        {!isSearching && !searchError && responseNow?.searchDegraded === true && (
            <SearchDegradedNote />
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
                : serverEmptyMessage || t('chat.noResultsFor', { query: searchQuery })}
            </Text>
            {syncing ? <Text size="1" style={{ color: 'var(--slate-11)' }}>{t('accessNotice.noAccess.justGotAccess')}</Text> : null}
          </Flex>
        )}

        {/* Result cards */}
        {!isSearching && !searchError &&
          visible.map((result, index) => (
            <SearchResultCard
              key={`${result.metadata.recordId}-${result.block_index}-${index}`}
              result={result}
              onOpenSource={handleOpenSource}
              onPreview={handlePreview}
              onPickAuthor={pickAuthor}
              onPickModifier={pickModifier}
            />
          ))}

        {showingFiltered && shown.length > visible.length && (
          <Flex justify="center">
            <Button
              size="2"
              variant="outline"
              color="gray"
              onClick={() => setVisibleCount((n) => n + SEARCH_PAGE_SIZE)}
              style={{ cursor: 'pointer' }}
            >
              {t('search.filters.showMore')}
            </Button>
          </Flex>
        )}

        {/* Filters left nothing: the chips above stay, so the way out is right there */}
        {showingFiltered && shown.length === 0 && (
          <Flex
            direction="column"
            align="center"
            gap="1"
            role="status"
            style={{ padding: 'var(--space-6) var(--space-4)', textAlign: 'center' }}
          >
            <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {t('search.filters.noneTitle')}
            </Text>
            <Text size="1" style={{ color: 'var(--gray-11)' }}>
              {widenedNow ? t('search.filters.noneBodySearchedEverything') : t('search.filters.noneBody')}
            </Text>
          </Flex>
        )}

        {/* Narrowing never searches again; this is the one way to look further with the same filters */}
        {showingFiltered && activeFilters > 0 && !widenedNow && (
          <Flex
            direction="column"
            gap="2"
            style={{
              marginTop: 'var(--space-2)',
              padding: 'var(--space-3) var(--space-4)',
              borderRadius: 'var(--radius-3)',
              border: '1px solid var(--olive-3)',
              backgroundColor: 'var(--olive-2)',
            }}
          >
            <Flex align="center" justify="between" gap="3" wrap="wrap">
              <Text size="1" style={{ color: 'var(--gray-11)' }}>
                {t('search.filters.narrowNote')}
              </Text>
              <Button
                size="2"
                variant="soft"
                loading={widening}
                onClick={searchEverything}
                style={{ cursor: 'pointer' }}
              >
                <MaterialIcon name="search" size={16} color="currentColor" />
                {t('search.filters.searchEverything')}
              </Button>
            </Flex>
            {widenError && (
              <Text size="2" role="alert" style={{ color: 'var(--red-11)' }}>
                {widenError}
              </Text>
            )}
          </Flex>
        )}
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
