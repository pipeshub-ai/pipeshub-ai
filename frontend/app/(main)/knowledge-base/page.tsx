'use client';

import { recordStep } from '@/app/(main)/components/getting-started/store';
import type { KbPreviewOptions } from './utils/kb-table-item-actions';
import React, { useEffect, useCallback, useState, useMemo, useRef, Suspense, useReducer } from 'react';
import { useTranslation } from 'react-i18next';
import { useSearchParams, useRouter } from 'next/navigation';
import { Box, Flex, Text } from '@radix-ui/themes';
import { ServiceGate } from '@/app/components/ui/service-gate';
import {
  // Legacy components (for collections mode)
  KbDataTable,
  MoveFolderSidebar,
  CreateFolderDialog,
  UploadDataSidebar,
  readDroppedItems,
  ReplaceFileDialog,
  // KB components (mode-aware)
  Header,
  FilterBar,
  SearchBar,
  BulkDeleteConfirmationDialog,
  DeleteConfirmationDialog,
  FolderDetailsSidebar,
  ReindexScopeDialog,
  ReindexBlockedDialog,
  ChatWidgetWrapper,
} from './components';
import type { MentionNode } from '@/chat/utils/node-mentions';
import { CollectionStatsPanel } from './components/collection-stats-panel';
import { ConnectorSyncStatus } from './components/connector-sync-status';
import type { UploadFileItem } from './components';
import { SelectionActionBar, useKbUploadExtras, useListingExtraKeys, normalizeListingExtras, interpretExtraListing } from '@/config';
import { extrasKey, pickExtras, usableExtraKeys } from './listing-extras';
import { useUploadStore, generateUploadId, dropRefusedUpload } from '@/lib/store/upload-store';
import { SETUP_REQUIRED, missingSetupOf } from '@/lib/api/setup-required';
import { checkUploadReady, refusedPictures } from '@/lib/api/upload-readiness';
import { notifyUploadFailures } from '@/lib/utils/upload-failure-feedback';
import { i18n } from '@/lib/i18n';
import { useUploadLimits } from '@/lib/hooks/use-upload-limits';
import { FileRejectionReason, parseFileRejectionReason } from '@/lib/constants/file-rejection-reason';
import { KnowledgeBaseApi, KnowledgeHubApi, type FileMetadata } from './api';
import { folderDepthOf, uploadPathOf } from './utils/folder-depth';
import { uploadStreamErrorMessage } from './utils/upload-stream-error';
import { collectionStatsTargetOf } from './utils/collection-stats-target';
import { useKnowledgeBaseStore, DEFAULT_PAGE_SIZE } from './store';
import { useExactTotal, withTotal } from './hooks/use-exact-total';
import { hasIndexingInFlight, preparingKey, usePreparingRetry } from './hooks/use-preparing-retry';
import { useOpenCollectionInList } from './hooks/use-open-collection-in-list';
import type {
  KnowledgeBaseItem,
  FolderTreeNode,
  NodeType,
  EnhancedFolderTreeNode,
  PageViewMode,
  AllRecordItem,
  KnowledgeHubApiResponse,
  KnowledgeHubQueryParams,
  KnowledgeHubNode,
  RecordDetailsResponse,
  Breadcrumb,
  AllRecordsFilter,
} from './types';
import {
  effectiveHasChildrenAfterSidebarExpand,
  mergeChildrenIntoSections,
  buildConnectorAppSidebarTree,
  treeHasNodeWithId,
} from './utils/tree-builder';
import {
  getSourceDisplay,
  buildKbLookup,
  applyClientSideFilters,
  isKbCollectionsHubApp,
} from './utils/all-records-transformer';
import { buildFilterParams, buildAllRecordsFilterParams, hasKnowledgeHubFlatteningFilters, toTablePagination, withCollectionsInFront } from './utils';
import { ShareSidebar } from '@/app/components/share';
import type { SharedAvatarMember } from '@/app/components/share';
import { createKBShareAdapter } from './share-adapter';
import { PublicationsPanel } from './publications/publications-panel';
import { canPublishCollection } from './publications/api';
import {
  useFeatureFlagsStore,
  selectKnowledgePublicationsEnabled,
} from '@/lib/store/feature-flags-store';
import { useUserStore, selectIsAdmin } from '@/lib/store/user-store';
import {
  serializeCollectionsParams,
  serializeAllRecordsParams,
  parseCollectionsParams,
  parseAllRecordsParams,
  buildFilterUrl,
  buildNavUrl as buildNavUrlFn,
  parseOverviewCount,
  listsFewerThanOverview,
} from './url-params';
import { getIsAllRecordsMode, buildNavUrl as buildCleanNavUrl, pushKbUrl, replaceKbUrl } from './utils/nav';
import { FOLDER_REINDEX_DEPTH, REINDEX_SELF_DEPTH, SIDEBAR_PAGINATION_PAGE_SIZE } from './constants';
import { UPLOAD_BATCH_CONFIG } from './constants/upload-batch.constants';
import { createSizeBatches } from './utils/batch-files';
import { canDeleteKbTableItem, needsCollectionContext, type KbTableItem } from './utils/kb-table-item-actions';
import { sidebarNodeChildrenMetaFromResponse } from './utils/sidebar-child-pagination-meta';
import { refreshKbTree } from './utils/refresh-kb-tree';
import { collectionNameError, folderNameError, NameRefusedError, renameFailureText } from './utils/name-rules';
import {
  loadRootAppListFirstPage,
  restoreOpenFoldersInSidebar,
  showCollectionsInSidebar,
} from './utils/root-app-list';
import { openFolderChildren, seedChildrenFromListing, storeChildrenList } from './utils/folder-children';
import { kbSessionToken } from './utils/kb-session';
import { onSessionEnd } from '@/lib/api/session-cache';
import { openRecordContent, type Pending, type RecordLease, type Variant, type Grant } from '@/lib/record-content';
import { openPreviewRange } from '@/lib/record-content/open-preview-range';
import type { RecordRangeSource } from '@/lib/record-content/pdf-range-transport';
// Registers the sign-out reset for the knowledge base's cached state.
import './utils/sidebar-session';
import {
  getPrimaryReindexMenuLabelKey,
  getReindexLoadingTitle,
  getReindexNodeFromHubItem,
  getReindexSuccessTitle,
  needsReindexScopeModal,
  requiresForceReindexConfirmation,
  supportsBulkReindex,
  isKbCollectionNode,
  isRecordReindexBlocked,
} from './utils/reindex-label';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import type { ReindexMenuLabelKey } from './utils/reindex-label';
import { fetchAppDirectChildren } from './utils/fetch-app-direct-children';
import {
  resolveHubNodeNotFoundNavigation,
  resolvePostDeleteNavigation,
} from './utils/post-delete-navigation';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { FilePreviewSidebar, FilePreviewFullscreen } from '@/app/components/file-preview';
import {
  acquireRecordForPreview,
  isDocxFile,
  resolvePreviewMimeAfterStream,
} from '@/app/components/file-preview/utils';
import { useDebouncedSearch } from './hooks/use-debounced-search';
import { toPendingChatNode, useTickedRows } from './hooks/use-ticked-rows';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';
import { MAX_SELECTED_NODES } from '@/chat/utils/tree-selection';
import { chatContentColumnStyle } from '@/chat/constants';
import { ErrorType, getUserFacingErrorMessage, isProcessedError, isRequestCancelledError, parseRetryAfter } from '@/lib/api/api-error';
import { isRejectedCursorError } from './utils/cursor-recovery';
import { useUserPermission } from '@/config';
import { useLingeringValue } from '@/lib/hooks/use-lingering-value';
import { safeRecordUrl } from '@/lib/utils/safe-record-url';

/** Empty pages in a row that All Records goes on from before it shows the empty state (a page the server stopped scanning early has no rows and a cursor to go on with). */
const MAX_EMPTY_ALL_RECORDS_PAGES = 20;

// Outlives a remount. The abort ref does not, so an older request's finally
// would otherwise clear the loading flag a newer fetch just set.
let allRecordsFetchGeneration = 0;
let collectionsFetchGeneration = 0;

// An app's or record group's subType is its connector name, which picks the chip icon;
// a record's subType is its record type.
function connectorOfCurrentNode(node: { nodeType: string; subType?: string }): string {
  return node.nodeType === 'app' || node.nodeType === 'recordGroup' ? (node.subType ?? '') : '';
}

function KnowledgeBasePageContent() {
  const { t } = useTranslation();
  const router = useRouter();
  const searchParams = useSearchParams();
  // Read once: the URL sync rewrites the address from the filters and drops it.
  const [overviewCount] = useState(() => parseOverviewCount(searchParams));
  // What the All Records listing on the store answered; a listing left there before this page opened answered nothing here.
  const [allRecordsAnswered, setAllRecordsAnswered] = useState<{ filter: AllRecordsFilter; searchQuery: string } | null>(null);
  const canCreateCollection = useUserPermission('createCollection');
  const canEditCollection = useUserPermission('editCollection');
  const canDeleteCollection = useUserPermission('deleteCollection');
  const canShareCollection = useUserPermission('shareCollection');

  // View mode detection from query params
  const isAllRecordsMode = getIsAllRecordsMode(searchParams);
  const pageViewMode: PageViewMode = isAllRecordsMode ? 'all-records' : 'collections';

  const kbId = searchParams.get('kbId');
  const folderId = searchParams.get('folderId');
  const nodeId = searchParams.get('nodeId');

  /** Suppress global Not Found toast for fetches racing a post-delete URL update */
  const pendingSilentNotFoundNodeIdsRef = useRef(new Set<string>());

  const {
    // Collections mode state
    currentFolderId: storeFolderId,
    setCurrentFolderId,
    expandFolderExclusive,
    categorizedNodes,
    addNodes,
    setCategorizedNodes,
    clearNodeCacheEntries,
    purgeDeletedIdsFromSidebarChildrenCaches,
    tableData,
    isLoadingTableData,
    tableDataError,
    selectedNode,
    setTableData,
    setIsLoadingTableData,
    setTableDataError,
    setSelectedNode,
    setCollectionsPagination,
    setCollectionsCursor,
    setCollectionsLimit,
    collectionsPagination,
    clearTableData,
    // All Records mode state
    appNodes,
    appChildrenCache,
    allRecordsSidebarSelection,
    allRecordsSearchQuery,
    allRecordsPagination,
    allRecordsTableData,
    isLoadingAllRecordsTable,
    allRecordsTableError,
    searchQuery,
    setSearchQuery,
    setAllRecordsSearchQuery,
    setAppNodes,
    setAppRootListPagination,
    setAllRecordsTableData,
    syncAllRecordsPaginationMeta,
    setIsLoadingAllRecordsTable,
    setAllRecordsTableError,
    setLoadingFlatCollections,
    setAllRecordsLimit,
    // Refresh state
    isRefreshing,
    setIsRefreshing,
    // Selection state
    selectedItems,
    selectedRecords,
    clearSelection,
    clearRecordSelection,
    // Bulk actions
    bulkReindexSelected,
    bulkDeleteSelected,
    // View mode
    setCurrentViewMode,
    // Sidebar → Page action bridge
    pendingSidebarAction,
    clearPendingSidebarAction,
  } = useKnowledgeBaseStore();

  // Extract filter and sort separately to create stable references
  const rawFilter = useKnowledgeBaseStore((state) => state.filter);
  const rawSort = useKnowledgeBaseStore((state) => state.sort);
  const isLoadingFlatCollections = useKnowledgeBaseStore((state) => state.isLoadingFlatCollections);
  const loadingAppIds = useKnowledgeBaseStore((state) => state.loadingAppIds);

  // Memoize filter and sort to prevent unnecessary re-renders and infinite loops
  // Only recreate when actual property values change, not on every render
  const filter = useMemo(() => rawFilter, [
    rawFilter.recordTypes?.join(','),
    rawFilter.indexingStatus?.join(','),
    rawFilter.origins?.join(','),
    rawFilter.connectorIds?.join(','),
    rawFilter.authorIds?.join(','),
    rawFilter.modifierIds?.join(','),
    extrasKey(rawFilter.extra),
    rawFilter.sizeRange,
    rawFilter.createdAfter,
    rawFilter.createdBefore,
    rawFilter.updatedAfter,
    rawFilter.updatedBefore,
    rawFilter.searchQuery,
  ]);

  const sort = useMemo(() => rawSort, [
    rawSort.field,
    rawSort.order,
  ]);

  // Extract All Records filter and sort separately to create stable references
  const rawAllRecordsFilter = useKnowledgeBaseStore((state) => state.allRecordsFilter);
  const rawAllRecordsSort = useKnowledgeBaseStore((state) => state.allRecordsSort);

  // Stabilize allRecordsFilter - same pattern as collections filter above
  const allRecordsFilter = useMemo(() => rawAllRecordsFilter, [
    rawAllRecordsFilter.nodeTypes?.join(','),
    rawAllRecordsFilter.recordTypes?.join(','),
    rawAllRecordsFilter.indexingStatus?.join(','),
    rawAllRecordsFilter.origins?.join(','),
    rawAllRecordsFilter.connectorIds?.join(','),
    rawAllRecordsFilter.authorIds?.join(','),
    rawAllRecordsFilter.modifierIds?.join(','),
    extrasKey(rawAllRecordsFilter.extra),
    rawAllRecordsFilter.sizeRange,
    rawAllRecordsFilter.createdAfter,
    rawAllRecordsFilter.createdBefore,
    rawAllRecordsFilter.updatedAfter,
    rawAllRecordsFilter.updatedBefore,
    rawAllRecordsFilter.searchQuery,
  ]);

  const allRecordsSort = useMemo(() => rawAllRecordsSort, [
    rawAllRecordsSort.field,
    rawAllRecordsSort.order,
  ]);

  /**
   * Single source of truth for the current Knowledge Base (collection) ID.
   *
   * Prefer matching the breadcrumb trail to KB roots in categorizedNodes (same
   * rule as sidebar auto-expand) so we are not tied to breadcrumbs[1] shape.
   * Fall back to breadcrumbs[1] then URL kbId for backward compatibility.
   */
  const selectedKbId = useMemo(() => {
    const currentTableData = isAllRecordsMode ? allRecordsTableData : tableData;
    const crumbs = currentTableData?.breadcrumbs;
    if (crumbs?.length) {
      // Not loaded on a phone until the sidebar was opened once.
      const allRootNodes = [
        ...(categorizedNodes?.shared ?? []),
        ...(categorizedNodes?.private ?? []),
      ];
      const kbBreadcrumb = crumbs.find(
        (b) => allRootNodes.some((n) => n.id === b.id) || b.nodeType === 'kb'
      );
      if (kbBreadcrumb) return kbBreadcrumb.id;
      // In Collections the trail starts at the collection itself.
      if (!isAllRecordsMode && crumbs[0].nodeType === 'app') return crumbs[0].id;
    }
    return crumbs?.[1]?.id || kbId;
  }, [isAllRecordsMode, allRecordsTableData, tableData, kbId, categorizedNodes]);

  // Folder levels that can still be added under the open node. The limit comes
  // from the server; Infinity where it does not apply or is not known yet.
  const maxFolderDepth = isAllRecordsMode ? undefined : tableData?.maxFolderDepth;
  const remainingFolderLevels =
    maxFolderDepth == null
      ? Infinity
      : Math.max(maxFolderDepth - folderDepthOf(tableData?.breadcrumbs, selectedKbId), 0);
  const canAddFolderHere = remainingFolderLevels > 0;
  // At the root this creates a collection; inside one it creates a folder, which is an edit of that collection.
  const canCreateHere = tableData?.currentNode ? canEditCollection : canCreateCollection;

  // Get table items directly from API response (no client-side filtering)
  const tableItems = useMemo(() => {
    return isAllRecordsMode
      ? allRecordsTableData?.items ?? []
      : tableData?.items ?? [];
  }, [isAllRecordsMode, allRecordsTableData?.items, tableData?.items]);

  const collectionRootNodes = useMemo(
    () => [
      ...(categorizedNodes?.shared ?? []),
      ...(categorizedNodes?.private ?? []),
    ],
    [categorizedNodes]
  );
  const hasCollections = collectionRootNodes.length > 0;
  // The collections list could not be read: said as an error with a way to retry, never as "no collections".
  // An open collection, or a list read since by a refresh, stands on its own.
  const [collectionsListFailed, setCollectionsListFailed] = useState(false);
  const showCollectionsListError =
    collectionsListFailed && !isAllRecordsMode && !hasCollections && !isLoadingFlatCollections && !tableData && !tableDataError;
  const kbApp = useMemo(() => appNodes.find((node) => isKbCollectionsHubApp(node)) ?? null, [appNodes]);

  /**
   * Initial collections load defers table fetch until the sidebar tree can run.
   * Must NOT flip on every categorizedNodes refresh (e.g. after delete) or we refetch
   * with stale searchParams while the URL still points at a removed node → 404 loops.
   */
  const collectionsNavigationReady = useMemo(() => {
    if (isAllRecordsMode) return true;
    const isKbAppLoading = kbApp ? loadingAppIds.has(kbApp.id) : false;
    return !(categorizedNodes === null && (isLoadingFlatCollections || isKbAppLoading));
  }, [isAllRecordsMode, kbApp, categorizedNodes, isLoadingFlatCollections, loadingAppIds]);

  useOpenCollectionInList(tableData?.breadcrumbs, !isAllRecordsMode && !!nodeId);

  // Search bar state
  const [isSearchOpen, setIsSearchOpen] = useState(false);

  // Debounced search queries (300ms delay)
  const debouncedSearchQuery = useDebouncedSearch(searchQuery, 300);
  const debouncedAllRecordsSearchQuery = useDebouncedSearch(allRecordsSearchQuery, 300);

  // ========================================
  // URL ↔ Store Sync for Filters, Sort, Pagination, Search
  // ========================================

  const lastHydratedUrl = useRef('');

  // The extra listing parameters in use. While that is unknown (an edition's flags still loading) a link keeps its
  // parameters and the listing waits; once known, parameters that are not in use leave the filter and so the URL.
  const { keys: extraKeys, known: extraKeysKnown, unreadable: extraUnreadable } = useListingExtraKeys();
  const extraKeysKey = extraKeys.join(',');
  const extraKeysKnownRef = useRef(extraKeysKnown);
  extraKeysKnownRef.current = extraKeysKnown;
  const extraUnreadableRef = useRef(!!extraUnreadable);
  extraUnreadableRef.current = !!extraUnreadable;
  const extraKeysRef = useRef(extraKeys);
  extraKeysRef.current = extraKeys;

  // The names an extra may have right now. While it is not known which are in use, every well-formed name the link (or the filter) carries is kept as it is: dropping one
  // here would lose it from the filter and the link before the answer comes. Once known, only the registered names stand.
  const namesInUse = (carried: Iterable<string>): readonly string[] =>
    extraKeysKnownRef.current ? extraKeysRef.current : [...new Set([...extraKeysRef.current, ...usableExtraKeys([...carried])])];

  // Whether the link was last read while it was unknown which extras are in use: it is read again once known.
  const hydratedBeforeKnown = useRef(false);

  const hydrateFromUrl = () => {
    const currentUrl = searchParams.toString();

    // Skip if we already processed this exact URL (prevents echo from the write-effect below)
    if (currentUrl === lastHydratedUrl.current) return;

    // On initial mount, Next.js may have empty searchParams while location has the real query
    const locationSearch = typeof window !== 'undefined' ? window.location.search.replace(/^\?/, '') : '';
    if (!currentUrl && locationSearch.length > 0) return;

    lastHydratedUrl.current = currentUrl;

    const store = useKnowledgeBaseStore.getState();
    const allRecords = getIsAllRecordsMode(searchParams);
    hydratedBeforeKnown.current = allRecords && !extraKeysKnownRef.current;

    if (allRecords) {
      const parsed = parseAllRecordsParams(searchParams, namesInUse(searchParams.keys()));
      if (parsed.filter.extra) {
        // The edition's rules for the values wait for the names to be known too.
        const normal = extraKeysKnownRef.current ? normalizeListingExtras(parsed.filter.extra) : parsed.filter.extra;
        if (normal) parsed.filter.extra = normal;
        else delete parsed.filter.extra;
      }
      store.hydrateAllRecordsFilter(parsed.filter);
      store.setAllRecordsSort(parsed.sort);
      store.setAllRecordsLimit(parsed.limit);
      store.setAllRecordsSearchQuery(parsed.searchQuery);
      // Last: the setters above each clear the cursor, so hydrating it first
      // would be undone by them.
      store.setAllRecordsCursor(parsed.cursor);
      setIsSearchOpen(!!parsed.searchQuery);
    } else {
      const parsed = parseCollectionsParams(searchParams);
      store.hydrateFilter(parsed.filter);
      store.setSort(parsed.sort);
      store.setCollectionsLimit(parsed.limit);
      store.setSearchQuery(parsed.searchQuery);
      store.setCollectionsCursor(parsed.cursor);
      setIsSearchOpen(!!parsed.searchQuery);
    }
  };

  // Once it is known which extras are in use, only the extras are read from the link again: the search and the rest of the filter may have changed in the
  // store since (the link follows them after a delay), and reading those from the older link would undo them.
  const rehydrateExtrasFromUrl = () => {
    hydratedBeforeKnown.current = false;
    if (!getIsAllRecordsMode(searchParams)) return;
    const store = useKnowledgeBaseStore.getState();
    const extra = normalizeListingExtras(parseAllRecordsParams(searchParams, extraKeysRef.current).filter.extra);
    // Nothing the link carries is in use (or the edition's rules took it all): the filter keeps what the reader has set since.
    if (extrasKey(extra) === extrasKey(store.allRecordsFilter.extra)) return;
    store.hydrateAllRecordsFilter({ ...store.allRecordsFilter, extra: extra ?? undefined });
  };

  // Read URL → Store: Always apply URL params to store when URL changes
  useEffect(() => {
    hydrateFromUrl();
  }, [searchParams]);

  // The link was read before it was known which extras are in use: read it again now, even though the URL itself has not changed.
  useEffect(() => {
    if (extraKeysKnown && hydratedBeforeKnown.current) rehydrateExtrasFromUrl();
  }, [extraKeysKnown, extraKeysKey]);

  // Parameters that turned out not to be in use leave the filter, and the URL follows.
  useEffect(() => {
    // Only an answer that says they are not in use removes them: a failed read is never `known`, so it never deletes a link.
    if (!extraKeysKnown) return;
    const current = useKnowledgeBaseStore.getState().allRecordsFilter;
    if (extrasKey(current.extra) === extrasKey(pickExtras(current.extra, extraKeys))) return;
    const { extra: _dropped, ...rest } = current;
    const kept = pickExtras(current.extra, extraKeys);
    useKnowledgeBaseStore.getState().hydrateAllRecordsFilter(kept ? { ...rest, extra: kept } : rest);
  }, [extraKeysKnown, extraKeysKey]);

  // Write Store → URL: Sync filter/sort/pagination changes to URL
  useEffect(() => {
    const store = useKnowledgeBaseStore.getState();
    const allRecords = getIsAllRecordsMode(searchParams);

    // Build URL from current store state
    const baseParams: Record<string, string> = {};
    if (allRecords) baseParams.view = 'all-records';
    const nodeType = searchParams.get('nodeType');
    const nodeId = searchParams.get('nodeId');
    if (nodeType) baseParams.nodeType = nodeType;
    if (nodeId) baseParams.nodeId = nodeId;

    const filterParams = allRecords
      ? serializeAllRecordsParams(
          store.allRecordsFilter,
          store.allRecordsSort,
          { cursor: store.allRecordsPagination.cursor, limit: store.allRecordsPagination.limit },
          debouncedAllRecordsSearchQuery,
          namesInUse(Object.keys(store.allRecordsFilter.extra ?? {}))
        )
      : serializeCollectionsParams(
          store.filter,
          store.sort,
          { cursor: store.collectionsPagination.cursor, limit: store.collectionsPagination.limit },
          debouncedSearchQuery
        );

    const newUrl = buildFilterUrl(baseParams, filterParams);
    const currentUrl = `/knowledge-base${searchParams.toString() ? `?${searchParams.toString()}` : ''}`;

    // Only replace if URL actually changed (prevents infinite loops)
    if (newUrl !== currentUrl) {
      // Update the hydration ref so the read-effect skips this URL (it came from us, not navigation)
      lastHydratedUrl.current = new URL(newUrl, 'http://x').searchParams.toString();
      replaceKbUrl(newUrl);
    }
  }, [
    filter, sort, collectionsPagination.cursor, collectionsPagination.limit, debouncedSearchQuery,
    allRecordsFilter, allRecordsSort, allRecordsPagination.cursor, allRecordsPagination.limit, debouncedAllRecordsSearchQuery,
    isAllRecordsMode,
    searchParams,
    extraKeysKey,
    extraKeysKnown,
  ]);

  // Check if any filters are active (for empty state messaging)
  const hasActiveFilters = useMemo(() => {
    if (isAllRecordsMode) {
      return !!(
        allRecordsFilter.recordTypes?.length ||
        allRecordsFilter.indexingStatus?.length ||
        allRecordsFilter.sizeRange ||
        allRecordsFilter.createdAfter ||
        allRecordsFilter.createdBefore ||
        allRecordsFilter.updatedAfter ||
        allRecordsFilter.updatedBefore ||
        allRecordsFilter.origins?.length ||
        allRecordsFilter.connectorIds?.length ||
        allRecordsFilter.authorIds?.length ||
        allRecordsFilter.modifierIds?.length ||
        extrasKey(allRecordsFilter.extra)
      );
    }
    return !!(
      filter.recordTypes?.length ||
      filter.indexingStatus?.length ||
      filter.sizeRange ||
      filter.createdAfter ||
      filter.createdBefore ||
      filter.updatedAfter ||
      filter.updatedBefore ||
      filter.origins?.length ||
      filter.connectorIds?.length ||
      filter.authorIds?.length ||
      filter.modifierIds?.length ||
      extrasKey(filter.extra)
    );
  }, [isAllRecordsMode, allRecordsFilter, filter]);

  // Check if search query is active
  const hasSearchQuery = useMemo(() => {
    const currentSearchQuery = isAllRecordsMode ? debouncedAllRecordsSearchQuery : debouncedSearchQuery;
    return !!(currentSearchQuery && currentSearchQuery.trim().length > 0);
  }, [isAllRecordsMode, debouncedAllRecordsSearchQuery, debouncedSearchQuery]);

  // Move folder sidebar state
  const [isMoveDialogOpen, setIsMoveDialogOpen] = useState(false);
  const [itemToMove, setItemToMove] = useState<KnowledgeBaseItem | null>(null);
  const [isMoving, setIsMoving] = useState(false);
  const [moveDialogLoadingIds, setMoveDialogLoadingIds] = useState<Set<string>>(new Set());

  // Create folder dialog state
  const [isCreateFolderDialogOpen, setIsCreateFolderDialogOpen] = useState(false);
  const [isCreatingFolder, setIsCreatingFolder] = useState(false);
  const [createFolderContext, setCreateFolderContext] = useState<{
    type: 'collection' | 'subfolder';
    kbId?: string;
    parentId?: string;
    parentName?: string;
  } | null>(null);

  // Upload sidebar state
  const [isUploadSidebarOpen, setIsUploadSidebarOpen] = useState(false);
  const [droppedItems, setDroppedItems] = useState<UploadFileItem[]>();
  const [isUploading, setIsUploading] = useState(false);

  // Replace file dialog state
  const [isReplaceDialogOpen, setIsReplaceDialogOpen] = useState(false);
  const [itemToReplace, setItemToReplace] = useState<KnowledgeHubNode | null>(null);
  const [isReplacing, setIsReplacing] = useState(false);

  // Single delete confirmation dialog state (sidebar)
  const [isDeleteDialogOpen, setIsDeleteDialogOpen] = useState(false);
  const [itemToDelete, setItemToDelete] = useState<{ id: string; name: string; nodeType?: NodeType; rootKbId?: string } | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);

  // Reindex scope dialog (indexable parent records with children)
  const [reindexScopePending, setReindexScopePending] = useState<{
    item: KnowledgeHubNode | AllRecordItem;
    primaryLabelKey: ReindexMenuLabelKey;
  } | null>(null);
  const [forceReindexPending, setForceReindexPending] = useState<{
    item: KnowledgeHubNode | AllRecordItem;
    statusFilters?: string[];
  } | null>(null);
  const [isReindexSubmitting, setIsReindexSubmitting] = useState(false);
  const [isReindexBlockedOpen, setIsReindexBlockedOpen] = useState(false);
  const [blockedReindexConnector, setBlockedReindexConnector] = useState<string>();
  const [blockedReindexNodeType, setBlockedReindexNodeType] = useState<string>();

  // Bulk delete confirmation dialog state
  const [isBulkDeleteDialogOpen, setIsBulkDeleteDialogOpen] = useState(false);
  const [isBulkDeleting, setIsBulkDeleting] = useState(false);

  // Folder details sidebar state
  const [isFolderDetailsOpen, setIsFolderDetailsOpen] = useState(false);
  // The item whose Details was picked in a row menu; null shows the folder being viewed
  const [detailsNode, setDetailsNode] = useState<KnowledgeHubNode | null>(null);

  // File preview state
  const [previewFile, setPreviewFile] = useState<{
    id: string;
    name: string;
    url: string;
    /** Raw Blob — populated for DOCX so `DocxRenderer` can skip the blob-URL round-trip. */
    blob?: Blob;
    /** A large PDF read by byte ranges (the pages shown); `url` is empty. Sidebar and fullscreen share it. */
    rangeSource?: RecordRangeSource;
    type: string;
    size?: number;
    isLoading?: boolean;
    error?: string;
    recordDetails?: RecordDetailsResponse;
    webUrl?: string;
    previewRenderable?: boolean;
    connector?: string;
  } | null>(null);
  const [previewMode, setPreviewMode] = useState<'sidebar' | 'fullscreen'>('sidebar');
  const [previewTabRequest, setPreviewTabRequest] = useState<{ tab: 'preview' | 'file-details'; n: number }>({ tab: 'preview', n: 0 });

  // Upload store actions
  const { addItems: addUploadItems, startUpload, completeUpload, failUpload } = useUploadStore();
  const { maxFileSizeBytes, maxFileSizeMB } = useUploadLimits();

  /**
   * The cursor we last fetched for, so a filter/sort reset (cursor → null) does
   * not also trigger the pagination effect when the cursor actually changes.
   */
  const prevAllRecordsCursorRef = useRef(allRecordsPagination.cursor);

  // Sync current folder from URL params (Collections mode only).
  // In All Records mode the active node is tracked via nodeId + auto-expansion
  // in the sidebar slot. Skipping here prevents setCurrentFolderId(null) from
  // racing with and overwriting the sidebar slot's setCurrentFolderId(nodeId).
  useEffect(() => {
    if (isAllRecordsMode) return;
    if (searchParams.get('nodeId')) return;
    setCurrentFolderId(folderId);
  }, [folderId, isAllRecordsMode, setCurrentFolderId, searchParams]);

  const fetchAppNodesCollections = useCallback(async () => {
    try {
      setCollectionsListFailed(false);
      setLoadingFlatCollections(true);
      await loadRootAppListFirstPage();
    } catch (error) {
      console.error('Error fetching KB app nodes:', error);
      toastApiFailure(error, i18n.t('kb.toasts.collectionsLoadError'), i18n.t('kb.toasts.collectionsLoadErrorDescription'));
      setAppNodes([]);
      setAppRootListPagination(null);
      setCollectionsListFailed(true);
    } finally {
      setLoadingFlatCollections(false);
    }
  }, [setAppNodes, setAppRootListPagination, setLoadingFlatCollections]);

  useEffect(() => {
    async function fetchAppNodesAllRecords() {
      try {
        setLoadingFlatCollections(true);
        await loadRootAppListFirstPage();
      } catch (error) {
        console.error('Error fetching app nodes:', error);
        toastApiFailure(error, i18n.t('kb.toasts.sidebarLoadError'), i18n.t('kb.toasts.sidebarLoadErrorDescription'));
      } finally {
        setLoadingFlatCollections(false);
      }
    }

    if (isAllRecordsMode) {
      void fetchAppNodesAllRecords();
    } else {
      void fetchAppNodesCollections();
    }
  }, [isAllRecordsMode, fetchAppNodesCollections, setLoadingFlatCollections]);

  // Collections mode: use KB apps themselves as the collections in the sidebar tree.
  // Each KB is now a standalone root-level app (no hub/children model).
  useEffect(() => {
    if (appNodes.length === 0 || isAllRecordsMode) return;

    const kbApps = appNodes.filter((n) => isKbCollectionsHubApp(n));
    if (kbApps.length > 0) {
      showCollectionsInSidebar(kbApps);
    }
  }, [appNodes, isAllRecordsMode]);

  // Superseded table fetches are aborted so a slower earlier response cannot
  // overwrite the latest one, or clear its loading flag.
  const allRecordsFetchRef = useRef<AbortController | null>(null);
  // Which listing (node, filters, page) each view's rows are: a refresh of it that fails keeps them, after the API client's toast.
  const shownAllRecordsRef = useRef('');
  const shownTableRef = useRef('');
  const [allRecordsRefused, setAllRecordsRefused] = useState(false);
  const [collectionRefused, setCollectionRefused] = useState(false);
  // A busy answer (503) is retried by itself, a few times, after the seconds the server asked for.
  const allRecordsBusyTimer = useRef<ReturnType<typeof setInterval> | null>(null);
  const allRecordsBusyTries = useRef(0);
  const allRecordsEmptyHops = useRef(0);
  const fetchAllRecordsTableDataRef = useRef<((nodeType?: string, nodeId?: string, page?: number, busyRetry?: boolean, retryOf?: number | null) => Promise<void>) | null>(null);
  // A source still being prepared answers an empty page that says so: it is asked again by itself until its rows can be listed.
  // One timer, for the listing on screen: leaving it (another node, the other view) cancels the retry.
  const { settle: settlePreparing, isCurrent: isPreparingCurrent } = usePreparingRetry(
    preparingKey(isAllRecordsMode, searchParams.get('nodeType'), searchParams.get('nodeId'))
  );
  const fetchTableDataRef = useRef<((nodeType: string, nodeId: string, retryOf?: number | null, statusOnly?: boolean) => Promise<void>) | null>(null);
  const collectionsFetchRef = useRef<AbortController | null>(null);
  const exactTotal = useExactTotal();

  useEffect(() => {
    return () => {
      if (allRecordsBusyTimer.current) clearInterval(allRecordsBusyTimer.current);
      allRecordsFetchRef.current?.abort();
      collectionsFetchRef.current?.abort();
    };
  }, []);

  // All Records mode: Fetch table data (reusable callback)
  const fetchAllRecordsTableData = useCallback(async (nodeType?: string, nodeId?: string, page?: number, busyRetry = false, retryOf: number | null = null) => {
    // A link with extra parameters waits until it is known they are in use: asking early could be refused.
    if (!extraKeysKnownRef.current && extrasKey(useKnowledgeBaseStore.getState().allRecordsFilter.extra)) {
      // Unreadable for good: say so instead of waiting for ever; the listing goes out once it can be read.
      if (extraUnreadableRef.current) {
        allRecordsFetchRef.current?.abort();
        setAllRecordsRefused(true);
        setAllRecordsTableError(t('kb.filtersUnread'));
        setIsLoadingAllRecordsTable(false);
      }
      // The request that is held is the one that counts: one still out for the earlier filter is ended, so its rows or its error are never read against this one.
      allRecordsFetchRef.current?.abort();
      allRecordsFetchGeneration += 1;
      return;
    }
    // A retry of a source being prepared carries the generation of the answer that scheduled it: once a newer All Records request has started (a search,
    // a filter, a page, a refresh), that one stands, and the retry is not sent.
    if (retryOf !== null && retryOf !== allRecordsFetchGeneration) return;
    allRecordsFetchRef.current?.abort();
    // Each request the user makes gets its own retries; only the timer's retries share them.
    if (!busyRetry) allRecordsBusyTries.current = 0;
    const controller = new AbortController();
    allRecordsFetchRef.current = controller;
    if (allRecordsBusyTimer.current) clearInterval(allRecordsBusyTimer.current);
    const fetchGeneration = ++allRecordsFetchGeneration;
    const stillSignedIn = kbSessionToken();
    let listing = '';
    try {
      setIsLoadingAllRecordsTable(true);
      setAllRecordsTableError(null);
      setAllRecordsRefused(false);

      // Get fresh state from store to avoid stale closure
      const currentState = useKnowledgeBaseStore.getState();
      const currentPagination = currentState.allRecordsPagination;
      const currentAllRecordsSearchQuery = currentState.allRecordsSearchQuery;
      const currentAllRecordsFilter = currentState.allRecordsFilter;
      const currentAllRecordsSort = currentState.allRecordsSort;

      // Build API query params using the new utility
      // Include allRecordsSearchQuery from store to enable API search
      const params = buildAllRecordsFilterParams(
        { ...currentAllRecordsFilter, searchQuery: currentAllRecordsSearchQuery },
        currentAllRecordsSort,
        currentPagination,
        extraKeysRef.current
      );
      // A listing narrowed by an edition's extra parameters explains its own refusals.
      const quietBadRequest = !!extrasKey(pickExtras(currentAllRecordsFilter.extra, extraKeysRef.current));
      // Sending a cursor as well would repeat this page: the cursor wins.
      if (page && page > 1) {
        delete params.cursor;
        params.page = page;
      }
      listing = JSON.stringify([nodeType, nodeId, params]);

      // Check if we have URL parameters for drill-down (nodeType and nodeId)
      let data;
      if (nodeType && nodeId) {
        // Fetch specific folder/node content
        data = await KnowledgeHubApi.loadFolderData(
          nodeType as NodeType,
          nodeId,
          params,
          { signal: controller.signal, quietRefusals: true, quietBadRequest }
        );
      } else {
        // Root level - fetch all records
        data = await KnowledgeHubApi.getAllRootItems(params, { signal: controller.signal, quietBadRequest });
      }
      // A retry whose listing the user has left by now (another node, the Collections view) shows nothing.
      if (controller.signal.aborted || !stillSignedIn() || (busyRetry && !isPreparingCurrent(preparingKey(true, nodeType, nodeId)))) return;
      // A page with no rows that says more follows is the server having stopped looking for the moment, not the end: go on from where it got to. A cursor that did not move, or
      // too many such pages in a row, is the end (the empty state shows), never a silent stall. The cursors this page carries are kept, so the way back is not lost.
      // It goes on the way it was asked: a page asked for with the previous page's cursor (Previous, or an empty page going back) goes on backwards.
      const backwards = !!currentPagination.cursor && currentPagination.cursor === currentPagination.prevCursor;
      const onward = backwards
        ? data.pagination?.hasPrev && data.pagination.prevCursor
        : data.pagination?.hasNext && data.pagination.nextCursor;
      if (data.items?.length === 0 && onward && onward !== currentPagination.cursor && allRecordsEmptyHops.current < MAX_EMPTY_ALL_RECORDS_PAGES) {
        allRecordsEmptyHops.current += 1;
        syncAllRecordsPaginationMeta(toTablePagination(data.pagination!, currentPagination.cursor));
        useKnowledgeBaseStore.getState().setAllRecordsCursor(onward);
        return;
      }
      allRecordsEmptyHops.current = 0;
      // An edition's extra parameters may have the listing start over; it says so once.
      const answered = interpretExtraListing({ data, bag: pickExtras(currentAllRecordsFilter.extra, extraKeysRef.current) });
      if (answered?.action === 'restart') toast.info(answered.message);
      const pagination = exactTotal([nodeType, nodeId], params, data.pagination, (asked, signal) => (
        nodeType && nodeId
          ? KnowledgeHubApi.loadFolderData(nodeType as NodeType, nodeId, asked, { signal, background: true })
          : KnowledgeHubApi.getAllRootItems(asked, { signal, background: true })
      ), (counted) => {
        const shown = useKnowledgeBaseStore.getState().allRecordsTableData;
        if (shown && stillSignedIn()) setAllRecordsTableData({ ...shown, pagination: withTotal(shown.pagination, counted) });
      });
      setAllRecordsTableData({ ...data, pagination });
      shownAllRecordsRef.current = data.items?.length ? listing : '';
      setAllRecordsAnswered({ filter: currentAllRecordsFilter, searchQuery: currentAllRecordsSearchQuery });
      settlePreparing(preparingKey(true, nodeType, nodeId), data.preparing, () => void fetchAllRecordsTableDataRef.current?.(nodeType, nodeId, page, true, fetchGeneration));
      // An app's tree lives in the app children cache, which this does not fill.
      if (nodeType && nodeId && nodeType !== 'app') {
        seedChildrenFromListing(nodeId, nodeType as NodeType, params, data);
      }
      allRecordsBusyTries.current = 0;
      // Sync what the response decided (totals, indices, the two cursors)
      // without touching the cursor the user asked for — overwriting that would
      // re-trigger the effect watching it.
      if (data.pagination) {
        syncAllRecordsPaginationMeta(
          toTablePagination(data.pagination, currentPagination.cursor)
        );
      }
    } catch (error) {
      if (controller.signal.aborted || isRequestCancelledError(error) || !stillSignedIn()) return;
      // A refused cursor goes back to the first page instead of erroring; the
      // effect watching the cursor issues that fetch.
      const rejectedCursor = useKnowledgeBaseStore.getState().allRecordsPagination.cursor;
      // A listing narrowed by an edition's extra parameters says what went wrong in its own words.
      const extraNotice = interpretExtraListing({
        error,
        bag: pickExtras(useKnowledgeBaseStore.getState().allRecordsFilter.extra, extraKeysRef.current),
      });
      if (extraNotice?.action === 'restart' && rejectedCursor) {
        toast.info(extraNotice.message);
        useKnowledgeBaseStore.getState().setAllRecordsCursor(null);
        return;
      }
      if (extraNotice?.action === 'show') {
        // No automatic retry: Retry, when it can help, is the person's.
        shownAllRecordsRef.current = '';
        setAllRecordsRefused(!extraNotice.retryable);
        setAllRecordsTableError(extraNotice.message);
        return;
      }
      if (isRejectedCursorError(error, rejectedCursor)) {
        useKnowledgeBaseStore.getState().setAllRecordsCursor(null);
        return;
      }
      console.error('Error fetching all records:', error);
      // Busy (503): say so, count down the seconds the server asked for, and ask again (at most 3 times).
      if (isProcessedError(error) && error.statusCode === 503 && allRecordsBusyTries.current < 3) {
        allRecordsBusyTries.current += 1;
        const headers = (error.originalError as { response?: { headers?: Record<string, unknown> } } | undefined)?.response?.headers;
        let left = parseRetryAfter(headers?.['retry-after']) ?? 5;
        const say = () => setAllRecordsTableError(t('kb.allRecordsBusy', { count: left }));
        setAllRecordsRefused(true);
        say();
        allRecordsBusyTimer.current = setInterval(() => {
          left -= 1;
          if (left > 0) {
            say();
            return;
          }
          if (allRecordsBusyTimer.current) clearInterval(allRecordsBusyTimer.current);
          void fetchAllRecordsTableDataRef.current?.(nodeType, nodeId, page, true);
        }, 1000);
        return;
      }
      // A view too large to list answers 422 with the sentence to show; asking again cannot change that, nor a 404.
      const refused = isProcessedError(error) && error.statusCode === 422;
      const gone = isProcessedError(error) && error.statusCode === 404;
      // A 503 raises no toast (`quietListingRefusals`), so it is still said in place of the rows.
      // Nor do rows stay that the reader may no longer see (403).
      const told = !refused && !gone && !(isProcessedError(error) && (error.statusCode === 503 || error.statusCode === 403));
      if (told && shownAllRecordsRef.current === listing && useKnowledgeBaseStore.getState().allRecordsTableData) return;
      shownAllRecordsRef.current = '';
      setAllRecordsRefused(refused || gone);
      setAllRecordsTableError(gone ? t('accessNotice.noAccess.title') : refused ? error.message : t('kb.allRecordsLoadFailed'));
    } finally {
      if (
        allRecordsFetchRef.current === controller &&
        fetchGeneration === allRecordsFetchGeneration &&
        stillSignedIn()
      ) {
        setIsLoadingAllRecordsTable(false);
      }
    }
  }, [
    // filter/sort are read from getState() inside the function to avoid stale closure on initial load.
    // They are still in deps so fetchAllRecordsTableData re-memoizes when they change, triggering the fetch effect.
    allRecordsFilter,
    allRecordsSort,
    setIsLoadingAllRecordsTable,
    setAllRecordsTableError,
    setAllRecordsTableData,
    syncAllRecordsPaginationMeta,
    settlePreparing,
    isPreparingCurrent,
    exactTotal,
    t,
  ]);
  fetchAllRecordsTableDataRef.current = fetchAllRecordsTableData;

  // Extract stable primitive values from URL to avoid re-firing effects
  // when router.replace() updates pagination/filter params in the URL.
  const allRecordsNodeType = isAllRecordsMode ? searchParams.get('nodeType') : null;
  const allRecordsNodeId = isAllRecordsMode ? searchParams.get('nodeId') : null;

  // All Records mode: Fetch data on initial load or when navigating to a different node
  useEffect(() => {
    if (!isAllRecordsMode) return;

    if (allRecordsNodeType && allRecordsNodeId) {
      // Drilling down into a specific node
      fetchAllRecordsTableData(allRecordsNodeType, allRecordsNodeId);
    } else {
      // Root level - show all records
      fetchAllRecordsTableData();
    }
  }, [isAllRecordsMode, allRecordsNodeType, allRecordsNodeId]);

  // Unreadable for good while the link carries extras: the note shows (the fetch says it).
  useEffect(() => {
    if (extraUnreadable && isAllRecordsMode) fetchAllRecordsTableData(allRecordsNodeType ?? undefined, allRecordsNodeId ?? undefined);
  }, [extraUnreadable]);

  // The listing waited for it to be known whether the extra parameters are in use: it goes out now.
  const extraKeysWereKnown = useRef(extraKeysKnown);
  useEffect(() => {
    const was = extraKeysWereKnown.current;
    extraKeysWereKnown.current = extraKeysKnown;
    if (!was && extraKeysKnown && isAllRecordsMode) {
      fetchAllRecordsTableData(allRecordsNodeType ?? undefined, allRecordsNodeId ?? undefined);
    }
  }, [extraKeysKnown]);

  // All Records mode: Re-fetch when filter or sort changes
  const isFirstFilterSortFetch = useRef(true);
  useEffect(() => {
    if (!isAllRecordsMode) return;
    // Skip initial render — the main fetch effect above handles it
    if (isFirstFilterSortFetch.current) {
      isFirstFilterSortFetch.current = false;
      return;
    }
    // setAllRecordsFilter / setAllRecordsSort reset page to 1; sync ref so pagination effect
    // does not duplicate-fetch when page changes (e.g. 2 → 1), without a skip flag that can
    // stick when page stays 1 and the pagination effect never runs.
    prevAllRecordsCursorRef.current =
      useKnowledgeBaseStore.getState().allRecordsPagination.cursor;
    fetchAllRecordsTableData(allRecordsNodeType ?? undefined, allRecordsNodeId ?? undefined);
  }, [allRecordsFilter, allRecordsSort]);

  // All Records mode: Re-fetch when the cursor moves (Next/Previous)
  useEffect(() => {
    if (!isAllRecordsMode) return;
    if (allRecordsPagination.cursor === prevAllRecordsCursorRef.current) return;
    prevAllRecordsCursorRef.current = allRecordsPagination.cursor;
    fetchAllRecordsTableData(allRecordsNodeType ?? undefined, allRecordsNodeId ?? undefined);
  }, [allRecordsPagination.cursor]);

  // All Records mode: Re-fetch when pagination limit changes
  useEffect(() => {
    if (!isAllRecordsMode || allRecordsPagination.limit === DEFAULT_PAGE_SIZE) return;
    // setAllRecordsLimit resets page to 1; keep pagination ref in sync (same as filter effect).
    prevAllRecordsCursorRef.current =
      useKnowledgeBaseStore.getState().allRecordsPagination.cursor;
    fetchAllRecordsTableData(allRecordsNodeType ?? undefined, allRecordsNodeId ?? undefined);
  }, [allRecordsPagination.limit]);

  // All Records mode: Transform API response items to include source display info
  const allRecordsItems = useMemo(() => {
    if (!isAllRecordsMode) return [];

    const items = allRecordsTableData?.items || [];
    // Build KB lookup from cached children of the KB app node
    const kbAppNode = appNodes.find((n) => n.connector === 'KB');
    const kbChildren = (kbAppNode ? appChildrenCache.get(kbAppNode.id) : undefined) ?? [];
    const kbLookup = buildKbLookup(kbChildren);

    // Transform items with source display info
    const transformed = items.map((item) => ({
      ...item,
      ...getSourceDisplay(item, kbLookup),
    }));

    // Apply client-side filters (size, date) since API may not support them
    return applyClientSideFilters(transformed, allRecordsFilter);
  }, [isAllRecordsMode, allRecordsTableData, appNodes, appChildrenCache, allRecordsFilter]);

  // Shared 403 handler: clears stale table state, notifies user, refreshes the
  // sidebar tree, and navigates away from the now-inaccessible collection.
  // `stillCurrent`: false once the user has moved on while the tree refreshed, so a refusal for a listing they left does not move them.
  const handleAccessRevoked = useCallback(async (stillCurrent: () => boolean = () => true) => {
    clearTableData();
    toast.error(i18n.t('kb.toasts.accessLost'));
    await refreshKbTree();
    if (stillCurrent()) router.push('/knowledge-base');
  }, [clearTableData, refreshKbTree, router]);

  // Rows just moved out of a folder. The list can still name them for a moment, so they are left out until it has caught up.
  const movedOutRef = useRef(new Map<string, { from: string; until: number }>());
  // After an upload the list can lack the new files for a moment: until then it is asked again quietly.
  const uploadedUntilRef = useRef(0);
  const withoutMovedOut = useCallback((data: KnowledgeHubApiResponse, nodeId: string): KnowledgeHubApiResponse => {
    const { filter, searchQuery } = useKnowledgeBaseStore.getState();
    // A search lists the folders below too, where a moved row may still belong.
    if (movedOutRef.current.size === 0 || hasKnowledgeHubFlatteningFilters(filter, searchQuery)) return data;
    const items = data.items.filter((item) => {
      const moved = movedOutRef.current.get(item.id);
      return !moved || moved.from !== nodeId || Date.now() > moved.until;
    });
    const gone = data.items.length - items.length;
    if (gone === 0) return data;
    const { pagination } = data;
    return {
      ...data,
      items,
      pagination: pagination && {
        ...pagination,
        totalItems: Math.max(0, pagination.totalItems - gone),
        endIndex: pagination.endIndex && pagination.endIndex - gone,
      },
    };
  }, []);

  // Fetch table data when node is selected
  const fetchTableData = useCallback(
    // `statusOnly`: a retry of a listing already on screen, asked again only for its rows' indexing status.
    async (nodeType: string, nodeId: string, retryOf: number | null = null, statusOnly = false) => {
      // A retry of a source being prepared asks quietly with its own request: it never cancels a request the user made. It carries the
      // generation of the request it was scheduled from (``retryOf``), so it is dropped, sent or answered, once the user has asked for
      // anything else since, or left this node (``stale``).
      const retry = retryOf !== null;
      const key = preparingKey(false, nodeType, nodeId);
      const controller = new AbortController();
      if (!retry) {
        collectionsFetchRef.current?.abort();
        collectionsFetchRef.current = controller;
      }
      const fetchGeneration = retry ? retryOf : ++collectionsFetchGeneration;
      const stale = () => retry && (fetchGeneration !== collectionsFetchGeneration || !key || !isPreparingCurrent(key));
      if (stale()) return;
      const stillSignedIn = kbSessionToken();
      if (!retry) {
        setIsLoadingTableData(true);
        setTableDataError(null);
      }

      let listing = '';
      try {
        // Get the latest state from store to avoid stale closure
        const currentState = useKnowledgeBaseStore.getState();
        const currentPagination = currentState.collectionsPagination;
        const currentSearchQuery = currentState.searchQuery;
        const currentFilter = currentState.filter;
        const currentSort = currentState.sort;

        // Build query params with filter/sort/pagination
        // Include searchQuery from store to enable API search
        const params = buildFilterParams(
          { ...currentFilter, searchQuery: currentSearchQuery },
          currentSort,
          currentPagination
        );
        listing = JSON.stringify([nodeType, nodeId, params]);

        const answer = await KnowledgeHubApi.loadFolderData(
          nodeType as NodeType,
          nodeId,
          params,
          { background: statusOnly, signal: controller.signal }
        );
        if (controller.signal.aborted || !stillSignedIn() || stale()) return;
        const data = withoutMovedOut(answer, nodeId);

        pendingSilentNotFoundNodeIdsRef.current.delete(nodeId);

        const pagination = exactTotal([nodeType, nodeId], params, data.pagination, (asked, signal) => (
          KnowledgeHubApi.loadFolderData(nodeType as NodeType, nodeId, asked, { signal, background: true })
        ), (counted) => {
          const shown = useKnowledgeBaseStore.getState().tableData;
          if (shown && stillSignedIn()) setTableData({ ...shown, pagination: withTotal(shown.pagination, counted) });
        }, statusOnly && data === answer);
        setTableData({ ...data, pagination });
        shownTableRef.current = data.items?.length ? listing : '';
        // Asked again quietly while the source is being prepared, a row is still being indexed or a moved row is still named
        // (no event says when it ends).
        if (key) settlePreparing(key, data.preparing || data !== answer || Date.now() < uploadedUntilRef.current || hasIndexingInFlight(data.items), () => {
          // Asked again only under the session that scheduled it: another account's token never reads this listing.
          if (stillSignedIn()) void fetchTableDataRef.current?.(nodeType, nodeId, fetchGeneration, !data.preparing);
        });
        seedChildrenFromListing(nodeId, nodeType as NodeType, params, data);
        // The rows are ready: the sidebar path opened below is separate work and
        // must not hold the table's loader.
        setIsLoadingTableData(false);

        // Update pagination from response
        if (data.pagination) {
          setCollectionsPagination(
            toTablePagination(data.pagination, currentPagination.cursor)
          );
        }
        setSelectedNode({ nodeType, nodeId });
        // The sidebar path was opened when the listing loaded; reopening it on every status refresh would undo the user's collapsing.
        if (statusOnly) return;

        if (data.breadcrumbs && data.breadcrumbs.length > 0) {
          const freshState = useKnowledgeBaseStore.getState();
          const allRootNodes = [
            ...(freshState.categorizedNodes?.shared ?? []),
            ...(freshState.categorizedNodes?.private ?? []),
          ];

          // Detect KB root breadcrumb by ID matching first (reliable), then
          // fall back to nodeType check. The API may return 'folder' nodeType
          // for all breadcrumbs including the KB collection root.
          const kbBreadcrumb = data.breadcrumbs.find(
            (b) => allRootNodes.some((n) => n.id === b.id) || b.nodeType === 'kb'
          );
          const kbTreeNode = kbBreadcrumb ? allRootNodes.find((n) => n.id === kbBreadcrumb.id) : null;

          if (kbBreadcrumb) {
            // Set the current folder to the target nodeId so sidebar highlights it
            setCurrentFolderId(nodeId);

            // Open the collection and each folder down to the target in the
            // sidebar. Each list is read far enough to show the next folder on
            // the path, so the path never breaks at a folder past page one.
            const kbNodeType = (kbTreeNode?.nodeType ?? kbBreadcrumb.nodeType ?? 'kb') as NodeType;
            const kbIndex = data.breadcrumbs.findIndex((b) => b.id === kbBreadcrumb.id);
            const intermediates = data.breadcrumbs.slice(kbIndex + 1).filter((b) => b.id !== nodeId);
            const path = [
              { id: kbBreadcrumb.id, nodeType: kbNodeType },
              ...intermediates.map((b) => ({ id: b.id, nodeType: b.nodeType as NodeType })),
            ];

            for (let i = 0; i < path.length; i += 1) {
              // A retry has its own request, which the user's next request does not abort: it stops here once it is stale too.
              if (controller.signal.aborted || !stillSignedIn() || stale()) return;
              const { id, nodeType: pathNodeType } = path[i];
              const nextId = path[i + 1]?.id ?? (nodeId !== id ? nodeId : undefined);
              expandFolderExclusive(id);
              try {
                await openFolderChildren(
                  id,
                  pathNodeType,
                  nextId ? { until: (children) => children.some((child) => child.id === nextId) } : {},
                );
              } catch (error) {
                console.error('Failed to open a folder on the path in the sidebar', { id, error });
              }
            }
          }
        }

        if (!controller.signal.aborted && stillSignedIn() && !stale()) restoreOpenFoldersInSidebar();

      } catch (error) {
        if (controller.signal.aborted || isRequestCancelledError(error) || !stillSignedIn() || stale()) return;
        // A refused cursor goes back to the first page instead of erroring;
        // clearing it rewrites the URL, which re-runs this fetch without one.
        const rejectedCursor = useKnowledgeBaseStore.getState().collectionsPagination.cursor;
        if (isRejectedCursorError(error, rejectedCursor)) {
          useKnowledgeBaseStore.getState().setCollectionsCursor(null);
          return;
        }
        const status = isProcessedError(error) ? error.statusCode : (error as { statusCode?: number })?.statusCode;
        const isNotFound =
          status === 404 || (isProcessedError(error) && error.type === ErrorType.NOT_FOUND);
        if (status === 403) {
          await handleAccessRevoked(() => !stale() && (!key || isPreparingCurrent(key)));
        } else if (isNotFound) {
          useKnowledgeBaseStore.getState().purgeDeletedIdsFromSidebarChildrenCaches([nodeId]);
          const td = useKnowledgeBaseStore.getState().tableData;
          const urlNodeId = searchParams.get('nodeId') ?? searchParams.get('folderId');
          // Silent only for what this user just deleted; anyone else learns why the page they had open went away.
          if (!pendingSilentNotFoundNodeIdsRef.current.delete(nodeId)) {
            toast.error(t('accessNotice.noAccess.title'), { description: t('accessNotice.noAccess.body') });
          }

          const nav = resolveHubNodeNotFoundNavigation(nodeId, {
            breadcrumbs: td?.breadcrumbs ?? null,
            urlNodeId,
            currentNodeId: td?.currentNode?.id ?? null,
            parentNode: td?.parentNode ?? null,
          });
          if (nav.kind === 'navigate') {
            clearTableData();
            router.replace(
              buildNavUrlFn(
                { nodeType: nav.nodeType, nodeId: nav.nodeId },
                isAllRecordsMode,
                debouncedSearchQuery,
                debouncedAllRecordsSearchQuery
              )
            );
            await refreshKbTree();
          } else {
            // nav.kind === 'root' (or unreachable 'none' — resolveHubNodeNotFoundNavigation
            // guarantees urlNodeId is at least failedNodeId so urlOrCurrentHit is always true).
            clearTableData();
            router.replace(
              buildNavUrlFn({}, isAllRecordsMode, debouncedSearchQuery, debouncedAllRecordsSearchQuery)
            );
            await refreshKbTree();
          }
        } else if (statusOnly && key) {
          // A failed status refresh keeps the rows on screen and is tried again later, unless the view is refused as too wide (422):
          // asking again cannot change that, and the user's next request shows why.
          if (status !== 422) settlePreparing(key, true, () => { if (stillSignedIn()) void fetchTableDataRef.current?.(nodeType, nodeId, fetchGeneration, true); });
        } else {
          console.error('Failed to fetch table data:', error);
          // A view refused as too large (422) stays refused: it is said in place of the rows.
          if (status !== 422 && shownTableRef.current === listing && useKnowledgeBaseStore.getState().tableData) return;
          setCollectionRefused(status === 422);
          const fallback = 'Failed to load items. Please try again.';
          setTableDataError(status === 422 ? getUserFacingErrorMessage(error, fallback) : fallback);
          setTableData(null);
        }
      } finally {
        if (
          collectionsFetchRef.current === controller &&
          fetchGeneration === collectionsFetchGeneration &&
          stillSignedIn()
        ) {
          setIsLoadingTableData(false);
        }
      }
    },
    [
      setTableData,
      setIsLoadingTableData,
      setTableDataError,
      setSelectedNode,
      setCollectionsPagination,
      setCurrentFolderId,
      expandFolderExclusive,
      addNodes,
      setCategorizedNodes,
      handleAccessRevoked,
      clearTableData,
      refreshKbTree,
      router,
      searchParams,
      isAllRecordsMode,
      debouncedSearchQuery,
      debouncedAllRecordsSearchQuery,
      settlePreparing,
      isPreparingCurrent,
      withoutMovedOut,
      exactTotal,
    ]
  );
  useEffect(() => {
    fetchTableDataRef.current = fetchTableData;
  }, [fetchTableData]);

  // Helper to build navigation URLs that preserve view mode
  const buildNavUrl = useCallback(
    (params: Record<string, string>) =>
      buildNavUrlFn(params, isAllRecordsMode, debouncedSearchQuery, debouncedAllRecordsSearchQuery, extraKeysRef.current),
    [isAllRecordsMode, debouncedSearchQuery, debouncedAllRecordsSearchQuery, extraKeysKey]
  );

  // Sync with URL params and fetch data
  // Sync with URL params and fetch data.
  // When filters/sort/pagination change, the URL sync effect calls router.replace,
  // which updates searchParams and triggers this effect to refetch with latest store values.
  // Fetch all of the user's collections (KB apps) as a paginated list when no
  // specific collection is selected. Without file-level filters, force browse mode
  // (flattened=false) so the API returns app-level collection nodes; with
  // filters, omit flattened and let the backend use search mode.
  const fetchAllCollectionsData = useCallback(async () => {
    collectionsFetchRef.current?.abort();
    const controller = new AbortController();
    collectionsFetchRef.current = controller;
    const fetchGeneration = ++collectionsFetchGeneration;
    const stillSignedIn = kbSessionToken();
    setIsLoadingTableData(true);
    setTableDataError(null);
    let view = '';
    try {
      const currentState = useKnowledgeBaseStore.getState();
      const currentPagination = currentState.collectionsPagination;
      const currentFilter = currentState.filter;
      const currentSearchQuery = currentState.searchQuery;
      const currentSort = currentState.sort;

      const params = buildFilterParams(
        { ...currentFilter, searchQuery: currentSearchQuery },
        currentSort,
        currentPagination
      );
      view = JSON.stringify(['all', params]);

      const useFlattenedSearch = hasKnowledgeHubFlatteningFilters(
        currentFilter,
        currentSearchQuery
      );

      // The search below looks inside the collections, never at their own names: those are asked apart. Not with a filter
      // set, which no collection can match. shortcut: 200 matching collections at most; page them if someone has more.
      const namedCollections = params.q && !hasKnowledgeHubFlatteningFilters(currentFilter) && !currentFilter.nodeTypes?.length
        ? KnowledgeHubApi.searchNodes({ q: params.q, origins: 'COLLECTION', flattened: false, limit: 200, signal: controller.signal })
        : null;
      const query: KnowledgeHubQueryParams = useFlattenedSearch
        ? {
            // File-level filters: search records across collections (not app nodes).
            ...params,
            origins: 'COLLECTION',
          }
        : {
            // Default list: browse collection app nodes.
            ...params,
            nodeTypes: 'app',
            origins: 'COLLECTION',
            flattened: false,
          };
      const [found, named] = await Promise.all([KnowledgeHubApi.getNavigationNodes(query, { signal: controller.signal }), namedCollections]);
      if (controller.signal.aborted || !stillSignedIn()) return;
      const inFront = named?.items ?? [];
      const pagination = exactTotal('collections', query, found.pagination, (asked, signal) => (
        KnowledgeHubApi.getNavigationNodes(asked, { signal, background: true })
      ), (counted) => {
        const shown = useKnowledgeBaseStore.getState().tableData;
        const total = { ...counted, totalItems: counted.totalItems + inFront.length };
        if (shown && stillSignedIn()) setTableData({ ...shown, pagination: withTotal(shown.pagination, total) });
      });
      const data = withCollectionsInFront({ ...found, pagination }, inFront);

      setTableData(data);
      shownTableRef.current = data.items?.length ? view : '';
      setSelectedNode(null);
      if (data.pagination) {
        setCollectionsPagination(
          toTablePagination(data.pagination, currentPagination.cursor)
        );
      }
    } catch (error: unknown) {
      if (controller.signal.aborted || isRequestCancelledError(error) || !stillSignedIn()) return;
      // A refused cursor goes back to the first page instead of erroring;
      // clearing it rewrites the URL, which re-runs this fetch without one.
      const rejectedCursor = useKnowledgeBaseStore.getState().collectionsPagination.cursor;
      if (isRejectedCursorError(error, rejectedCursor)) {
        useKnowledgeBaseStore.getState().setCollectionsCursor(null);
        return;
      }
      const refused = isProcessedError(error) && (error.statusCode === 422 || error.statusCode === 403);
      if (!refused && shownTableRef.current === view && useKnowledgeBaseStore.getState().tableData) return;
      // The error stands in the rows' place from here on: a later failure must not bring them back.
      shownTableRef.current = '';
      setCollectionRefused(false);
      setTableDataError(
        getUserFacingErrorMessage(
          error,
          t('kb.collectionsLoadFailed', { action: t('action.tryAgain') }),
        ),
      );
    } finally {
      if (
        collectionsFetchRef.current === controller &&
        fetchGeneration === collectionsFetchGeneration &&
        stillSignedIn()
      ) {
        setIsLoadingTableData(false);
      }
    }
  }, [setIsLoadingTableData, setTableDataError, setTableData, setSelectedNode, setCollectionsPagination, exactTotal, t]);

  useEffect(() => {
    if (isAllRecordsMode) return;
    if (!collectionsNavigationReady) return;

    const nodeType = searchParams.get('nodeType');
    const nodeId = searchParams.get('nodeId');

    if (nodeType && nodeId) {
      fetchTableData(nodeType, nodeId);
    } else if (hasCollections) {
      // No collection selected — show all collections as a list instead of
      // auto-navigating into the first one.
      void fetchAllCollectionsData();
    } else {
      // A list fetch started while collections still existed. Abort it so its
      // response cannot put deleted rows back after the table is cleared.
      collectionsFetchRef.current?.abort();
      setIsLoadingTableData(false);
      clearTableData();
    }
  }, [
    isAllRecordsMode,
    collectionsNavigationReady,
    searchParams,
    fetchTableData,
    fetchAllCollectionsData,
    clearTableData,
    setIsLoadingTableData,
    hasCollections,
  ]);

  // Track if search has been used (to distinguish initial mount from cleared search)
  const hasSearchedCollections = useRef(false);
  const hasSearchedAllRecords = useRef(false);

  // Collections mode: Fetch table data when debounced search query changes
  // This effect runs when the user types in the search bar and the debounced value updates
  useEffect(() => {
    // Skip if in All Records mode or no node selected
    if (isAllRecordsMode || !selectedNode) return;

    // Skip on initial mount when search is empty and hasn't been used yet
    if (!debouncedSearchQuery && !hasSearchedCollections.current) return;

    // Mark that search has been used
    if (debouncedSearchQuery) {
      hasSearchedCollections.current = true;
    }

    // Only fetch if we have a selected node to search within
    fetchTableData(selectedNode.nodeType, selectedNode.nodeId);
  }, [debouncedSearchQuery, isAllRecordsMode, selectedNode?.nodeType, selectedNode?.nodeId]);

  // All Records mode: Fetch table data when debounced search query changes
  // This effect runs when the user types in the search bar and the debounced value updates
  useEffect(() => {
    // Skip if not in All Records mode
    if (!isAllRecordsMode) return;

    // Skip on initial mount when search is empty and hasn't been used yet
    if (!debouncedAllRecordsSearchQuery && !hasSearchedAllRecords.current) return;

    // Mark that search has been used
    if (debouncedAllRecordsSearchQuery) {
      hasSearchedAllRecords.current = true;
    }

    // setAllRecordsSearchQuery resets page to 1; keep pagination ref in sync (same as filter effect).
    prevAllRecordsCursorRef.current =
      useKnowledgeBaseStore.getState().allRecordsPagination.cursor;
    fetchAllRecordsTableData(allRecordsNodeType ?? undefined, allRecordsNodeId ?? undefined);
  }, [debouncedAllRecordsSearchQuery, isAllRecordsMode]);

  // Sync page view mode to Zustand store (for loading states and other store consumers)
  useEffect(() => {
    setCurrentViewMode(pageViewMode);
  }, [pageViewMode, setCurrentViewMode]);

  // Clear search when switching between Collections and All Records modes
  // Skip initial mount to avoid clearing URL-hydrated search/pagination values
  const prevPageViewModeRef = useRef(pageViewMode);
  useEffect(() => {
    if (prevPageViewModeRef.current === pageViewMode) return; // skip initial mount
    prevPageViewModeRef.current = pageViewMode;
    setSearchQuery('');
    setAllRecordsSearchQuery('');
    setIsSearchOpen(false);
  }, [pageViewMode, setSearchQuery, setAllRecordsSearchQuery]);

  // Collections: page/limit changes go through URL sync → searchParams; no separate pagination effects (avoids double fetch).

  // Helper function to convert EnhancedFolderTreeNode to FolderTreeNode format for move dialog
  const convertEnhancedToFolderTree = useCallback(
    (nodes: EnhancedFolderTreeNode[], depth = 0, parentId: string | null = null): FolderTreeNode[] => {
      if (!nodes || nodes.length === 0) return [];

      return nodes.map((node) => ({
        id: node.id,
        name: node.name,
        depth,
        parentId,
        isExpanded: false,
        hasChildren: node.hasChildren,
        children: node.children && node.children.length > 0
          ? convertEnhancedToFolderTree(node.children as EnhancedFolderTreeNode[], depth + 1, node.id)
          : [],
      }));
    },
    []
  );

  // Build a single collection tree for the move dialog (only the current collection)
  const moveCollectionTree = useMemo((): FolderTreeNode | null => {
    if (!selectedKbId || !categorizedNodes) return null;

    // Find the current collection in shared or private trees
    const allTrees = [...categorizedNodes.shared, ...categorizedNodes.private];
    const collectionNode = allTrees.find((node) => node.id === selectedKbId);
    if (!collectionNode) return null;

    // Convert to FolderTreeNode with collection as root
    const children = collectionNode.children && collectionNode.children.length > 0
      ? convertEnhancedToFolderTree(collectionNode.children as EnhancedFolderTreeNode[], 1, collectionNode.id)
      : [];

    return {
      id: collectionNode.id,
      name: collectionNode.name,
      depth: 0,
      parentId: null,
      isExpanded: true,
      children,
    };
  }, [selectedKbId, categorizedNodes, convertEnhancedToFolderTree]);

  // Handle "Go to Collections" from All Records empty state
  const handleGoToCollection = useCallback(() => {
    // Get fresh state to avoid stale closure issues
    const currentSelection = useKnowledgeBaseStore.getState().allRecordsSidebarSelection;

    if (currentSelection.type !== 'collection') return;

    const collectionId = currentSelection.id;

    // Navigate to collections mode (no view parameter = collections by default)
    const urlParams = new URLSearchParams();
    urlParams.set('nodeType', 'app');
    urlParams.set('nodeId', collectionId);

    router.push(`/knowledge-base?${urlParams.toString()}`);
  }, [router]);

  // Handle find - opens search bar
  const handleFind = useCallback(() => {
    setIsSearchOpen(true);
  }, []);

  // Handle search close - closes search bar and clears query
  const handleSearchClose = useCallback(() => {
    setIsSearchOpen(false);
    if (isAllRecordsMode) {
      setAllRecordsSearchQuery('');
      prevAllRecordsCursorRef.current =
        useKnowledgeBaseStore.getState().allRecordsPagination.cursor;
      // Immediate refetch when clearing search (bypasses debounce).
      // Preserve drill-down: fetchAllRecordsTableData() with no args loads the global root only.
      const nt = searchParams.get('nodeType');
      const nid = searchParams.get('nodeId');
      if (nt && nid) {
        void fetchAllRecordsTableData(nt, nid);
      } else {
        void fetchAllRecordsTableData();
      }
    } else {
      setSearchQuery('');
      // Immediate refetch when clearing search (bypasses debounce)
      if (selectedNode) {
        void fetchTableData(selectedNode.nodeType, selectedNode.nodeId);
      }
    }
  }, [
    isAllRecordsMode,
    searchParams,
    selectedNode,
    setAllRecordsSearchQuery,
    setSearchQuery,
    fetchAllRecordsTableData,
    fetchTableData,
  ]);

  // Handle search change - updates search query in store
  const handleSearchChange = useCallback(
    (query: string) => {
      if (isAllRecordsMode) {
        setAllRecordsSearchQuery(query);
      } else {
        setSearchQuery(query);
      }
    },
    [isAllRecordsMode, setAllRecordsSearchQuery, setSearchQuery]
  );

  const refreshAllRecordsSidebarForCurrentRoute = useCallback(async () => {
    if (!isAllRecordsMode) return;

    const nodeType = searchParams.get('nodeType') as NodeType | null;
    const nodeId = searchParams.get('nodeId');
    if (!nodeType || !nodeId) return;

    const stillSignedIn = kbSessionToken();
    try {
      const response = await KnowledgeHubApi.getNodeChildren(nodeType, nodeId, {
        onlyContainers: true,
        limit: SIDEBAR_PAGINATION_PAGE_SIZE,
        include: 'counts',
        sortBy: 'name',
        sortOrder: 'asc',
      });
      // A source still being prepared lists no children yet, not none: cache nothing, so a later open asks again.
      if (!stillSignedIn() || response.preparing) return;

      const effectiveHasChildFolders = effectiveHasChildrenAfterSidebarExpand(response.items);
      const state = useKnowledgeBaseStore.getState();
      const selectedApp = nodeType === 'app' ? state.appNodes.find((app) => app.id === nodeId) : null;

      if (selectedApp) {
        state.cacheAppChildren(selectedApp.id, response.items);
        const p = response.pagination;
        state.setAppChildPagination(
          selectedApp.id,
          p?.nextCursor
            ? { hasNext: p.hasNext, nextCursor: p.nextCursor }
            : { hasNext: false, nextCursor: null }
        );

        if (!isKbCollectionsHubApp(selectedApp)) {
          state.addNodes(response.items);
          state.setConnectorAppTree(
            selectedApp.id,
            buildConnectorAppSidebarTree(selectedApp.id, response.items)
          );
        }
        return;
      }

      storeChildrenList(
        nodeId,
        response.items,
        sidebarNodeChildrenMetaFromResponse(response.pagination, nodeType)
      );
      state.addNodes(response.items);

      const latest = useKnowledgeBaseStore.getState();
      if (latest.categorizedNodes) {
        latest.setCategorizedNodes(
          mergeChildrenIntoSections(latest.categorizedNodes, nodeId, response.items, effectiveHasChildFolders)
        );
      }

      for (const [appId, tree] of Array.from(latest.connectorAppTrees.entries())) {
        if (!treeHasNodeWithId(tree, nodeId)) continue;
        latest.mergeConnectorAppTreeChildren(appId, nodeId, response.items, effectiveHasChildFolders);
        break;
      }
    } catch (error) {
      console.error('Failed to refresh all-records sidebar for current route', { nodeId, error });
    }
  }, [isAllRecordsMode, searchParams]);

  const refetchMainTableForCurrentRoute = useCallback(async () => {
    const nodeType = searchParams.get('nodeType');
    const nodeId = searchParams.get('nodeId');

    if (isAllRecordsMode) {
      if (nodeType && nodeId) {
        await fetchAllRecordsTableData(nodeType, nodeId);
      } else {
        await fetchAllRecordsTableData();
      }
    } else if (nodeType && nodeId) {
      await fetchTableData(nodeType, nodeId);
    } else if (hasCollections) {
      await fetchAllCollectionsData();
    } else {
      collectionsFetchRef.current?.abort();
      setIsLoadingTableData(false);
      clearTableData();
    }
  }, [
    isAllRecordsMode,
    searchParams,
    fetchTableData,
    fetchAllRecordsTableData,
    fetchAllCollectionsData,
    hasCollections,
    clearTableData,
    setIsLoadingTableData,
  ]);

  // Handle refresh
  const [extrasRefreshKey, bumpExtrasRefresh] = useReducer((n: number) => n + 1, 0);
  const handleRefresh = useCallback(async () => {
    setIsRefreshing(true);
    try {
      await refetchMainTableForCurrentRoute();
      await refreshAllRecordsSidebarForCurrentRoute();
      bumpExtrasRefresh();
    } finally {
      setIsRefreshing(false);
    }
  }, [refetchMainTableForCurrentRoute, refreshAllRecordsSidebarForCurrentRoute, setIsRefreshing]);

  // Refresh orchestrator: Syncs sidebar and content area after mutations (delete, create, etc.)
  const refreshData = useCallback(async () => {
    console.log('🔄 Refreshing data: sidebar + content area');

    // Sequential refresh: rebuild root tree first, then re-expand breadcrumb path
    // This avoids a race between root node rebuild and breadcrumb expansion

    // 1. Clear stale cache for current breadcrumb path so children are refetched
    const currentState = useKnowledgeBaseStore.getState();
    if (currentState.tableData?.breadcrumbs) {
      clearNodeCacheEntries(currentState.tableData.breadcrumbs.map(bc => bc.id));
    }

    // 2. Refetch Collections sidebar via KB app children
    await refreshKbTree();

    // 3. Refetch current content area data (which also re-expands the breadcrumb path)
    await refetchMainTableForCurrentRoute();

    console.log('✅ Data refresh complete');
  }, [refetchMainTableForCurrentRoute]);

  // A refresh that failed while the network was away (after an upload, for one) is made up for once it is back.
  useEffect(() => {
    const refreshAgain = () => {
      refreshData().catch(() => {});
    };
    window.addEventListener('online', refreshAgain);
    return () => window.removeEventListener('online', refreshAgain);
  }, [refreshData]);

  /** After deletes (or store-driven refresh with deleted ids), navigate to parent/root or full refresh. */
  const refreshDataAfterDelete = useCallback(
    async (deletedIds?: string[]) => {
      if (isAllRecordsMode || !deletedIds?.length) {
        await refreshData();
        return;
      }

      for (const id of deletedIds) {
        if (id) pendingSilentNotFoundNodeIdsRef.current.add(id);
      }

      // Purge deleted nodes from the sidebar cache. Runs synchronously before the first
      // await, giving instant visual feedback. When called from store.deleteNode the store
      // has already done an optimistic purge; this second call is idempotent (no-op).
      // Needed here for direct-API callers (e.g. handleSidebarDeleteConfirm) that do NOT
      // go through store.deleteNode.
      purgeDeletedIdsFromSidebarChildrenCaches(deletedIds);
      // Collections are root apps, which the child-cache purge above does not
      // reach. Drop them from the app list and the tree now, so the sidebar is
      // right even if the reload below is slow or fails.
      const kbState = useKnowledgeBaseStore.getState();
      const deletedIdSet = new Set(deletedIds);
      if (kbState.appNodes.some((n) => deletedIdSet.has(n.id))) {
        kbState.setAppNodes(kbState.appNodes.filter((n) => !deletedIdSet.has(n.id)));
      }
      if (kbState.nodes.some((n) => deletedIdSet.has(n.id))) {
        kbState.setNodes(kbState.nodes.filter((n) => !deletedIdSet.has(n.id)));
      }
      const tree = kbState.categorizedNodes;
      if (tree && [...tree.shared, ...tree.private].some((n) => deletedIdSet.has(n.id))) {
        kbState.setCategorizedNodes({
          shared: tree.shared.filter((n) => !deletedIdSet.has(n.id)),
          private: tree.private.filter((n) => !deletedIdSet.has(n.id)),
        });
      }

      const snapshot = useKnowledgeBaseStore.getState().tableData;
      const urlNodeId = searchParams.get('nodeId') ?? searchParams.get('folderId');
      const nav = resolvePostDeleteNavigation({
        deletedIds,
        breadcrumbs: snapshot?.breadcrumbs ?? null,
        urlNodeId,
        currentNodeId: snapshot?.currentNode?.id ?? null,
        parentNode: snapshot?.parentNode ?? null,
      });

      if (nav.kind === 'navigate') {
        clearTableData();
        // Navigate before sidebar refresh: refreshKbTree updates categorizedNodes and retriggers
        // the URL→fetch effect while searchParams can still point at the deleted node → 404 loop.
        router.replace(buildNavUrl({ nodeType: nav.nodeType, nodeId: nav.nodeId }));
        await refreshKbTree();
        return;
      }
      if (nav.kind === 'root') {
        clearTableData();
        router.replace(buildNavUrl({}));
        await refreshKbTree();
        return;
      }
      await refreshData();
    },
    [
      isAllRecordsMode,
      refreshData,
      searchParams,
      clearTableData,
      refreshKbTree,
      router,
      buildNavUrl,
      purgeDeletedIdsFromSidebarChildrenCaches,
    ]
  );

  // Handle create folder - context-aware
  const handleCreateFolder = useCallback(() => {
    if (!canCreateHere) return;
    const currentNode = tableData?.currentNode;

    if (currentNode?.nodeType === 'app') {
      // At KB app root level — create a root-level folder inside this KB
      setCreateFolderContext({
        type: 'subfolder' as const,
        kbId: currentNode.id,
        parentId: null,
        parentName: currentNode.name,
      });
      setIsCreateFolderDialogOpen(true);
    } else if (currentNode?.nodeType === 'folder') {
      const kbId = tableData?.breadcrumbs?.find((b) => b.nodeType === 'app')?.id;
      if (!kbId) {
        toast.error(t('kb.toasts.createFolderError'), {
          description: t('kb.toasts.createFolderNoCollection', { name: currentNode.name }),
        });
        return;
      }
      setCreateFolderContext({
        type: 'subfolder' as const,
        kbId,
        parentId: currentNode.id,
        parentName: currentNode.name,
      });
      setIsCreateFolderDialogOpen(true);
    } else if (!currentNode) {
      setCreateFolderContext({ type: 'collection' });
      setIsCreateFolderDialogOpen(true);
    } else {
      toast.error(t('kb.toasts.createFolderError'), {
        description: t('kb.toasts.createFolderNotHere', { name: currentNode.name, type: currentNode.nodeType }),
      });
    }
  }, [tableData, canCreateHere, t]);

  const validateCreateName = useCallback(
    (name: string) =>
      createFolderContext?.type === 'subfolder'
        ? folderNameError(name, t)
        : collectionNameError(name, useKnowledgeBaseStore.getState().categorizedNodes, t),
    [createFolderContext?.type, t]
  );

  /** Refuses a rename the server would refuse, or that would repeat a collection name, before calling it. */
  const assertRenameAllowed = useCallback(
    (nodeId: string, newName: string, isCollection: boolean) => {
      const error = isCollection
        ? collectionNameError(newName, useKnowledgeBaseStore.getState().categorizedNodes, t, nodeId)
        : folderNameError(newName, t);
      // The caller's catch shows this message in its "Failed to rename" toast.
      if (error) throw new NameRefusedError(error);
    },
    [t]
  );

  // Handle create folder submission
  const handleCreateFolderSubmit = useCallback(
    async (name: string, description: string) => {
      if (!name.trim()) return;

      console.log('💾 handleCreateFolderSubmit - context:', createFolderContext);
      setIsCreatingFolder(true);

      try {
        if (createFolderContext?.type === 'subfolder' && createFolderContext.kbId) {
          console.log('📂 Creating folder in KB:', {
            kbId: createFolderContext.kbId,
            parentId: createFolderContext.parentId,
            name: name.trim(),
          });
          // Create subfolder within existing collection
          await KnowledgeBaseApi.createFolder(
            createFolderContext.kbId,
            name.trim(),
            description.trim(),
            createFolderContext.parentId || null
          );

          // Show success toast
          toast.success('Folder created successfully', {
            description: `"${name.trim()}" has been created`,
          });

          // Close dialog and reset
          setIsCreateFolderDialogOpen(false);
          setIsCreatingFolder(false);
          setCreateFolderContext(null);

          // Refresh both sidebar and table to show new subfolder
          await refreshData();
        } else {
          // Create new collection (existing logic)
          const newCollection = await KnowledgeBaseApi.createKnowledgeBase(
            name.trim(),
            description.trim()
          );

          console.log('Collection created:', newCollection);

          // Refresh Collections sidebar via the KB app children
          try {
            await refreshKbTree();
          } catch (error) {
            console.error('Error refreshing collections sidebar:', error);
          }

          // Navigate to new collection
          router.push(buildNavUrl({ nodeType: 'app', nodeId: newCollection.id }));

          // Close dialog and reset
          setIsCreateFolderDialogOpen(false);
          setIsCreatingFolder(false);
          setCreateFolderContext(null);
        }

      } catch (error: unknown) {
        console.error('Failed to create folder:', error);
        setIsCreatingFolder(false);

        toastApiFailure(error, t('kb.toasts.createFolderError'), t('kb.toasts.createFolderErrorDescription'));
        // Keep dialog open so user can retry
      }
    },
    [
      createFolderContext,
      router,
      refreshData,
      t,
    ]
  );

  // Handle upload - opens the upload sidebar
  // A second press while the first is asked about must not open the panel again after a Cancel.
  const uploadAsking = useRef(false);
  // The panel uploads to wherever the page is when it opens: an answer that comes after a move is dropped.
  const uploadTarget = `${selectedKbId ?? ''}/${storeFolderId ?? ''}`;
  const uploadTargetRef = useRef(uploadTarget);
  uploadTargetRef.current = uploadTarget;
  const handleUpload = useCallback(() => {
    if (!canEditCollection || uploadAsking.current) return;
    uploadAsking.current = true;
    const pressedAt = uploadTargetRef.current;
    // Setup that every file needs is asked for here, before any is picked; a picture's model once it is chosen.
    void checkUploadReady('files')
      .then((ready) => {
        if (ready && uploadTargetRef.current === pressedAt) setIsUploadSidebarOpen(true);
      })
      .finally(() => {
        uploadAsking.current = false;
      });
  }, [canEditCollection]);

  // Files dropped on the page go to the upload panel where the person may upload; anywhere else, only keep the browser from opening them.
  const canDropFiles =
    !isAllRecordsMode && !!selectedKbId && canEditCollection && tableData?.permissions?.canUpload !== false;
  const handleFileDrag = (event: React.DragEvent) => {
    if (event.defaultPrevented || !event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    // An open dialog's events arrive here too, from outside this element.
    if (!canDropFiles || !event.currentTarget.contains(event.target as Node)) {
      event.dataTransfer.dropEffect = 'none';
      return;
    }
    if (event.type !== 'drop') return;
    void readDroppedItems(event.dataTransfer).then((items) => {
      if (items.length === 0) return;
      setDroppedItems(items);
      setIsUploadSidebarOpen(true);
    });
  };

  // Taken by the panel once: what was dropped before must not come back when it is opened again.
  useEffect(() => {
    if (!isUploadSidebarOpen) setDroppedItems(undefined);
  }, [isUploadSidebarOpen]);

  const uploadExtras = useKbUploadExtras(selectedKbId);
  const { onUploadStart, onFileSucceeded, onUploadEnd } = uploadExtras;

  // Add items to the upload store and upload them
  const uploadFiles = useCallback(
    async (items: UploadFileItem[]) => {
      if (!selectedKbId) return;

      setIsUploading(true);

      // Determine upload target:
      // - If current node is a folder, upload to that folder
      // - Otherwise, upload to KB root
      const currentTableData = isAllRecordsMode ? allRecordsTableData : tableData;
      const currentNode = currentTableData?.currentNode;
      const newParentId = currentNode?.nodeType === 'folder' ? currentNode.id : null;

      // Expand all upload items (files and folder contents) into individual file entries.
      // Each entry gets a pre-generated store ID so we can track it before hitting the API.
      type FileEntry = {
        storeId: string;
        file: File;
        filePath: string; // path metadata sent to the API (preserves folder hierarchy)
      };

      const fileEntries: FileEntry[] = [];

      for (const item of items) {
        if (item.type === 'file' && item.file) {
          fileEntries.push({
            storeId: generateUploadId(),
            file: item.file,
            filePath: item.file.name,
          });
        } else if (item.type === 'folder' && item.filesWithPaths) {
          // Expand folder: one upload-store entry per file inside the folder
          for (const fwp of item.filesWithPaths) {
            fileEntries.push({
              storeId: generateUploadId(),
              file: fwp.file,
              filePath: uploadPathOf(item.name, fwp.relativePath, fwp.file.name),
            });
          }
        }
      }

      if (fileEntries.length === 0) {
        setIsUploading(false);
        return;
      }

      // Client-side size gate: reject files exceeding the platform limit before
      // any network request, giving the user instant feedback and saving bandwidth.
      const oversized: FileEntry[] = [];
      const validEntries: FileEntry[] = [];
      for (const entry of fileEntries) {
        if (entry.file.size > maxFileSizeBytes) {
          oversized.push(entry);
        } else {
          validEntries.push(entry);
        }
      }

      // One upload session per drag-drop, shared by all of this drop's batch
      // requests. The SSE stream keyed by `uploadId` delivers async per-file
      // failures and lets the tracker survive a refresh / connection drop.
      const uploadId =
        typeof crypto !== 'undefined' && 'randomUUID' in crypto
          ? crypto.randomUUID()
          : generateUploadId();
      const sessionLabel =
        items.length === 1 && items[0].type === 'folder'
          ? items[0].name
          : `${fileEntries.length} file${fileEntries.length === 1 ? '' : 's'}`;
      useUploadStore.getState().upsertSession({
        uploadId,
        kbId: selectedKbId,
        folderId: newParentId,
        label: sessionLabel,
      });

      // Add ALL file entries (including oversized) to the upload store so they
      // appear in the tracker — oversized ones are failed immediately below.
      addUploadItems(
        fileEntries.map((entry) => ({
          id: entry.storeId,
          name: entry.file.name,
          type: 'file' as const,
          size: entry.file.size,
          file: entry.file,
          knowledgeBaseId: selectedKbId,
          parentId: newParentId,
          uploadId,
          filePath: entry.filePath,
        }))
      );

      setIsUploadSidebarOpen(false);
      setIsUploading(false);

      // Immediately fail oversized files with the same error the backend would send
      for (const entry of oversized) {
        failUpload(
          entry.storeId,
          `This file is larger than the ${maxFileSizeMB} MB limit. Make it smaller or split it, then upload it again.`,
          [FileRejectionReason.EXCEEDS_SIZE_LIMIT],
        );
      }

      // If every file was oversized, finalize the session and show failures
      if (validEntries.length === 0) {
        useUploadStore.getState().finalizeSession(uploadId);
        const sessionStoreIds = new Set(fileEntries.map((e) => e.storeId));
        const failedInSession = useUploadStore
          .getState()
          .items.filter((i) => sessionStoreIds.has(i.id) && i.status === 'failed');
        notifyUploadFailures(failedInSession, maxFileSizeMB);
        return;
      }

      // Mark only valid files as uploading — oversized ones are already failed
      validEntries.forEach((entry) => startUpload(entry.storeId));

      // Signing out cancels the batch in flight and the rest: a later batch would go out
      // with the next person's token, into the last person's collection.
      const upload = new AbortController();
      const stopOnSessionEnd = onSessionEnd(() => upload.abort());

      const refused = new Set(await refusedPictures(validEntries));
      if (upload.signal.aborted) {
        stopOnSessionEnd();
        return;
      }
      refused.forEach((entry) => failUpload(entry.storeId, t('uploadProgress.pictureNeedsModel')));

      let anySuccess = false;

      const normalizePath = (p: string) =>
        p.replace(/\\/g, '/').replace(/^\/+/, '').trim();

      // Stream one batch upload: the POST response is an SSE stream of per-file
      // outcomes (rejections, storage upload, indexing). Map each event to its
      // row by file path within the batch.
      const sendBatch = async (batch: FileEntry[]) => {
        if (upload.signal.aborted) return;
        const batchFiles = batch.map((e) => e.file);
        const batchMetadata: FileMetadata[] = batch.map((e) => ({
          file_path: e.filePath,
          last_modified: e.file.lastModified,
        }));
        const byPath = new Map(
          batch.map((e) => [normalizePath(e.filePath), e.storeId]),
        );
        const findStoreId = (data: any): string | undefined =>
          byPath.get(
            normalizePath(String(data?.filePath || data?.fileName || '')),
          );

        let streamError: Error | null = null;
        // The server emits a terminal `done` once the whole batch is processed,
        // or an `error` event on a catastrophic mid-stream failure. We only
        // treat unresolved rows as successful when `done` was actually seen.
        let gotDone = false;
        let gotError: string | null = null;
        await KnowledgeBaseApi.streamUpload(
          selectedKbId,
          newParentId,
          batchFiles,
          batchMetadata,
          {
            signal: upload.signal,
            onEvent: (evt) => {
              const data = evt.data as any;
              if (evt.event === 'file:succeeded') {
                const id = findStoreId(data);
                if (id) completeUpload(id);
                anySuccess = true;
                recordStep('upload');
                if (typeof data?.recordId === 'string') onFileSucceeded?.(data.recordId);
              } else if (evt.event === 'file:failed') {
                const id = findStoreId(data);
                if (id) {
                  const errors =
                    Array.isArray(data?.errors) && data.errors.length
                      ? data.errors
                      : [
                          t('uploadProgress.uploadFailedDefault', {
                            defaultValue: 'Upload failed',
                          }),
                        ];
                  const reason = parseFileRejectionReason(data?.reason);
                  failUpload(id, errors, reason ? [reason] : undefined);
                }
              } else if (evt.event === 'done') {
                gotDone = true;
              } else if (evt.event === 'error') {
                gotError = uploadStreamErrorMessage(
                  data,
                  t('uploadProgress.serverError', {
                    defaultValue: 'Upload failed on the server',
                  }),
                );
              }
            },
            onError: (err) => {
              streamError = err;
            },
          },
        );

        if ((streamError as { code?: string } | null)?.code === SETUP_REQUIRED) {
          dropRefusedUpload(uploadId, batch.map((e) => e.storeId));
          return;
        }

        // Resolve any row whose terminal event was missed. NEVER mark a row
        // completed unless the server confirmed the batch finished (`done`) and
        // no error occurred — otherwise fail it, so a dropped/errored stream is
        // never shown as success.
        const message =
          (streamError as Error | null)?.message ||
          gotError ||
          t('uploadProgress.uploadIncomplete', {
            defaultValue: 'Upload incomplete',
          });
        const succeededCleanly = gotDone && !gotError && !streamError;
        const items = useUploadStore.getState().items;
        batch.forEach((e) => {
          const item = items.find((i) => i.id === e.storeId);
          if (item && (item.status === 'uploading' || item.status === 'pending')) {
            if (succeededCleanly) {
              completeUpload(e.storeId);
              // A row whose terminal event we missed but whose batch finished
              // cleanly was created server-side — warrant a refresh.
              anySuccess = true;
            } else {
              failUpload(e.storeId, message);
            }
          }
        });

        if (streamError) {
          // Connection / transport failure — surface it so the worker/priming
          // handlers can also account for the batch.
          throw streamError;
        }
        // NOTE: `anySuccess` is set only when at least one file actually
        // succeeded (file:succeeded event, or a cleanly-finished missed row), so
        // an all-failed batch does not trigger a pointless table refresh.
      };

      // Group entries by top-level folder so each distinct folder gets a
      // serial "priming" batch that creates the folder node on the backend
      // before the remaining batches for that folder run concurrently.
      const getTopLevelFolder = (filePath: string): string | null => {
        const idx = filePath.indexOf('/');
        return idx !== -1 ? filePath.substring(0, idx) : null;
      };

      const folderGroups = new Map<string, FileEntry[]>();
      const standaloneEntries: FileEntry[] = [];

      for (const entry of validEntries) {
        if (refused.has(entry)) continue;
        const folder = getTopLevelFolder(entry.filePath);
        if (folder) {
          if (!folderGroups.has(folder)) folderGroups.set(folder, []);
          folderGroups.get(folder)!.push(entry);
        } else {
          standaloneEntries.push(entry);
        }
      }

      const primingBatches: FileEntry[][] = [];
      const remainingBatches: FileEntry[][] = [];

      for (const [, entries] of folderGroups) {
        const folderBatches = createSizeBatches(entries);
        folderBatches.forEach((batch, i) => {
          if (i === 0) {
            primingBatches.push(batch);
          } else {
            remainingBatches.push(batch);
          }
        });
      }

      remainingBatches.push(...createSizeBatches(standaloneEntries));

      try {
        // Send priming batches sequentially to establish folder nodes
        const failedFolders = new Set<string>();
        for (const batch of primingBatches) {
          try {
            await sendBatch(batch);
          } catch (error) {
            const errorMessage = getUserFacingErrorMessage(
              error,
              t('uploadProgress.uploadFailedDefault', {
                defaultValue: 'Upload failed',
              }),
            );
            batch.forEach((entry) => failUpload(entry.storeId, errorMessage));
            const folder = getTopLevelFolder(batch[0].filePath);
            if (folder) failedFolders.add(folder);
          }
        }

        // Fail remaining batches whose folder priming batch failed
        const viableBatches = remainingBatches.filter((batch) => {
          const folder = getTopLevelFolder(batch[0]?.filePath);
          if (folder && failedFolders.has(folder)) {
            batch.forEach((entry) =>
              failUpload(
                entry.storeId,
                t('uploadProgress.skippedFolderFailed', {
                  defaultValue: 'Skipped: folder creation failed',
                })
              )
            );
            return false;
          }
          return true;
        });

        // Run viable batches concurrently via worker pool
        let nextPoolIdx = 0;
        const poolWorker = async () => {
          while (true) {
            const idx = nextPoolIdx++;
            if (idx >= viableBatches.length) break;
            try {
              await sendBatch(viableBatches[idx]);
            } catch (error) {
              const errorMessage = getUserFacingErrorMessage(
                error,
                t('uploadProgress.uploadFailedDefault', {
                  defaultValue: 'Upload failed',
                }),
              );
              viableBatches[idx].forEach((entry) => failUpload(entry.storeId, errorMessage));
            }
          }
        };
        await Promise.all(
          Array.from(
            { length: Math.min(UPLOAD_BATCH_CONFIG.uploadConcurrency, viableBatches.length) },
            () => poolWorker()
          )
        );
      } finally {
        stopOnSessionEnd();
      }
      if (upload.signal.aborted) return;

      // All batch streams have settled — finalize the session (completes any
      // rows still in flight as a safety net).
      useUploadStore.getState().finalizeSession(uploadId);

      const sessionStoreIds = new Set(fileEntries.map((e) => e.storeId));
      const failedInSession = useUploadStore
        .getState()
        .items.filter((i) => sessionStoreIds.has(i.id) && i.status === 'failed');
      notifyUploadFailures(failedInSession, maxFileSizeMB);

      if (anySuccess) {
        uploadedUntilRef.current = Date.now() + 10_000;
        await refreshData();
      }
    },
    [selectedKbId, isAllRecordsMode, allRecordsTableData, tableData, addUploadItems, startUpload, completeUpload, failUpload, refreshData, maxFileSizeBytes, maxFileSizeMB, t, onFileSucceeded]
  );

  // Handle upload save. The hook's start and end callbacks bracket every exit, early returns and errors included.
  const handleUploadSave = useCallback(
    async (items: UploadFileItem[]) => {
      if (!selectedKbId) return;
      onUploadStart?.();
      try {
        await uploadFiles(items);
      } finally {
        onUploadEnd?.();
      }
    },
    [selectedKbId, uploadFiles, onUploadStart, onUploadEnd]
  );

  // Returns false so the upload panel keeps the picked files when there is
  // nowhere to put them, instead of clearing them with nothing uploaded.
  const handleUploadSubmit = useCallback(
    (items: UploadFileItem[]) => {
      if (!selectedKbId) {
        toast.error(t('sidebar.noCollectionSelected'), {
          description: t('sidebar.selectCollectionOrCreate'),
        });
        return false;
      }
      void handleUploadSave(items);
      return true;
    },
    [selectedKbId, handleUploadSave, t]
  );

  // Handle folder info click
  const handleFolderInfoClick = useCallback(() => {
    setDetailsNode(null);
    setIsFolderDetailsOpen(true);
  }, []);

  const openCollectionStatsPanel = useKnowledgeBaseStore((s) => s.openCollectionStatsPanel);

  const collectionStatsTarget = useMemo(
    () => collectionStatsTargetOf(tableData?.breadcrumbs, selectedKbId, tableData?.currentNode?.name),
    [selectedKbId, tableData?.breadcrumbs, tableData?.currentNode?.name],
  );
  // The table keeps the last node's data while the next one loads: the target is the open node's only once the table is that node's.
  const tableIsOpenNode = !!nodeId && tableData?.currentNode?.id === nodeId;
  const showCollectionIndexingStatus = !isAllRecordsMode && tableIsOpenNode && !!collectionStatsTarget;

  const handleCollectionIndexingStatusClick = useCallback(() => {
    if (!collectionStatsTarget) return;
    openCollectionStatsPanel(collectionStatsTarget.id, collectionStatsTarget.name);
  }, [collectionStatsTarget, openCollectionStatsPanel]);

  // Handle share
  const [isShareSidebarOpen, setIsShareSidebarOpen] = useState(false);
  const [sharedMembers, setSharedMembers] = useState<SharedAvatarMember[]>([]);

  const nodes = useKnowledgeBaseStore((state) => state.nodes);

  // Create the share adapter for the currently selected KB node
  const shareKbId = useMemo(() => {
    const nodeId = selectedNode?.nodeId;
    if (!nodeId) return null;
    // Only share root KB collection nodes (app with connector KB)
    if (selectedNode?.nodeType !== 'app') return null;
    const storeNode = nodes.find((n) => n.id === nodeId);
    if (!storeNode || !isKbCollectionsHubApp(storeNode)) return null;
    return nodeId;
  }, [selectedNode?.nodeId, selectedNode?.nodeType, nodes]);
  // A new adapter only for another collection: `nodes` grows as the tree loads,
  // and a new adapter re-ran the members fetch below.
  const shareAdapter = useMemo(() => (shareKbId ? createKBShareAdapter(shareKbId) : null), [shareKbId]);

  // Share controls are owner-only for collections, and also require group permission.
  const isSelectedKbOwner = !isAllRecordsMode && (tableData?.permissions?.canManagePermissions ?? false);
  const canManageSelectedKbSharing =
    !!shareAdapter && isSelectedKbOwner && canShareCollection;

  const handleShare = useCallback(() => {
    if (!canShareCollection) return;
    setIsShareSidebarOpen(true);
  }, [canShareCollection]);

  // Publications (P2.13): owners and admins of a collection; the query service decides again.
  const publicationsEnabled = useFeatureFlagsStore(selectKnowledgePublicationsEnabled);
  const isOrgAdmin = useUserStore(selectIsAdmin);
  const [isPublicationsOpen, setIsPublicationsOpen] = useState(false);
  const canPublishSelectedKb = canPublishCollection({
    flagOn: publicationsEnabled,
    isRootCollection: !!shareAdapter,
    isOwner: isSelectedKbOwner,
    isAdmin: isOrgAdmin,
  });

  useEffect(() => {
    if (!canManageSelectedKbSharing && isShareSidebarOpen) {
      setIsShareSidebarOpen(false);
    }
  }, [canManageSelectedKbSharing, isShareSidebarOpen]);

  // Load shared members whenever the selected KB changes.
  // If we get a 403, access was revoked — navigate the user away.
  useEffect(() => {
    if (!canManageSelectedKbSharing) {
      setSharedMembers([]);
      return;
    }
    shareAdapter.getSharedMembers().then((members) => {
      setSharedMembers(
        members.map((m) => ({ id: m.id, name: m.name, avatarUrl: m.avatarUrl, type: m.type }))
      );
    }).catch(async (error) => {
      setSharedMembers([]);
      // ProcessedError from apiClient interceptor has statusCode (not response.status)
      const status = (error as { statusCode?: number })?.statusCode;
      if (status === 403) {
        await handleAccessRevoked();
      }
    });
  }, [canManageSelectedKbSharing, handleAccessRevoked, shareAdapter]);

  const getPreviewErrorMessage = useCallback(
    (err: unknown): string =>
      getUserFacingErrorMessage(
        err,
        "We couldn't open a preview of this file. Try downloading it instead, or try again in a moment.",
      ),
    [],
  );

  // The preview's hold on the cached content or its range source. Replacing or closing the preview, or leaving the
  // page, releases it and moves the token, so an open still in flight drops what it gets.
  const previewLeaseRef = useRef<RecordLease | null>(null);
  const previewPendingRef = useRef<Pending | null>(null);
  const previewRangeRef = useRef<RecordRangeSource | null>(null);
  const previewTokenRef = useRef(0);
  // Range mode ended mid-document: the record shown opens again, whole (set below, once `handlePreviewFile` exists).
  const reopenWholeRef = useRef<(item: KnowledgeBaseItem | KnowledgeHubNode, opts?: KbPreviewOptions) => void>(() => {});
  const releasePreviewLease = useCallback(() => {
    previewTokenRef.current += 1;
    previewRangeRef.current?.destroy();
    previewRangeRef.current = null;
    previewPendingRef.current?.leave();
    previewPendingRef.current = null;
    previewLeaseRef.current?.release();
    previewLeaseRef.current = null;
  }, []);
  useEffect(() => releasePreviewLease, [releasePreviewLease]);

  // Handle file preview
  // `wholeOnly` re-opens the record shown, whole, after its range mode ended: same tab, same sidebar or fullscreen.
  const handlePreviewFile = useCallback(async (item: KnowledgeBaseItem | KnowledgeHubNode, opts?: KbPreviewOptions, wholeOnly = false) => {
    // Check if item is a KnowledgeHubNode
    const isKnowledgeHubNode = 'nodeType' in item && 'origin' in item;
    // Only record nodes (files) have a preview. Checked before the preview shown is released, so it stays usable.
    if (isKnowledgeHubNode && item.nodeType !== 'record') {
      // A row's Details on a folder, collection or connector opens the same details panel as the header's info icon
      if (opts?.tab === 'file-details') {
        setDetailsNode(item);
        setIsFolderDetailsOpen(true);
      }
      return;
    }
    releasePreviewLease();
    const token = previewTokenRef.current;
    const isStale = () => token !== previewTokenRef.current;
    // Each open picks its tab; the panel remounts (see its key) so it lands there even if one is already open
    if (!wholeOnly) setPreviewTabRequest((prev) => ({ tab: opts?.tab ?? 'preview', n: prev.n + 1 }));
    const acquirePreviewLease = async (id: string, variant: Variant, grant: Grant | null) => {
      if (isStale()) return null;
      const pending = openRecordContent(id, variant, grant ?? undefined);
      previewPendingRef.current = pending;
      const lease = await pending.promise;
      if (isStale()) {
        lease.release();
        return null;
      }
      previewPendingRef.current = null;
      previewLeaseRef.current = lease;
      return lease;
    };
    // A large PDF opens by ranges, the pages shown, instead of downloading whole first. True when nothing is left
    // to do: the range preview is shown, or the preview moved on meanwhile.
    const openByRange = async (
      record: RecordDetailsResponse['record'],
      grant: Grant | null,
      shown: { name: string; size?: number; recordDetails: RecordDetailsResponse; webUrl?: string; connector: string },
    ): Promise<boolean> => {
      if (wholeOnly) return false;
      const rangeSource = await openPreviewRange({
        recordId: item.id,
        record,
        grant,
        isStale,
        onFallback: (source) => {
          if (previewRangeRef.current === source) reopenWholeRef.current(item, opts);
        },
      });
      if (isStale()) return true;
      if (!rangeSource) return false;
      previewRangeRef.current = rangeSource;
      setPreviewFile({
        id: item.id,
        ...shown,
        url: '',
        rangeSource,
        type: 'application/pdf',
        isLoading: false,
        previewRenderable: record.previewRenderable,
      });
      return true;
    };

    if (isKnowledgeHubNode) {
      const connector = item.connector ?? '';
      try {
        // 1. Show loading state immediately
        setPreviewFile({
          id: item.id,
          name: item.name,
          url: '',
          type: item.mimeType || item.extension || '',
          size: item.sizeInBytes || undefined,
          isLoading: true,
          webUrl: item.webUrl,
          connector,
        });
        if (!wholeOnly) setPreviewMode('sidebar');

        // 2. Fetch details first so non-previewable records skip the stream.
        const { details: recordDetails, grant } = await KnowledgeBaseApi.getRecordDetailsForOpen(item.id);
        if (isStale()) return;
        const record = recordDetails?.record;
        if (!record) {
          throw new Error('Record details unavailable');
        }
        if (record.previewRenderable === false) {
          setPreviewFile({
            id: item.id,
            name: item.name,
            url: '',
            type: record.mimeType || item.extension || '',
            size:
              record.sizeInBytes ??
              record.fileRecord?.sizeInBytes ??
              undefined,
            isLoading: false,
            recordDetails,
            webUrl: record.webUrl || undefined,
            previewRenderable: false,
            connector,
          });
          return;
        }

        const size = record.sizeInBytes ?? record.fileRecord?.sizeInBytes ?? undefined;
        const webUrl = record.webUrl || undefined;
        if (await openByRange(record, grant, { name: item.name, size, recordDetails, webUrl, connector })) return;

        // Prefer fresh record metadata for conversion; list-item fields are fallbacks.
        const previewMime = record.mimeType || item.mimeType;
        const previewName = record.recordName || item.name;
        const opened = await acquireRecordForPreview(
          (variant) => acquirePreviewLease(item.id, variant, grant),
          previewMime,
          previewName,
        );
        if (!opened) return;
        const { lease, asPdf } = opened;
        const blob = lease.blob;

        // 3. For DOCX we hand the Blob straight through to DocxRenderer.
        //    All other renderers still expect a URL.
        const recordMime = record.mimeType || item.extension || '';
        const resolvedType = resolvePreviewMimeAfterStream(
          recordMime,
          previewName,
          blob,
          asPdf,
        );
        const fr = record.fileRecord;
        const isDocx = isDocxFile(
          record.mimeType,
          item.name,
          record.recordName,
          item.extension ?? undefined,
          fr?.extension,
        );
        const url = isDocx ? '' : lease.url;

        // 4. Update state with actual file URL and/or Blob
        setPreviewFile({
          id: item.id,
          name: item.name,
          url,
          blob: isDocx ? blob : undefined,
          type: resolvedType,
          size:
            record.sizeInBytes ??
            record.fileRecord?.sizeInBytes ??
            undefined,
          isLoading: false,
          recordDetails,
          webUrl: record.webUrl || undefined,
          previewRenderable: record.previewRenderable,
          connector,
        });

      } catch (error) {
        if (isStale()) return;
        const errorMessage = getPreviewErrorMessage(error);
        console.error('Failed to load file preview:', { error, message: errorMessage });
        setPreviewFile(prev => prev ? {
          ...prev,
          error: errorMessage,
          isLoading: false,
        } : null);
      }
    } else {
      // Handle legacy KnowledgeBaseItem format
      if (item.type !== 'file') {
        return;
      }

      try {
        // Same flow for legacy items
        setPreviewFile({
          id: item.id,
          name: item.name,
          url: '',
          type: item.fileType || '',
          size: item.size,
          isLoading: true,
        });
        if (!wholeOnly) setPreviewMode('sidebar');

        const { details: recordDetails, grant } = await KnowledgeBaseApi.getRecordDetailsForOpen(item.id);
        if (isStale()) return;
        const record = recordDetails?.record;
        if (!record) {
          throw new Error('Record details unavailable');
        }
        if (record.previewRenderable === false) {
          setPreviewFile({
            id: item.id,
            name: item.name,
            url: '',
            type: record.mimeType || item.fileType || '',
            size:
              record.sizeInBytes ??
              record.fileRecord?.sizeInBytes ??
              undefined,
            isLoading: false,
            recordDetails,
            webUrl: record.webUrl || undefined,
            previewRenderable: false,
          });
          return;
        }

        const size = record.sizeInBytes ?? record.fileRecord?.sizeInBytes ?? undefined;
        const webUrl = record.webUrl || undefined;
        if (await openByRange(record, grant, { name: item.name, size, recordDetails, webUrl, connector: '' })) return;

        const previewMime = record.mimeType || item.fileType;
        const previewName = record.recordName || item.name;
        const opened = await acquireRecordForPreview(
          (variant) => acquirePreviewLease(item.id, variant, grant),
          previewMime,
          previewName,
        );
        if (!opened) return;
        const { lease, asPdf: legacyAsPdf } = opened;
        const blob = lease.blob;

        // DOCX uses the Blob directly; other types stay on URLs.
        const legacyRecordMime = record.mimeType || item.fileType || '';
        const resolvedType = resolvePreviewMimeAfterStream(
          legacyRecordMime,
          previewName,
          blob,
          legacyAsPdf,
        );
        const frLegacy = record.fileRecord;
        const isDocx = isDocxFile(
          record.mimeType,
          item.name,
          record.recordName,
          undefined,
          frLegacy?.extension,
        );
        const url = isDocx ? '' : lease.url;

        setPreviewFile({
          id: item.id,
          name: item.name,
          url,
          blob: isDocx ? blob : undefined,
          type: resolvedType,
          size:
            record.sizeInBytes ??
            record.fileRecord?.sizeInBytes ??
            undefined,
          isLoading: false,
          recordDetails,
          webUrl: record.webUrl || undefined,
          previewRenderable: record.previewRenderable,
          connector: '',
        });

      } catch (error) {
        if (isStale()) return;
        const errorMessage = getPreviewErrorMessage(error);
        console.error('Failed to load file preview:', { error, message: errorMessage });
        setPreviewFile(prev => prev ? {
          ...prev,
          error: errorMessage,
          isLoading: false,
        } : null);
      }
    }
  }, [getPreviewErrorMessage, releasePreviewLease]);
  useEffect(() => {
    reopenWholeRef.current = (item, opts) => void handlePreviewFile(item, opts, true);
  }, [handlePreviewFile]);

  // The preview dialog covers the selection bar, so Chat for this record lives on the preview.
  const handlePreviewChat = useCallback(() => {
    if (!previewFile) return;
    usePendingChatStore.getState().setPending({
      message: '',
      pageContext: {
        selectedNodes: [{
          id: previewFile.id,
          name: previewFile.name,
          nodeType: 'record',
          connector: previewFile.connector ?? '',
        }],
      },
      referrerPage: '/knowledge-base',
    });
    router.push('/chat');
  }, [previewFile, router]);

  // Search and filter results come from anywhere below the current place: open a row's
  // parent as plain navigation, without the search or the filters that found the row.
  const handleGoToParent = useCallback(
    (item: KnowledgeHubNode) => {
      if (!item.parent?.id) return;
      setIsSearchOpen(false);
      pushKbUrl(buildCleanNavUrl(isAllRecordsMode, { nodeType: item.parent.nodeType, nodeId: item.parent.id }));
    },
    [isAllRecordsMode, setIsSearchOpen]
  );

  // Handle item click (navigate into folder or open file)
  const handleItemClick = useCallback(
    (item: KnowledgeBaseItem | KnowledgeHubNode) => {
      // Check if item is a KnowledgeHubNode (new API format)
      const isKnowledgeHubNode = 'nodeType' in item && 'origin' in item;

      if (isKnowledgeHubNode) {
        if (
          item.nodeType === 'recordGroup' &&
          item.recordGroupType?.toUpperCase() === 'SLACK_CHANNEL' &&
          item.webUrl
        ) {
          const webUrl = safeRecordUrl(item.webUrl);
          if (webUrl) window.open(webUrl, '_blank', 'noopener,noreferrer');
          return;
        }

        const containerTypes: NodeType[] = ['app', 'folder', 'recordGroup'];
        const isNavigableContainer =
          containerTypes.includes(item.nodeType) ||
          (item.nodeType === 'record' && item.hasChildren);

        if (isNavigableContainer) {
          // Use clean nav URL — filters don't carry over when drilling into a new container
          setIsSearchOpen(false);
          // The sidebar lists an app's children once the app is open: start that
          // read with the table's instead of after it (the loader shares it).
          if (isAllRecordsMode && item.nodeType === 'app') {
            void fetchAppDirectChildren(item.id).catch(() => {});
          }
          pushKbUrl(buildCleanNavUrl(isAllRecordsMode, { nodeType: item.nodeType, nodeId: item.id }));
        } else if (item.nodeType === 'record') {
          handlePreviewFile(item);
        }
      } else {
        // Handle legacy KnowledgeBaseItem format
        if (item.type === 'folder') {
          setIsSearchOpen(false);
          setCurrentFolderId(item.id);
          // Use clean nav URL to clear search params when navigating into folders
          pushKbUrl(buildCleanNavUrl(false, { kbId: selectedKbId || '', folderId: item.id }));
        } else {
          handlePreviewFile(item);
        }
      }
    },
    [selectedKbId, isAllRecordsMode, setCurrentFolderId, handlePreviewFile, setIsSearchOpen]
  );



  // Handle rename for items in list/grid views
  const handleRename = useCallback(async (
    item: KnowledgeBaseItem | KnowledgeHubNode | AllRecordItem,
    newName: string
  ) => {
    if (!canEditCollection) return;

    try {
      const isHub = 'nodeType' in item && 'origin' in item;

      if (isHub) {
        const hubItem = item as KnowledgeHubNode;
        const isKbCollection = isKbCollectionNode(getReindexNodeFromHubItem({
          nodeType: hubItem.nodeType,
          connector: hubItem.connector,
          subType: hubItem.subType,
        }));

        if (isKbCollection) {
          assertRenameAllowed(hubItem.id, newName, true);
          await KnowledgeBaseApi.renameKnowledgeBase(hubItem.id, newName);
        } else if (hubItem.nodeType === 'folder' || hubItem.nodeType === 'recordGroup' || hubItem.nodeType === 'app') {
          if (!selectedKbId) throw new Error('No collection context for rename');
          if (hubItem.nodeType === 'folder') assertRenameAllowed(hubItem.id, newName, false);
          await KnowledgeBaseApi.renameNode({
            nodeId: hubItem.id,
            newName,
            nodeType: hubItem.nodeType,
            rootKbId: selectedKbId,
          });
        } else if (hubItem.nodeType === 'record') {
          await KnowledgeBaseApi.renameRecord(hubItem.id, newName);
        }
      } else {
        const legacyItem = item as KnowledgeBaseItem;
        if (legacyItem.type === 'folder') {
          if (!selectedKbId) throw new Error('No collection context for rename');
          assertRenameAllowed(legacyItem.id, newName, false);
          await KnowledgeBaseApi.renameFolder(selectedKbId, legacyItem.id, newName);
        } else {
          await KnowledgeBaseApi.renameRecord(legacyItem.id, newName);
        }
      }

      toast.success('Renamed successfully', {
        description: `Renamed to "${newName}"`,
      });
      useKnowledgeBaseStore.getState().applyNodeRename(item.id, newName);

      await refreshData();
    } catch (error: unknown) {
      toastApiFailure(error, t('kb.toasts.renameError'), renameFailureText(error, t));
      throw error;
    }
  }, [selectedKbId, refreshData, canEditCollection, assertRenameAllowed, t]);

  // Handle rename from header breadcrumb
  const handleBreadcrumbRename = useCallback(async (
    nodeId: string,
    nodeType: string,
    newName: string
  ) => {

    try {
      const isKbCollection =
        nodeType === 'kb' ||
        (nodeType === 'app' && (!selectedKbId || nodeId === selectedKbId));

      if (isKbCollection) {
        assertRenameAllowed(nodeId, newName, true);
        await KnowledgeBaseApi.renameKnowledgeBase(nodeId, newName);
      } else if (nodeType === 'folder' || nodeType === 'recordGroup' || nodeType === 'app') {
        if (!selectedKbId) throw new Error('No collection context for rename');
        if (nodeType === 'folder') assertRenameAllowed(nodeId, newName, false);
        await KnowledgeBaseApi.renameNode({
          nodeId,
          newName,
          nodeType,
          rootKbId: selectedKbId,
        });
      } else if (nodeType === 'record') {
        await KnowledgeBaseApi.renameRecord(nodeId, newName);
      } else {
        // Without this, an unhandled breadcrumb type would report success with nothing saved.
        throw new Error(`Cannot rename a ${nodeType} from the breadcrumb`);
      }

      toast.success('Renamed successfully', {
        description: `Renamed to "${newName}"`,
      });
      useKnowledgeBaseStore.getState().applyNodeRename(nodeId, newName);

      await refreshData();
    } catch (error: unknown) {
      toastApiFailure(error, t('kb.toasts.renameError'), renameFailureText(error, t));
      throw error;
    }
  }, [selectedKbId, refreshData, assertRenameAllowed, t]);

  // Handle breadcrumb click - navigate to the clicked breadcrumb
  // Use clean nav URL so filters don't carry over when navigating up the tree
  const handleBreadcrumbClick = useCallback(
    (breadcrumb: Breadcrumb) => {
      setIsSearchOpen(false);
      if (breadcrumb.id === 'all-records-root') {
        pushKbUrl(buildCleanNavUrl(isAllRecordsMode, {}));
        return;
      }
      pushKbUrl(buildCleanNavUrl(isAllRecordsMode, { nodeType: breadcrumb.nodeType, nodeId: breadcrumb.id }));
    },
    [isAllRecordsMode, setIsSearchOpen]
  );

  const executeReindex = useCallback(
    async (
      item: KnowledgeBaseItem | KnowledgeHubNode | AllRecordItem,
      depth: number,
      statusFilters?: string[],
    ) => {
      const hubItem = item as KnowledgeHubNode;
      const reindexNode = getReindexNodeFromHubItem({
        nodeType: hubItem.nodeType,
        indexingStatus: hubItem.indexingStatus,
        hasChildren: hubItem.hasChildren,
        connector: hubItem.connector,
        subType: hubItem.subType,
      });

      const toastId = toast.loading(getReindexLoadingTitle(reindexNode, depth, statusFilters), {
        icon: 'lap_timer',
      });

      try {
        if (isKbCollectionNode(reindexNode)) {
          await KnowledgeBaseApi.reindexKnowledgeBase(item.id, statusFilters);
        } else if (hubItem.nodeType === 'recordGroup') {
          await KnowledgeBaseApi.reindexRecordGroup(item.id, depth, statusFilters);
        } else if (hubItem.nodeType === 'app') {
          await KnowledgeBaseApi.reindexRecordGroup(item.id, depth, statusFilters);
        } else {
          // The Force reindex action of an indexed file re-parses and re-indexes it: nothing stored is reused.
          if (requiresForceReindexConfirmation(reindexNode, statusFilters)) {
            await KnowledgeBaseApi.reindexItem(item.id, depth, statusFilters, true);
          } else {
            await KnowledgeBaseApi.reindexItem(item.id, depth, statusFilters);
          }
        }

        toast.update(toastId, {
          variant: 'success',
          title: getReindexSuccessTitle(reindexNode, depth, statusFilters),
        });

        // The request succeeded: a failed refresh of the list is not a failed reindex, and must not offer a retry
        // that would send the same (possibly Force) request again.
        try {
          await refreshData();
        } catch {
          // the list refreshes on its next load
        }
      } catch (error: unknown) {
        toast.update(toastId, {
          variant: 'error',
          title: t('kb.toasts.reindexError'),
          description: getUserFacingErrorMessage(error, t('kb.toasts.reindexErrorDescription')),
          action: {
            label: t('kb.toasts.retry'),
            icon: 'refresh',
            onClick: () => {
              toast.dismiss(toastId);
              void executeReindex(item, depth, statusFilters);
            },
          },
        });
      }
    },
    [refreshData, t],
  );

  const proceedWithReindex = useCallback(
    async (
      item: KnowledgeBaseItem | KnowledgeHubNode | AllRecordItem,
      statusFilters?: string[],
    ) => {
      const hubItem = item as KnowledgeHubNode;
      const reindexNode = getReindexNodeFromHubItem({
        nodeType: hubItem.nodeType,
        indexingStatus: hubItem.indexingStatus,
        hasChildren: hubItem.hasChildren,
        connector: hubItem.connector,
        subType: hubItem.subType,
      });

      if (statusFilters?.length) {
        await executeReindex(item, FOLDER_REINDEX_DEPTH, statusFilters);
        return;
      }

      if (needsReindexScopeModal(reindexNode)) {
        setReindexScopePending({
          item: hubItem,
          primaryLabelKey: getPrimaryReindexMenuLabelKey(reindexNode),
        });
        return;
      }

      const depth = supportsBulkReindex(reindexNode) ? FOLDER_REINDEX_DEPTH : REINDEX_SELF_DEPTH;
      await executeReindex(item, depth);
    },
    [executeReindex],
  );

  const handleReindexClick = useCallback(
    async (
      item: KnowledgeBaseItem | KnowledgeHubNode | AllRecordItem,
      statusFilters?: string[],
    ) => {
      const hubItem = item as KnowledgeHubNode;
      const reindexNode = getReindexNodeFromHubItem({
        nodeType: hubItem.nodeType,
        indexingStatus: hubItem.indexingStatus,
        hasChildren: hubItem.hasChildren,
        connector: hubItem.connector,
        subType: hubItem.subType,
      });

      if (isRecordReindexBlocked(reindexNode)) {
        setBlockedReindexConnector(reindexNode.connector);
        setBlockedReindexNodeType(reindexNode.nodeType);
        setIsReindexBlockedOpen(true);
        return;
      }

      if (requiresForceReindexConfirmation(reindexNode, statusFilters)) {
        setForceReindexPending({ item: hubItem, statusFilters });
        return;
      }

      await proceedWithReindex(item, statusFilters);
    },
    [proceedWithReindex],
  );

  // Bridge: consume pending sidebar actions (reindex/delete/create-collection) and open corresponding dialogs
  useEffect(() => {
    if (!pendingSidebarAction) return;
    if (pendingSidebarAction.type === 'create-collection') {
      setCreateFolderContext({ type: 'collection' });
      setIsCreateFolderDialogOpen(true);
    } else {
      const {
        type,
        nodeId,
        nodeName,
        nodeType,
        rootKbId,
        statusFilters,
        indexingStatus,
        hasChildren,
        connector,
        subType,
      } = pendingSidebarAction;
      if (type === 'reindex') {
        void handleReindexClick(
          {
            id: nodeId,
            name: nodeName,
            nodeType,
            indexingStatus,
            hasChildren,
            connector,
            subType,
          } as KnowledgeHubNode,
          statusFilters,
        );
      } else if (type === 'delete') {
        setItemToDelete({ id: nodeId, name: nodeName, nodeType, rootKbId });
        setIsDeleteDialogOpen(true);
      }
    }
    clearPendingSidebarAction();
  }, [pendingSidebarAction, clearPendingSidebarAction, handleReindexClick]);

  const handleForceReindexConfirm = useCallback(async () => {
    if (!forceReindexPending) return;
    const pending = forceReindexPending;
    setIsReindexSubmitting(true);
    try {
      await proceedWithReindex(pending.item, pending.statusFilters);
    } finally {
      setIsReindexSubmitting(false);
      setForceReindexPending(null);
    }
  }, [forceReindexPending, proceedWithReindex]);

  const handleReindexScopeConfirm = useCallback(
    async (depth: number) => {
      if (!reindexScopePending) return;
      setIsReindexSubmitting(true);
      try {
        await executeReindex(reindexScopePending.item, depth);
        setReindexScopePending(null);
      } finally {
        setIsReindexSubmitting(false);
      }
    },
    [reindexScopePending, executeReindex],
  );

  // Handle move - opens the move folder sidebar
  const handleMoveClick = useCallback((item: KnowledgeBaseItem) => {
    if (!canEditCollection) return;
    setItemToMove(item);
    setIsMoveDialogOpen(true);
  }, [canEditCollection]);

  // Handle move dialog open/close with state reset
  const handleMoveDialogOpenChange = useCallback((isOpen: boolean) => {
    setIsMoveDialogOpen(isOpen);
    if (!isOpen) {
      setMoveDialogLoadingIds(new Set());
    }
  }, []);

  // Handle node expansion in move dialog - lazy load folder children
  // The move dialog has no "load more", so it reads every page of a folder's
  // children (up to the loader's bound) through the same loader the sidebar
  // uses; the sidebar tree and this dialog share that list.
  const handleMoveDialogExpand = useCallback(async (nodeId: string) => {
    const nodeType = (useKnowledgeBaseStore.getState().nodes.find((n) => n.id === nodeId)?.nodeType ??
      'folder') as NodeType;
    try {
      setMoveDialogLoadingIds((prev) => new Set(prev).add(nodeId));
      await openFolderChildren(nodeId, nodeType, { until: () => false });
    } catch (error) {
      console.error('Failed to expand node in move dialog', { nodeId, error });
    } finally {
      setMoveDialogLoadingIds((prev) => {
        const next = new Set(prev);
        next.delete(nodeId);
        return next;
      });
    }
  }, []);

  // Handle move confirmation
  const handleMoveConfirm = useCallback(
    async (newParentId: string) => {
      if (!itemToMove || !selectedKbId) return;
      const from = searchParams.get('nodeId');

      setIsMoving(true);

      try {
        // Call move API
        await KnowledgeBaseApi.moveItem(
          selectedKbId,
          itemToMove.id,
          newParentId
        );
        if (from && from !== newParentId) {
          movedOutRef.current.set(itemToMove.id, { from, until: Date.now() + 10_000 });
          const shown = useKnowledgeBaseStore.getState().tableData;
          if (shown) setTableData(withoutMovedOut(shown, from));
        }

        // Show success toast
        toast.success('Item moved successfully', {
          description: `"${itemToMove.name}" has been moved`,
        });

        // Close dialog and reset
        setIsMoveDialogOpen(false);
        setItemToMove(null);

        // Refresh both sidebar and table to reflect the move
        await refreshData();

      } catch (error: unknown) {
        console.error('Failed to move item:', error);

        toastApiFailure(error, t('kb.toasts.moveError'), t('kb.toasts.moveErrorDescription'));
      } finally {
        setIsMoving(false);
      }
    },
    [itemToMove, selectedKbId, refreshData, searchParams, setTableData, withoutMovedOut, t]
  );

  // Handle replace - opens the replace file dialog
  const handleReplaceClick = useCallback((item: KnowledgeHubNode) => {
    if (!canEditCollection) return;
    setItemToReplace(item);
    setIsReplaceDialogOpen(true);
  }, [canEditCollection]);

  // Handle replace confirmation
  const handleReplaceConfirm = useCallback(
    async (item: KnowledgeHubNode, newFile: File) => {
      setIsReplacing(true);

      try {
        // Call API to replace the file
        await KnowledgeBaseApi.replaceRecord(
          item.id,
          newFile,
          item.name,
          (progress) => {
            console.log(`Upload progress: ${progress}%`);
          }
        );

        // Show success toast
        toast.success('File replaced successfully', {
          description: `"${item.name}" has been replaced with "${newFile.name}"`,
        });

        // Close dialog
        setIsReplaceDialogOpen(false);
        setItemToReplace(null);

        // Refresh both sidebar and table to show updated file metadata
        await refreshData();
      } catch (error: unknown) {
        console.error('Failed to replace file:', error);
        // An open dialog blocks every click on the setup card.
        if (missingSetupOf(error)) {
          setIsReplaceDialogOpen(false);
          setItemToReplace(null);
        }

        toastApiFailure(error, t('kb.toasts.replaceError'), t('kb.toasts.replaceErrorDescription'));
      } finally {
        setIsReplacing(false);
      }
    },
    [refreshData, t]
  );

  // Handle download
  const handleDownload = useCallback(async (item: KnowledgeBaseItem | KnowledgeHubNode | AllRecordItem) => {
    try {
      await KnowledgeBaseApi.streamDownloadRecord(item.id, item.name);
    } catch (error: unknown) {
      toastApiFailure(error, t('kb.toasts.downloadError'), t('kb.toasts.downloadErrorDescription'));
    }
  }, [t]);

  // Handle delete — reuses the same confirmation dialog/dispatcher as the
  // sidebar delete flow (handleSidebarDeleteConfirm) instead of a separate path.
  const handleDelete = useCallback((item: KnowledgeBaseItem) => {
    if (!canDeleteCollection) return;
    const isHubNode = 'nodeType' in item && 'origin' in item;
    let nodeType: NodeType | undefined;
    if (isHubNode) {
      const hubNode = item as unknown as KnowledgeHubNode;
      if (hubNode.nodeType === 'record') nodeType = 'record';
      else if (hubNode.nodeType === 'folder' || hubNode.nodeType === 'recordGroup') nodeType = 'folder';
      else if (hubNode.nodeType === 'app') nodeType = 'app';
    } else {
      nodeType = item.type === 'folder' ? 'folder' : 'record';
    }
    setItemToDelete({
      id: item.id,
      name: item.name,
      nodeType,
      rootKbId: selectedKbId || undefined,
    });
    setIsDeleteDialogOpen(true);
  }, [selectedKbId, canDeleteCollection]);

  // ========================================
  // Sidebar Action Handlers
  // ========================================

  // Sidebar: Delete confirm handler
  const handleSidebarDeleteConfirm = useCallback(async () => {
    if (!itemToDelete) return;
    const deletedId = itemToDelete.id;
    const deletedNodeType = itemToDelete.nodeType;
    const kind =
      deletedNodeType === 'folder' ? 'folder' : deletedNodeType === 'record' ? 'file' : 'collection';
    setIsDeleting(true);
    try {
      await KnowledgeBaseApi.deleteNode({
        nodeId: deletedId,
        nodeType: deletedNodeType,
        rootKbId: itemToDelete.rootKbId,
      });
    } catch (error: unknown) {
      // The delete is quiet: the server's reason (a ProcessedError's `message`) goes under the title. A refusal
      // raised here before any request (an unknown node type) names ids, so it gets the generic line instead.
      const title =
        kind === 'folder'
          ? t('kb.toasts.deleteFolderError')
          : kind === 'file'
            ? t('kb.toasts.deleteFileError')
            : t('kb.toasts.deleteCollectionError');
      toastApiFailure(isProcessedError(error) ? error : null, title);
      setIsDeleting(false);
      return;
    }
    toast.success(`"${itemToDelete.name}" deleted successfully`);
    setIsDeleteDialogOpen(false);
    setItemToDelete(null);
    try {
      await refreshDataAfterDelete([deletedId]);
    } catch (error: unknown) {
      console.error('Failed to refresh after delete:', error);
      toast.warning("Couldn't update the list", {
        description: `The ${kind} was deleted, but the list didn't refresh. Refresh the page to see the latest list.`,
      });
    } finally {
      setIsDeleting(false);
    }
  }, [itemToDelete, refreshDataAfterDelete, t]);

  // Handle create sub-folder from move dialog
  // ========================================
  // Bulk Selection Actions
  // ========================================

  // Every bulk action works on the rows ticked on any page, not only the one on screen.
  const tickedRows = useTickedRows<KbTableItem>(
    isAllRecordsMode ? allRecordsItems : tableItems,
    isAllRecordsMode ? selectedRecords : selectedItems
  );
  const selectedCount = tickedRows.length;
  // The bar offers Delete only when every ticked row may be deleted, as each row's menu does.
  const bulkDeleteDenied = !canDeleteCollection || !tickedRows.every(canDeleteKbTableItem);
  const bulkDeleteNeedsCollection =
    !selectedKbId && tickedRows.some((row) => needsCollectionContext(row, 'delete'));

  // Handle deselect all
  const handleDeselectAll = useCallback(() => {
    if (isAllRecordsMode) {
      clearRecordSelection();
    } else {
      clearSelection();
    }
  }, [isAllRecordsMode, clearRecordSelection, clearSelection]);

  // Open a new chat scoped to the ticked rows; nothing is sent until the user asks.
  const handleBulkChat = useCallback(() => {
    const selectedNodes = tickedRows.map(toPendingChatNode);
    if (selectedNodes.length === 0) return;
    if (selectedNodes.length > MAX_SELECTED_NODES) {
      toast.error(t('kb.chatSelectionLimit', { max: MAX_SELECTED_NODES }));
      return;
    }
    usePendingChatStore.getState().setPending({
      message: '',
      pageContext: { selectedNodes },
      referrerPage: '/knowledge-base',
    });
    router.push('/chat');
  }, [tickedRows, router, t]);

  // Handle bulk reindex
  const handleBulkReindex = useCallback(async () => {
    const items = tickedRows.map(item => {
      const hubItem = ('nodeType' in item) ? (item as KnowledgeHubNode) : undefined;
      return {
        id: item.id,
        name: item.name,
        nodeType: hubItem?.nodeType,
        connector: hubItem?.connector,
        subType: hubItem?.subType,
      };
    });
    const blockedItem = items.find(isRecordReindexBlocked);
    if (blockedItem) {
      setBlockedReindexConnector(blockedItem.connector);
      setBlockedReindexNodeType(blockedItem.nodeType);
      setIsReindexBlockedOpen(true);
      return;
    }
    await bulkReindexSelected(items, refreshData);
  }, [tickedRows, bulkReindexSelected, refreshData]);

  // Handle bulk delete click (opens dialog)
  const handleBulkDeleteClick = useCallback(() => {
    if (bulkDeleteDenied) return;
    setIsBulkDeleteDialogOpen(true);
  }, [bulkDeleteDenied]);

  // Handle bulk delete confirm
  const handleBulkDeleteConfirm = useCallback(async () => {
    setIsBulkDeleting(true);
    try {
      const items = tickedRows.map(item => {
        // Determine node type
        const isKnowledgeHubNodeItem = 'nodeType' in item && 'origin' in item;
        let nodeType: 'kb' | 'app' | 'folder' | 'record' = 'record';
        if (isKnowledgeHubNodeItem) {
          const hubNode = item as KnowledgeHubNode;
          if (hubNode.nodeType === 'kb' || hubNode.nodeType === 'app') nodeType = 'app';
          else if (['folder', 'recordGroup'].includes(hubNode.nodeType)) nodeType = 'folder';
        } else if ('type' in item && (item as KnowledgeBaseItem).type === 'folder') {
          nodeType = 'folder';
        }

        return {
          id: item.id,
          name: item.name,
          nodeType,
          kbId: selectedKbId || undefined,
        };
      });

      await bulkDeleteSelected(items, refreshDataAfterDelete);
      setIsBulkDeleteDialogOpen(false);
    } finally {
      setIsBulkDeleting(false);
    }
  }, [tickedRows, selectedKbId, bulkDeleteSelected, refreshDataAfterDelete]);

  // Derive current title based on mode. A search keeps the scope's name, so the
  // chat box still says what it searches ("Ask about Docs", not "Ask about Results").
  const currentTitle = useMemo(() => {
    if (isAllRecordsMode) {
      if (allRecordsSidebarSelection.type === 'collection') {
        return allRecordsSidebarSelection.name;
      } else if (allRecordsSidebarSelection.type === 'connector') {
        return allRecordsSidebarSelection.itemName || allRecordsSidebarSelection.connectorType;
      } else if (allRecordsSidebarSelection.type === 'explorer') {
        return allRecordsTableData?.currentNode?.name || t('nav.allRecords');
      }
      return t('nav.allRecords');
    }
    return tableData?.currentNode?.name || t('nav.collections');
  }, [
    isAllRecordsMode,
    allRecordsSidebarSelection,
    tableData,
    allRecordsTableData?.currentNode?.name,
    t,
  ]);

  const chatScopeNode = useMemo((): MentionNode | null => {
    if (isAllRecordsMode) {
      const nodeId = searchParams.get('nodeId');
      const nodeType = searchParams.get('nodeType');
      const current = allRecordsTableData?.currentNode;
      if (nodeId && nodeType && current?.name && current.id === nodeId) {
        return {
          id: nodeId,
          name: current.name,
          nodeType: current.nodeType || nodeType,
          connector: connectorOfCurrentNode(current),
        };
      }
      if (allRecordsSidebarSelection.type === 'collection') {
        return {
          id: allRecordsSidebarSelection.id,
          name: allRecordsSidebarSelection.name,
          nodeType: 'kb',
          connector: '',
        };
      }
      if (allRecordsSidebarSelection.type === 'connector' && allRecordsSidebarSelection.itemId) {
        return {
          id: allRecordsSidebarSelection.itemId,
          name: allRecordsSidebarSelection.itemName || allRecordsSidebarSelection.connectorType,
          nodeType: 'app',
          connector: allRecordsSidebarSelection.connectorType,
        };
      }
      return null;
    }
    const current = tableData?.currentNode;
    if (!current?.id || !current.name) return null;
    return {
      id: current.id,
      name: current.name,
      nodeType: current.nodeType,
      connector: connectorOfCurrentNode(current),
    };
  }, [
    isAllRecordsMode,
    searchParams,
    allRecordsTableData?.currentNode,
    allRecordsSidebarSelection,
    tableData?.currentNode,
  ]);

  // All Records mode: Prepend "All Records" root breadcrumb
  const allRecordsBreadcrumbs = useMemo<Breadcrumb[]>(() => {
    const rootCrumb: Breadcrumb = {
      id: 'all-records-root',
      name: t('nav.allRecords'),
      nodeType: 'all-records',
    };
    const apiBreadcrumbs = allRecordsTableData?.breadcrumbs || [];
    return [rootCrumb, ...apiBreadcrumbs];
  }, [allRecordsTableData?.breadcrumbs, t]);

  // The connector being browsed in All Records, at any depth; collections have no sync to show.
  const browsedConnector = useMemo(() => {
    if (!isAllRecordsMode) return null;
    const crumb = allRecordsTableData?.breadcrumbs?.find((b) => b.nodeType === 'app');
    return crumb && !isKbCollectionsHubApp(crumb) ? crumb : null;
  }, [isAllRecordsMode, allRecordsTableData?.breadcrumbs]);

  // Dialogs drawn from a value stay a moment after it clears, so they close with their animation.
  const deleteShown = useLingeringValue(itemToDelete);
  const reindexShown = useLingeringValue(reindexScopePending);
  const previewShown = useLingeringValue(previewFile);

  // Refused as too large, so nothing is known of the open node: search it, but offer nothing that acts on it.
  const nodeUnread = !isAllRecordsMode && !!nodeId && collectionRefused && !tableData;

  return (
    <Flex style={{ height: '100%', width: '100%' }} onDragOver={handleFileDrag} onDrop={handleFileDrag}>
      {/* Main Content */}
      <Flex
        direction="column"
        style={{
          flex: 1,
          height: '100%',
          overflow: 'hidden',
          position: 'relative',
        }}
      >
        {/* KB Header - mode-aware; shown in collections mode when browsing a node,
            listing all collections, or when filters/search are active (even with 0 results). A view refused
            as too large keeps it: its message says to search. */}
        {(isAllRecordsMode
          ? (allRecordsBreadcrumbs && allRecordsBreadcrumbs.length > 0)
          : ((nodeId && (tableData?.breadcrumbs || collectionRefused)) ||
            (!nodeId &&
              hasCollections &&
              ((tableData?.items?.length ?? 0) > 0 || hasActiveFilters || hasSearchQuery || isSearchOpen)))) && (
          <>
            <Header
              pageViewMode={pageViewMode}
              breadcrumbs={isAllRecordsMode ? allRecordsBreadcrumbs : tableData?.breadcrumbs}
              currentTitle={currentTitle}
              onBreadcrumbClick={handleBreadcrumbClick}
              onInfoClick={handleFolderInfoClick}
              onFind={handleFind}
              onRefresh={handleRefresh}
              showIndexingStatus={showCollectionIndexingStatus}
              onIndexingStatusClick={handleCollectionIndexingStatusClick}
              isSearchActive={isSearchOpen && !!(isAllRecordsMode ? allRecordsSearchQuery : searchQuery)?.trim()}
              // Collections mode only props
              onCreateFolder={isAllRecordsMode || !canAddFolderHere || nodeUnread ? undefined : handleCreateFolder}
              onUpload={isAllRecordsMode || !selectedKbId || nodeUnread ? undefined : handleUpload}
              onShare={shareAdapter && isSelectedKbOwner ? handleShare : undefined}
              onPublish={canPublishSelectedKb && !nodeUnread ? () => setIsPublicationsOpen(true) : undefined}
              // Locked only when nothing it offers is allowed: no create here, and no upload (which needs an open collection).
              createPermissionDenied={!isAllRecordsMode && !canCreateHere && (!selectedKbId || !canEditCollection)}
              folderPermissionDenied={!isAllRecordsMode && !canCreateHere}
              uploadPermissionDenied={!isAllRecordsMode && !canEditCollection}
              sharePermissionDenied={Boolean(shareAdapter && isSelectedKbOwner && !canShareCollection)}
              sharedMembers={sharedMembers}
              onRename={
                !isAllRecordsMode &&
                nodeId &&
                tableData?.permissions?.canEdit !== false &&
                canEditCollection
                  ? handleBreadcrumbRename
                  : undefined
              }
            />

            {/* Search Bar - shown when Find is clicked */}
            {isSearchOpen && (
              <SearchBar
                value={isAllRecordsMode ? allRecordsSearchQuery : searchQuery}
                onChange={handleSearchChange}
                onClose={handleSearchClose}
                placeholder="eg: Sales Docs"
              />
            )}

            {browsedConnector && (
              <ConnectorSyncStatus connectorId={browsedConnector.id} source={browsedConnector.name} />
            )}

            {/* KB Filter Bar - mode-aware */}
            <FilterBar pageViewMode={pageViewMode} />
          </>
        )}

        {/* Sources still being prepared are left off All Records and named on every page: say so, so the list does not look complete. */}
        {isAllRecordsMode && (allRecordsTableData?.notReady?.length ?? 0) > 0 && (
          <Flex role="status" px="4" py="2">
            <Text size="2" color="gray">{t('kb.sourcesNotReady', { count: allRecordsTableData?.notReady?.length ?? 0 })}</Text>
          </Flex>
        )}

        {/* Judged on the listing on screen and the filters it was asked for, never on one still loading. */}
        {isAllRecordsMode && !isLoadingAllRecordsTable && allRecordsAnswered &&
          listsFewerThanOverview(overviewCount, allRecordsAnswered.filter, allRecordsAnswered.searchQuery, allRecordsTableData?.pagination) && (
          <Flex role="status" px="4" py="2">
            <Text size="2" color="gray">{t('kb.fewerThanOverview')}</Text>
          </Flex>
        )}

        {/* A source still being prepared has nothing to list yet: say so instead of an empty list; the page asks again by itself. */}
        {(isAllRecordsMode ? allRecordsTableData : tableData)?.preparing && (
          <Flex role="status" px="4" py="2">
            <Text size="2" color="gray">{t('kb.sourcePreparing')}</Text>
          </Flex>
        )}

        {/* Data Table - shows appropriate items based on mode */}
        <KbDataTable
          items={isAllRecordsMode ? allRecordsItems : tableItems}
          isLoading={isAllRecordsMode ? isLoadingAllRecordsTable : isLoadingTableData}
          isRefreshing={isRefreshing}
          keepRows={((isAllRecordsMode ? allRecordsTableData : tableData)?.currentNode?.id ?? null) === searchParams.get('nodeId')}
          error={
            isAllRecordsMode
              ? allRecordsTableError
              : (tableDataError ?? (showCollectionsListError ? t('kb.collectionsLoadFailed', { action: t('action.tryAgain') }) : null))
          }
          // The refusal counts only with its own error: the list of collections can fail for another reason once the refused view is left.
          errorRetryable={!(isAllRecordsMode ? allRecordsRefused : collectionRefused && tableDataError !== null)}
          preparing={!!(isAllRecordsMode ? allRecordsTableData : tableData)?.preparing}
          pagination={isAllRecordsMode ? allRecordsTableData?.pagination : tableData?.pagination}
          permissions={isAllRecordsMode ? allRecordsTableData?.permissions : tableData?.permissions}
          currentNodeName={isAllRecordsMode ? currentTitle : tableData?.currentNode?.name}
          pageViewMode={pageViewMode}
          showSourceColumn={isAllRecordsMode}
          hasActiveFilters={hasActiveFilters}
          hasAuthorFilter={!!(isAllRecordsMode ? allRecordsFilter.authorIds : filter.authorIds)?.length}
          hasModifierFilter={!!(isAllRecordsMode ? allRecordsFilter.modifierIds : filter.modifierIds)?.length}
          hasSearchQuery={hasSearchQuery}
          onClearSearch={handleSearchClose}
          extrasRefreshKey={extrasRefreshKey}
          hasCollections={hasCollections}
          onRefresh={() => { void (showCollectionsListError ? fetchAppNodesCollections() : handleRefresh()); }}
          onCursorChange={(cursor, direction) => {
            // A cursor carries the filters of the list it came from. While a list for other filters or another search is on its way, the
            // arrows still hold the old list's cursors: following one would show unfiltered rows under the new filter.
            const now = useKnowledgeBaseStore.getState();
            const typed = isAllRecordsMode ? now.allRecordsSearchQuery : now.searchQuery;
            const searched = isAllRecordsMode ? debouncedAllRecordsSearchQuery : debouncedSearchQuery;
            const loading = isAllRecordsMode ? now.isLoadingAllRecordsTable : now.isLoadingTableData;
            if (loading || (typed.length < 2 ? '' : typed) !== searched) return;
            if (!isAllRecordsMode) {
              setCollectionsCursor(cursor);
              return;
            }
            const nt = searchParams.get('nodeType') ?? undefined;
            const nid = searchParams.get('nodeId') ?? undefined;
            if (cursor) {
              // Mark it seen first so the cursor effect does not fetch again.
              prevAllRecordsCursorRef.current = cursor;
              useKnowledgeBaseStore.getState().setAllRecordsCursor(cursor);
              void fetchAllRecordsTableData(nt, nid);
              return;
            }
            // hasNext without a cursor: setting null does not change the position, so the effect never fetches.
            if (direction !== 'next' && direction !== 'prev') return;
            const pag = useKnowledgeBaseStore.getState().allRecordsTableData?.pagination;
            const limit = Math.max(1, pag?.limit || 1);
            const current = pag?.page && pag.page > 0
              ? pag.page
              : Math.floor(((pag?.startIndex ?? 1) - 1) / limit) + 1;
            const target = direction === 'next' ? current + 1 : Math.max(1, current - 1);
            void fetchAllRecordsTableData(nt, nid, target > 1 ? target : undefined);
          }}
          onLimitChange={(limit) => {
            if (isAllRecordsMode) {
              setAllRecordsLimit(limit);
            } else {
              setCollectionsLimit(limit);
            }
          }}
          onItemClick={handleItemClick}
          onPreview={handlePreviewFile}
          onGoToParent={handleGoToParent}
          onRename={!isAllRecordsMode ? handleRename : undefined}
          onReindex={handleReindexClick}
          onReplace={
            !isAllRecordsMode
              ? (item) => handleReplaceClick(item as KnowledgeHubNode)
              : undefined
          }
          onMove={!isAllRecordsMode ? handleMoveClick : undefined}
          onDelete={!isAllRecordsMode ? handleDelete : undefined}
          onDownload={handleDownload}
          onCreateFolder={!isAllRecordsMode && canCreateHere && canAddFolderHere ? handleCreateFolder : undefined}
          onUpload={!isAllRecordsMode && canEditCollection && selectedKbId ? handleUpload : undefined}
          onGoToCollection={handleGoToCollection}
          refreshData={refreshDataAfterDelete}
          hasCollectionContext={Boolean(selectedKbId)}
        />

        {/* Rows in the All Records "All" and connector views are whole sources: they
            can scope a chat but are not reindexed from here. */}
        <SelectionActionBar
          selectedCount={selectedCount}
          onDeselectAll={handleDeselectAll}
          onChat={handleBulkChat}
          onReindex={
            isAllRecordsMode &&
            (allRecordsSidebarSelection.type === 'all' || allRecordsSidebarSelection.type === 'connector')
              ? undefined
              : handleBulkReindex
          }
          onDelete={!isAllRecordsMode && !bulkDeleteNeedsCollection ? handleBulkDeleteClick : undefined}
          deletePermissionDenied={bulkDeleteDenied}
          pageViewMode={isAllRecordsMode ? 'all-records' : 'collections'}
          selectedItems={tickedRows}
          onChanged={refreshData}
        />

        {selectedCount === 0 && (
          <>
            {/* The chat composer's own column (its width and 16px side gutter) so the dock, once open, lines up with
                it; it sits above the pagination row. */}
            <Flex
              justify="center"
              className="chat-column-gutter"
              style={{
                ...chatContentColumnStyle(),
                paddingLeft: undefined,
                paddingRight: undefined,
                position: 'absolute',
                bottom: 'var(--space-9)',
                left: '50%',
                transform: 'translateX(-50%)',
                zIndex: 20,
                pointerEvents: 'none',
                // Comes back after the selection tray has slid away, instead of under it
                animation: 'side-panel-fade-in var(--motion-control) var(--motion-ease) 120ms backwards',
              }}
            >
              <ChatWidgetWrapper
                currentTitle={currentTitle}
                selectedKbId={selectedKbId}
                isAllRecordsMode={isAllRecordsMode}
                scopeNode={chatScopeNode}
              />
            </Flex>
          </>
        )}
      </Flex>

      {/* Force reindex confirmation (table, grid, and sidebar) */}
      <ConfirmationDialog
        open={forceReindexPending !== null}
        onOpenChange={(open) => {
          if (!open && !isReindexSubmitting) setForceReindexPending(null);
        }}
        title={t('forceReindexConfirm.title', { defaultValue: 'Start force reindex?' })}
        message={t('forceReindexConfirm.message', {
          defaultValue:
            'This re-indexes the document from scratch and may incur extra cost. Use this when search results are stale, or the document is not searchable even after indexing is complete.',
        })}
        confirmLabel={t('forceReindexConfirm.confirm', { defaultValue: 'Confirm' })}
        cancelLabel={t('common.cancel', { defaultValue: 'Cancel' })}
        confirmVariant="primary"
        isLoading={isReindexSubmitting}
        onConfirm={() => void handleForceReindexConfirm()}
      />

      <ReindexBlockedDialog
        open={isReindexBlockedOpen}
        onOpenChange={setIsReindexBlockedOpen}
        connector={blockedReindexConnector}
        nodeType={blockedReindexNodeType}
      />

      {reindexShown.value && (
        <ReindexScopeDialog
          open={reindexShown.open}
          onOpenChange={(open) => {
            if (!open && !isReindexSubmitting) setReindexScopePending(null);
          }}
          itemName={reindexShown.value.item.name}
          primaryLabelKey={reindexShown.value.primaryLabelKey}
          onConfirm={handleReindexScopeConfirm}
          isSubmitting={isReindexSubmitting}
        />
      )}

      {deleteShown.value && (
        <DeleteConfirmationDialog
          open={isDeleteDialogOpen && deleteShown.open}
          onOpenChange={(open) => {
            setIsDeleteDialogOpen(open);
            if (!open) setItemToDelete(null);
          }}
          onConfirm={handleSidebarDeleteConfirm}
          itemName={deleteShown.value.name}
          itemType={
            deleteShown.value.nodeType === 'folder'
              ? 'folder'
              : deleteShown.value.nodeType === 'record'
                ? 'record'
                : 'KB'
          }
          isDeleting={isDeleting}
        />
      )}

      {/* Collections-only dialogs */}
      {!isAllRecordsMode && (
        <>
          {/* Move Folder Sidebar */}
          <MoveFolderSidebar
            open={isMoveDialogOpen}
            onOpenChange={handleMoveDialogOpenChange}
            currentFolderId={storeFolderId}
            collectionTree={moveCollectionTree}
            itemToMoveId={itemToMove?.id}
            onMove={handleMoveConfirm}
            isMoving={isMoving}
            onExpand={handleMoveDialogExpand}
            loadingNodeIds={moveDialogLoadingIds}
          />

          {/* Create Folder Dialog */}
          <CreateFolderDialog
            open={isCreateFolderDialogOpen}
            onOpenChange={setIsCreateFolderDialogOpen}
            onSubmit={handleCreateFolderSubmit}
            isCreating={isCreatingFolder}
            isCollection={createFolderContext?.type === 'collection'}
            parentFolderName={createFolderContext?.parentName}
            validateName={validateCreateName}
          />

          {/* Upload Data Sidebar */}
          <UploadDataSidebar
            open={isUploadSidebarOpen}
            onOpenChange={setIsUploadSidebarOpen}
            onSave={handleUploadSubmit}
            isSaving={isUploading}
            remainingFolderLevels={remainingFolderLevels}
            maxFolderDepth={maxFolderDepth}
            droppedItems={droppedItems}
            extras={uploadExtras.panel}
          />

          {/* Replace File Dialog */}
          <ReplaceFileDialog
            open={isReplaceDialogOpen}
            onOpenChange={setIsReplaceDialogOpen}
            item={itemToReplace}
            onReplace={handleReplaceConfirm}
            isReplacing={isReplacing}
          />
        </>
      )}

      {/* File Preview - Sidebar Mode */}
      {previewShown.value && previewMode === 'sidebar' && (
        <FilePreviewSidebar
          key={previewTabRequest.n}
          defaultTab={previewTabRequest.tab}
          open={previewShown.open}
          source={isAllRecordsMode ? 'all-records' : 'collections'}
          file={{
            id: previewShown.value.id,
            name: previewShown.value.name,
            url: previewShown.value.url,
            blob: previewShown.value.blob,
            rangeSource: previewShown.value.rangeSource,
            type: previewShown.value.type,
            size: previewShown.value.size,
            ...(previewShown.value.webUrl ? { webUrl: previewShown.value.webUrl } : {}),
            previewRenderable: previewShown.value.previewRenderable,
          }}
          isLoading={previewShown.value.isLoading}
          error={previewShown.value.error}
          recordDetails={previewShown.value.recordDetails}
          onChat={handlePreviewChat}
          onToggleFullscreen={() => setPreviewMode('fullscreen')}
          onOpenChange={(open) => {
            if (!open) {
              releasePreviewLease();
              setPreviewFile(null);
            }
          }}
        />
      )}

      {/* File Preview - Fullscreen Mode */}
      {previewFile && previewMode === 'fullscreen' && (
        <FilePreviewFullscreen
          source={isAllRecordsMode ? 'all-records' : 'collections'}
          file={{
            id: previewFile.id,
            name: previewFile.name,
            url: previewFile.url,
            blob: previewFile.blob,
            rangeSource: previewFile.rangeSource,
            type: previewFile.type,
            size: previewFile.size,
            ...(previewFile.webUrl ? { webUrl: previewFile.webUrl } : {}),
            previewRenderable: previewFile.previewRenderable,
          }}
          isLoading={previewFile.isLoading}
          error={previewFile.error}
          recordDetails={previewFile.recordDetails}
          onChat={handlePreviewChat}
          onExitFullscreen={() => setPreviewMode('sidebar')}
          onClose={() => {
            releasePreviewLease();
            setPreviewFile(null);
          }}
        />
      )}

      {/* Bulk Delete Confirmation Dialog */}
      <BulkDeleteConfirmationDialog
        open={isBulkDeleteDialogOpen}
        onOpenChange={setIsBulkDeleteDialogOpen}
        onConfirm={handleBulkDeleteConfirm}
        itemCount={selectedCount}
        isDeleting={isBulkDeleting}
      />

      {/* Folder Details Sidebar */}
      <FolderDetailsSidebar
        open={isFolderDetailsOpen}
        onOpenChange={setIsFolderDetailsOpen}
        node={detailsNode}
        tableData={isAllRecordsMode ? allRecordsTableData : tableData}
      />

      {/* Share Sidebar */}
      {canManageSelectedKbSharing && shareAdapter && (
        <ShareSidebar
          open={isShareSidebarOpen}
          onOpenChange={setIsShareSidebarOpen}
          adapter={shareAdapter}
          onShareSuccess={() => {
            // Re-fetch permissions to update avatar stack
            shareAdapter.getSharedMembers().then((members) => {
              setSharedMembers(
                members.map((m) => ({
                  id: m.id,
                  name: m.name,
                  avatarUrl: m.avatarUrl,
                  type: m.type,
                }))
              );
            }).catch(() => {
              // Access may have been revoked — clear stale members silently
              setSharedMembers([]);
            });
          }}
        />
      )}

      {canPublishSelectedKb && selectedNode?.nodeId && (
        <PublicationsPanel
          open={isPublicationsOpen}
          onOpenChange={setIsPublicationsOpen}
          kbId={selectedNode.nodeId}
          kbName={collectionStatsTarget?.name ?? currentTitle ?? ''}
        />
      )}

      {/* Collection Stats Panel */}
      <CollectionStatsPanel />
    </Flex>
  );
}

export default function KnowledgeBasePage() {
  return (
    <ServiceGate services={['query', 'connector']}>
      <Suspense>
        <KnowledgeBasePageContent />
      </Suspense>
    </ServiceGate>
  );
}
