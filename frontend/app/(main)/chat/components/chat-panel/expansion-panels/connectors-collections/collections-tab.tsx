'use client';

import React, { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Notice } from '@/app/components/ui/notice';
import { useDeferredLoading } from '@/app/components/ui/use-deferred-loading';
import { ChatApi, type KnowledgeBaseForChat, type ListCollectionsForChatResult } from '@/chat/api';
import { useChatStore } from '@/chat/store';
import { useKnowledgeHubViewer } from '@/app/(main)/knowledge-base/knowledge-hub-viewer';
import { hasAnyFilter } from '@/chat/utils/tree-selection';
import { useMainChatConnectorDefaultHint } from '@/chat/hooks/use-main-chat-connector-default-hint';
import { groupByTime, getNonEmptyGroups } from '@/lib/utils/group-by-time';
import { KB_MIN_SEARCH_QUERY_LENGTH } from '@/app/(main)/knowledge-base/utils';
import { useDebouncedSearch } from '@/app/(main)/knowledge-base/hooks/use-debounced-search';
import {
  KnowledgeSearchResults,
  KnowledgeTreeRoot,
  LoadMoreLink,
  type KnowledgeSearchScope,
  type KnowledgeTreeNode,
  type KnowledgeTreeRootAppearance,
} from './knowledge-tree';
import { SearchField } from '@/app/components/ui/search-field';
import type { ChatKnowledgeFilters } from '@/chat/types';

// ── Types ──

/** The picker's selection: the chat `filters`, down to record groups, folders and records. */
export type CollectionScopeSelection = ChatKnowledgeFilters;

export interface CollectionSelectItem {
  id: string;
  name: string;
  nodeType: string;
  updatedAt: number;
  hasChildren?: boolean;
  origin?: string;
  connector?: string;
  subType?: string;
}

// ── Transform API response ──

function transformToCollectionItems(
  knowledgeBases: KnowledgeBaseForChat[]
): CollectionSelectItem[] {
  return knowledgeBases.map((kb) => ({
    id: kb.id,
    name: kb.name,
    nodeType: kb.nodeType,
    updatedAt: kb.updatedAtTimestamp ?? kb.createdAtTimestamp ?? 0,
    hasChildren: kb.hasChildren,
    origin: kb.origin,
    connector: kb.connector,
    subType: kb.subType,
  }));
}

/** A Collection/KB row (origin COLLECTION): an `app` node whose children are its folders and files. */
function isCollectionAppRow(row: CollectionSelectItem): boolean {
  return (row.origin ?? '').toString().trim().toUpperCase() === 'COLLECTION';
}

/** A hub root as a row of the picker tree. */
function toTreeRoot(root: CollectionSelectItem): KnowledgeTreeNode {
  return {
    id: root.id,
    name: root.name,
    nodeType: 'app',
    connector: root.connector?.trim() || root.subType?.trim() || (isCollectionAppRow(root) ? 'KB' : ''),
    hasChildren: root.hasChildren,
    ancestorIds: [],
  };
}

const ROOT_APPS_PAGE_LIMIT = 20;
const MAX_ROOT_PAGES_RESTRICT_MODE = 200;

type ChildListMeta = {
  hasMore: boolean;
  nextCursor: string | null;
  totalItems: number;
};

/**
 * Fold one root-apps page into the running list meta.
 *
 * Keyset paging ends at the absent cursor rather than at a page count, so
 * "there is more" is exactly "the server issued a next cursor". `totalItems`
 * falls back to what has been loaded when the server reports no total.
 */
function mergeRootsListMeta(
  res: ListCollectionsForChatResult,
  newRootsCount: number,
  previous: ChildListMeta | null
): ChildListMeta {
  const totalItems =
    typeof res.serverPagination?.totalItems === 'number'
      ? res.serverPagination.totalItems
      : (previous?.totalItems ?? 0) + newRootsCount;
  return {
    hasMore: Boolean(res.nextCursor),
    nextCursor: res.nextCursor,
    totalItems,
  };
}

// ── Component ──

/**
 * Control which subset of hub roots the tab displays.
 * - `'all'` (default): show everything.
 * - `'connectors'`: show only connector-app roots (not KB / COLLECTION-origin rows).
 * - `'collections'`: show only KB connector rows and COLLECTION-origin rows.
 */
export type CollectionsTabFilterMode = 'all' | 'connectors' | 'collections';

interface CollectionsTabProps {
  selection: CollectionScopeSelection;
  onSelectionChange: (next: CollectionScopeSelection) => void;
  /** When set, only these root ids are listed (e.g. agent-scoped collections). */
  restrictToKbIds?: string[] | null;
  /** Narrows which hub roots are shown — defaults to 'all'. */
  filterMode?: CollectionsTabFilterMode;
  /**
   * `apps-panel`: drawn as the chat's apps panel (its root rows, and the
   * Connectors tab as one "Your apps" list). Other pickers keep the default.
   */
  appearance?: KnowledgeTreeRootAppearance;
}

/**
 * Collections tab: time-grouped hub roots (connector apps and collections).
 * Each root can be selected as a whole, or expanded to select record groups,
 * folders and records inside it.
 */
export function CollectionsTab({
  selection,
  onSelectionChange,
  restrictToKbIds = null,
  filterMode = 'all',
  appearance = 'default',
}: CollectionsTabProps) {
  const [searchQuery, setSearchQuery] = useState('');
  const [collections, setCollections] = useState<CollectionSelectItem[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  // The skeleton shows only once the hook says so (after the show delay, then for
  // its minimum time); the real rows wait until it has gone.
  const loading = useDeferredLoading(isLoading);
  const showSkeleton = loading.visible;
  const busy = isLoading || loading.visible;
  const [hasError, setHasError] = useState(false);
  const [rootsListMeta, setRootsListMeta] = useState<ChildListMeta | null>(null);
  const [loadingMoreApps, setLoadingMoreApps] = useState(false);

  const viewer = useKnowledgeHubViewer();
  const setCollectionNamesCache = useChatStore((s) => s.setCollectionNamesCache);
  const setCollectionMetaCache = useChatStore((s) => s.setCollectionMetaCache);
  const { t } = useTranslation();
  const mainChatConnectorDefaultHint = useMainChatConnectorDefaultHint();

  // Page over only the roots this tab shows: a mixed first page can hold no collection at all.
  const origins = filterMode === 'collections' ? 'COLLECTION' : filterMode === 'connectors' ? 'CONNECTOR' : undefined;
  // Switching tabs refetches; a slower answer for the previous tab must not land in this one.
  const fetchGenRef = useRef(0);

  const fetchCollections = useCallback(async () => {
    const gen = ++fetchGenRef.current;
    const isStale = () => gen !== fetchGenRef.current;
    try {
      setIsLoading(true);
      setHasError(false);
      setRootsListMeta(null);
      setLoadingMoreApps(false);

      const restrict = Boolean(restrictToKbIds && restrictToKbIds.length > 0);

      if (restrict && restrictToKbIds) {
        const allow = new Set(restrictToKbIds);
        const seen = new Set<string>();
        /** Ids from `allow` seen in fetched pages — stop paging once all are found. */
        const foundAllowed = new Set<string>();
        const mergedItems: CollectionSelectItem[] = [];
        let cursor: string | null = null;
        const seenCursors = new Set<string>();
        let prevMeta: ChildListMeta | null = null;
        let hasMore = true;
        let pagesFetched = 0;
        while (hasMore && pagesFetched < MAX_ROOT_PAGES_RESTRICT_MODE) {
          pagesFetched += 1;
          const res = await ChatApi.listCollectionsForChat({ cursor, limit: ROOT_APPS_PAGE_LIMIT, origins, ...(viewer ? { viewer } : {}) });
          if (isStale()) return;
          const batch = transformToCollectionItems(res.knowledgeBases);
          for (const c of batch) {
            if (seen.has(c.id)) continue;
            seen.add(c.id);
            mergedItems.push(c);
            if (allow.has(c.id)) foundAllowed.add(c.id);
          }
          prevMeta = mergeRootsListMeta(res, res.knowledgeBases.length, prevMeta);
          hasMore = prevMeta.hasMore;
          cursor = prevMeta.nextCursor;
          if (foundAllowed.size >= allow.size) break;
          // A server echoing a cursor back instead of advancing would spin here.
          if (cursor) {
            if (seenCursors.has(cursor)) break;
            seenCursors.add(cursor);
          }
        }
        const items = mergedItems.filter((c) => allow.has(c.id));
        setCollections(items);
        setRootsListMeta(null);
        const nameMap: Record<string, string> = {};
        const metaMap: Record<string, { name: string; nodeType: string; connector: string }> = {};
        items.forEach((item) => {
          nameMap[item.id] = item.name;
          metaMap[item.id] = { name: item.name, nodeType: item.nodeType, connector: item.connector ?? '' };
        });
        setCollectionNamesCache(nameMap);
        setCollectionMetaCache(metaMap);
      } else {
        const res = await ChatApi.listCollectionsForChat({ limit: ROOT_APPS_PAGE_LIMIT, origins, ...(viewer ? { viewer } : {}) });
        if (isStale()) return;
        const items = transformToCollectionItems(res.knowledgeBases);
        setCollections(items);
        setRootsListMeta(mergeRootsListMeta(res, res.knowledgeBases.length, null));
        const nameMap: Record<string, string> = {};
        const metaMap: Record<string, { name: string; nodeType: string; connector: string }> = {};
        items.forEach((item) => {
          nameMap[item.id] = item.name;
          metaMap[item.id] = { name: item.name, nodeType: item.nodeType, connector: item.connector ?? '' };
        });
        setCollectionNamesCache(nameMap);
        setCollectionMetaCache(metaMap);
      }
    } catch (err) {
      if (isStale()) return;
      setHasError(true);
      console.error('Error fetching collections for chat:', err);
    } finally {
      if (!isStale()) setIsLoading(false);
    }
  }, [restrictToKbIds, origins, viewer, setCollectionNamesCache, setCollectionMetaCache]);

  const loadMoreApps = useCallback(async () => {
    if (!rootsListMeta?.hasMore || loadingMoreApps) return;
    setLoadingMoreApps(true);
    const gen = fetchGenRef.current;
    try {
      const res = await ChatApi.listCollectionsForChat({
        cursor: rootsListMeta.nextCursor,
        limit: ROOT_APPS_PAGE_LIMIT,
        origins,
        ...(viewer ? { viewer } : {}),
      });
      if (gen !== fetchGenRef.current) return;
      const newItems = transformToCollectionItems(res.knowledgeBases);
      setCollections((prev) => {
        const seen = new Set(prev.map((c) => c.id));
        const merged = [...prev];
        for (const c of newItems) {
          if (!seen.has(c.id)) {
            seen.add(c.id);
            merged.push(c);
          }
        }
        return merged;
      });
      setRootsListMeta((prev) => mergeRootsListMeta(res, res.knowledgeBases.length, prev));
      if (newItems.length > 0) {
        const nameMap: Record<string, string> = {};
        const metaMap: Record<string, { name: string; nodeType: string; connector: string }> = {};
        newItems.forEach((item) => {
          nameMap[item.id] = item.name;
          metaMap[item.id] = { name: item.name, nodeType: item.nodeType, connector: item.connector ?? '' };
        });
        setCollectionNamesCache(nameMap);
        setCollectionMetaCache(metaMap);
      }
    } catch (err) {
      if (gen !== fetchGenRef.current) return;
      setHasError(true);
      console.error('Error loading more hub apps for chat:', err);
    } finally {
      if (gen === fetchGenRef.current) setLoadingMoreApps(false);
    }
  }, [rootsListMeta, loadingMoreApps, origins, viewer, setCollectionNamesCache, setCollectionMetaCache]);

  useEffect(() => {
    fetchCollections();
  }, [fetchCollections]);

  // In 'collections' mode: the Collection/KB roots as one flat list.
  const trimmedQuery = searchQuery.trim();
  const queryTooShort = trimmedQuery.length > 0 && trimmedQuery.length < KB_MIN_SEARCH_QUERY_LENGTH;

  const flatKbItems = useMemo(() => {
    if (filterMode !== 'collections' || queryTooShort) return [];
    const query = trimmedQuery.toLowerCase();
    return collections
      .filter(isCollectionAppRow)
      .filter((row) => !query || row.name.toLowerCase().includes(query));
  }, [filterMode, collections, trimmedQuery, queryTooShort]);

  const groupedCollections = useMemo(() => {
    // In 'collections' mode we render flatKbItems instead of this grouped list
    if (filterMode === 'collections' || queryTooShort) return [];

    let filtered = trimmedQuery
      ? collections.filter((c) =>
          c.name.toLowerCase().includes(trimmedQuery.toLowerCase())
        )
      : collections;

    // 'connectors' mode: show only non-Collection connector app roots
    if (filterMode === 'connectors') {
      filtered = filtered.filter((c) => !isCollectionAppRow(c));
    }

    const groups = groupByTime(filtered, (c) => c.updatedAt);
    return getNonEmptyGroups(groups, (c) => c.updatedAt);
  }, [collections, trimmedQuery, filterMode, queryTooShort]);

  const showDefaultConnectorHint =
    mainChatConnectorDefaultHint &&
    !hasAnyFilter(selection) &&
    (filterMode === 'all' || filterMode === 'connectors');

  // Loaded roots match by name here; the rest of the roots and everything below them are searched on the server.
  const serverQuery = useDebouncedSearch(searchQuery.trim(), 300);
  const restricted = Boolean(restrictToKbIds && restrictToKbIds.length > 0);
  const searchScope = useMemo<KnowledgeSearchScope>(
    () =>
      restricted
        ? { roots: collections.map((c) => ({ id: c.id, nodeType: 'app' })) }
        : { origins: filterMode === 'connectors' ? 'CONNECTOR' : filterMode === 'collections' ? 'COLLECTION' : undefined },
    [restricted, collections, filterMode]
  );
  // Only the rows on screen: the server also finds names the match here misses ("q3 report" finds "Q3_Report").
  const listedRootIds = useMemo(
    () => new Set((filterMode === 'collections' ? flatKbItems : groupedCollections.flatMap(([, items]) => items)).map((c) => c.id)),
    [filterMode, flatKbItems, groupedCollections]
  );
  const matchingRootCount =
    filterMode === 'collections' ? flatKbItems.length : groupedCollections.reduce((n, [, items]) => n + items.length, 0);
  const emptyText = filterMode === 'connectors' ? t('chat.noConnectorsFound') : t('message.noCollections');
  // From the second character, also while the debounce runs, so "nothing found" does not flash first.
  const searchingServer = searchQuery.trim().length >= 2;
  const searchPlaceholder =
    filterMode === 'connectors'
      ? t('chat.agentResources.searchConnectors')
      : filterMode === 'collections'
        ? t('chat.agentResources.searchCollections')
        : t('chat.searchCollections');
  // The apps panel lists connected apps as one "Your apps" list, not by date.
  const appsList = appearance === 'apps-panel' && filterMode === 'connectors';
  const rootGroups: [string, CollectionSelectItem[]][] = appsList
    ? groupedCollections.length > 0
      ? [[t('chat.mentionYourApps'), groupedCollections.flatMap(([, items]) => items)]]
      : []
    : groupedCollections;

  return (
    <Flex
      direction="column"
      gap="2"
      style={{ flex: 1, minWidth: 0, width: '100%', overflow: 'hidden' }}
    >
      {/* In a row of its own: straight in this column, its flex: 1 would take a share of the list's height. */}
      <Flex style={{ flexShrink: 0 }}>
        <SearchField style={{ width: '100%' }} value={searchQuery} onChange={setSearchQuery} placeholder={searchPlaceholder} />
      </Flex>

      {queryTooShort && (
        <Text size="1" style={{ color: 'var(--text-tertiary)', padding: '0 var(--space-1)', flexShrink: 0 }}>
          {t('chat.nodeSearchTooShort', { defaultValue: 'Type at least 2 characters' })}
        </Text>
      )}

      {showDefaultConnectorHint && !queryTooShort && (
        <Text
          size="1"
          style={{
            color: 'var(--text-secondary)',
            padding: '0 var(--space-1)',
            flexShrink: 0,
          }}
        >
          {t('chat.connectorsDefaultScopeHint')}
        </Text>
      )}

      <Flex
        direction="column"
        gap="1"
        className="no-scrollbar"
        style={{
          flex: 1,
          minHeight: 0,
          minWidth: 0,
          width: '100%',
          overflowY: 'auto',
        }}
      >
        {showSkeleton && (
          <ListSkeleton
            variant="menu-row"
            // The root row's height and mark, so nothing moves when the rows arrive.
            rowHeight={40}
            glyphSize={16}
            appearDelayMs={0}
            exiting={loading.exiting}
            statusLabel={t('chat.loadingSources', { defaultValue: 'Loading sources…' })}
          />
        )}

        {hasError && !busy && (
          <Notice
            tone="danger"
            role="alert"
            action={
              <Button intent="secondary" size="sm" type="button" onClick={() => void fetchCollections()}>
                {t('common.retry')}
              </Button>
            }
          >
            {t('chat.failedToLoadCollections')}
          </Notice>
        )}

        {/* ── Collections mode: flat KB items, no parent container row ── */}
        {filterMode === 'collections' && !busy && !hasError && !queryTooShort && (
          flatKbItems.length === 0 ? (
            searchingServer ? null : (
            <Flex align="center" justify="center" style={{ padding: 'var(--space-4)' }}>
              <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                {searchQuery ? t('message.noCollections') : t('chat.noCollectionsAvailable')}
              </Text>
            </Flex>
            )
          ) : (
            <Flex direction="column" gap="1" style={{ width: '100%', minWidth: 0 }}>
              {flatKbItems.map((root) => (
                <KnowledgeTreeRoot
                  key={root.id}
                  node={toTreeRoot(root)}
                  filters={selection}
                  onSelectionChange={onSelectionChange}
                  appearance={appearance}
                />
              ))}
            </Flex>
          )
        )}

        {/* ── Normal mode (connectors / all): time-grouped root rows ── */}
        {filterMode !== 'collections' && !busy && !hasError && !queryTooShort && groupedCollections.length === 0 && !searchingServer && (
          <Flex align="center" justify="center" style={{ padding: 'var(--space-4)' }}>
            <Text size="2" style={{ color: 'var(--text-secondary)' }}>
              {searchQuery || collections.length > 0
                ? t(filterMode === 'connectors' ? 'chat.noConnectorsFound' : 'message.noCollections')
                : filterMode === 'connectors'
                  ? t('chat.noConnectorsYet', {
                      defaultValue: 'No connectors yet. Apps you connect in Connectors appear here.',
                    })
                  : t('chat.noCollectionsAvailable')}
            </Text>
          </Flex>
        )}

        {filterMode !== 'collections' &&
          !busy &&
          !hasError &&
          !queryTooShort &&
          rootGroups.map(([label, items]) => (
            <Flex key={label} direction="column" gap="1" style={{ width: '100%', minWidth: 0 }}>
              <Flex
                align="center"
                style={{
                  height: '28px',
                  paddingLeft: 'var(--space-1)',
                }}
              >
                <span
                  style={{
                    fontSize: 'var(--font-size-1)',
                    fontWeight: 400,
                    lineHeight: 'var(--line-height-1)',
                    letterSpacing: '0.04px',
                    color: 'var(--text-secondary)',
                  }}
                >
                  {label}
                </span>
              </Flex>

              {items.map((root) => (
                <KnowledgeTreeRoot
                  key={root.id}
                  node={toTreeRoot(root)}
                  filters={selection}
                  onSelectionChange={onSelectionChange}
                  appearance={appearance}
                />
              ))}
            </Flex>
          ))}

        {!busy && !hasError && serverQuery ? (
          <KnowledgeSearchResults
            query={serverQuery}
            scope={searchScope}
            excludeIds={listedRootIds}
            emptyText={matchingRootCount === 0 ? emptyText : null}
            filters={selection}
            onSelectionChange={onSelectionChange}
          />
        ) : null}

        {!busy && !hasError && !searchingServer && rootsListMeta?.hasMore && !restrictToKbIds?.length ? (
          <Flex
            align="center"
            style={{
              width: '100%',
              minWidth: 0,
              paddingTop: 'var(--space-2)',
              boxSizing: 'border-box',
            }}
          >
            <LoadMoreLink loading={loadingMoreApps} onClick={() => void loadMoreApps()} />
          </Flex>
        ) : null}
      </Flex>
    </Flex>
  );
}
