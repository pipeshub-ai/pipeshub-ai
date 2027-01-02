'use client';

import { create } from 'zustand';
import { devtools } from 'zustand/middleware';
import { immer } from 'zustand/middleware/immer';
import { enableMapSet } from 'immer';
import { refusalMessage } from '@/lib/api/api-error';
import { i18n } from '@/lib/i18n';
import { categorizeNode, mergeChildrenIntoTree } from './utils/tree-builder';
import type { SidebarNodeChildrenPaginationMeta } from './utils/sidebar-child-pagination-meta';

/**
 * Default page size for KB and all-records pagination. Shared across store
 * initial state and page-level effects so they stay in sync.
 */
export const DEFAULT_PAGE_SIZE = 50;

import type {
  KnowledgeBase,
  KnowledgeBaseItem,
  FolderTreeNode,
  KnowledgeBaseFilter,
  SortConfig,
  ViewMode,
  KnowledgeHubNode,
  NodeType,
  CategorizedNodes,
  KnowledgeHubApiResponse,
  // All Records types
  PageViewMode,
  AllRecordItem,
  Connector,
  EnhancedFolderTreeNode,
  AllRecordsSidebarSelection,
  AllRecordsFilter,
  AllRecordsSortConfig,
  AllRecordsPagination,
} from './types';

// Enable Immer support for Map and Set
enableMapSet();

interface KnowledgeBaseState {
  // Data
  knowledgeBases: KnowledgeBase[];
  currentKnowledgeBase: KnowledgeBase | null;
  items: KnowledgeBaseItem[];
  folderTree: FolderTreeNode[];
  selectedItems: Set<string>;

  // Navigation
  currentFolderId: string | null;
  breadcrumbs: { id: string; name: string }[];

  // UI State
  viewMode: ViewMode;
  filter: KnowledgeBaseFilter;
  sort: SortConfig;
  searchQuery: string;
  expandedFolders: Record<string, boolean>;

  // Loading states
  isLoading: boolean;
  isLoadingItems: boolean;
  error: string | null;

  // Node management
  nodes: KnowledgeHubNode[];
  categorizedNodes: CategorizedNodes | null;
  loadingNodeIds: Set<string>;
  nodeChildrenCache: Map<string, KnowledgeHubNode[]>;
  /** Lazy sidebar children under any non-root parent (folder, kb, recordGroup, …); keyed by parent id */
  nodeChildrenPagination: Map<string, SidebarNodeChildrenPaginationMeta>;
  /** Per-parent “load more” in flight for {@link nodeChildrenPagination} */
  loadingNodeChildrenMoreIds: Set<string>;

  // Table data from new endpoint
  tableData: KnowledgeHubApiResponse | null;
  isLoadingTableData: boolean;
  tableDataError: string | null;

  // Currently selected node in sidebar (for table data fetching)
  selectedNode: {
    nodeType: string;
    nodeId: string;
  } | null;

  // Collections mode pagination
  collectionsPagination: AllRecordsPagination;

  // ========================================
  // All Records Mode State
  // ========================================

  // Current page view mode
  currentViewMode: PageViewMode;

  // All Records data
  allRecords: AllRecordItem[]; // DEPRECATED - will be removed
  connectors: Connector[]; // DEPRECATED - will be removed
  appNodes: KnowledgeHubNode[]; // Flat list of app nodes (each becomes own section)
  appChildrenCache: Map<string, KnowledgeHubNode[]>; // Cache for app children
  /** Where the root app list resumes (getNavigationNodes); null before first page */
  appRootListPagination: { hasNext: boolean; nextCursor: string | null } | null;
  /** The root app list could not be read, so an empty list does not mean there are none */
  appRootListFailed: boolean;
  /** Where each app's direct children resume (getNodeChildren with parent app) */
  appChildrenPagination: Map<string, { hasNext: boolean; nextCursor: string | null }>;
  /** True while a "load more" for root app list is in flight */
  loadingRootAppListMore: boolean;
  /** Nested sidebar trees for non-KB apps (All Records), keyed by app id — mirrors categorizedNodes for KB */
  connectorAppTrees: Map<string, EnhancedFolderTreeNode[]>;
  loadingAppIds: Set<string>; // Track which apps are loading children

  // All Records navigation (for drill-down)
  allRecordsNavigationStack: Array<{
    nodeType: string;
    nodeId: string;
    nodeName: string;
  }>;

  // All Records table data (from API)
  allRecordsTableData: KnowledgeHubApiResponse | null;
  isLoadingAllRecordsTable: boolean;
  allRecordsTableError: string | null;

  // All Records selection
  allRecordsSidebarSelection: AllRecordsSidebarSelection;
  selectedRecords: Set<string>;

  // All Records UI state
  expandedSections: Set<string>; // 'collections', 'slack', 'google-drive', 'jira'
  allRecordsFilter: AllRecordsFilter;
  allRecordsSort: AllRecordsSortConfig;
  allRecordsSearchQuery: string;

  // All Records pagination
  allRecordsPagination: AllRecordsPagination;

  // All Records loading states (deprecated fields)
  isLoadingAllRecords: boolean;
  isLoadingConnectors: boolean;
  isLoadingFlatCollections: boolean;
  allRecordsError: string | null;

  // Refresh state
  isRefreshing: boolean;

  // Delete state
  deletingNodeIds: Set<string>;

  // Sidebar → Page action bridge (for dialogs rendered in page.tsx)
  pendingSidebarAction:
    | {
        type: 'reindex' | 'delete';
        nodeId: string;
        nodeName: string;
        nodeType?: NodeType;
        rootKbId?: string;
        statusFilters?: string[];
        indexingStatus?: string | null;
        hasChildren?: boolean;
        connector?: string;
        subType?: string;
      }
    | { type: 'create-collection' }
    | null;

  // Collection stats panel
  collectionStatsPanel: {
    open: boolean;
    collectionId: string | null;
    collectionName: string | null;
  };
  collectionStats: Record<string, import('@/app/(main)/workspace/connectors/types').ConnectorStatsResponse['data']>;
  collectionStatsLoading: boolean;

}

interface KnowledgeBaseActions {
  // Data actions
  setKnowledgeBases: (knowledgeBases: KnowledgeBase[]) => void;
  setCurrentKnowledgeBase: (kb: KnowledgeBase | null) => void;
  setItems: (items: KnowledgeBaseItem[]) => void;
  setFolderTree: (tree: FolderTreeNode[]) => void;

  // Selection actions
  selectItem: (id: string) => void;
  deselectItem: (id: string) => void;
  selectAllItems: () => void;
  clearSelection: () => void;
  toggleItemSelection: (id: string) => void;

  // Navigation actions
  setCurrentFolderId: (folderId: string | null) => void;
  setBreadcrumbs: (breadcrumbs: { id: string; name: string }[]) => void;

  // UI actions
  setViewMode: (mode: ViewMode) => void;
  setFilter: (filter: Partial<KnowledgeBaseFilter>) => void;
  hydrateFilter: (filter: KnowledgeBaseFilter) => void;
  clearFilter: () => void;
  setSort: (sort: SortConfig) => void;
  setSearchQuery: (query: string) => void;
  toggleFolderExpanded: (folderId: string) => void;
  expandFolderExclusive: (folderId: string) => void;

  // Loading actions
  setLoading: (loading: boolean) => void;
  setLoadingItems: (loading: boolean) => void;
  setError: (error: string | null) => void;

  // Node actions
  setNodes: (nodes: KnowledgeHubNode[]) => void;
  addNodes: (nodes: KnowledgeHubNode[]) => void;
  setCategorizedNodes: (categorized: CategorizedNodes) => void;
  setNodeLoading: (nodeId: string, loading: boolean) => void;
  cacheNodeChildren: (parentId: string, children: KnowledgeHubNode[]) => void;
  clearNodeCacheEntries: (nodeIds: string[]) => void;
  purgeDeletedIdsFromSidebarChildrenCaches: (deletedIds: string[]) => void;
  reMergeCachedChildrenIntoTree: () => void;
  setNodeChildrenPagination: (parentId: string, meta: SidebarNodeChildrenPaginationMeta | null) => void;
  setLoadingNodeChildrenMore: (parentId: string, loading: boolean) => void;

  // Table data actions
  setTableData: (data: KnowledgeHubApiResponse | null) => void;
  /** Shows a rename in the open table, header, breadcrumbs and chat scope before the next reload. */
  applyNodeRename: (nodeId: string, newName: string) => void;
  setIsLoadingTableData: (loading: boolean) => void;
  setTableDataError: (error: string | null) => void;
  setSelectedNode: (node: { nodeType: string; nodeId: string } | null) => void;
  clearTableData: () => void;

  // Collections pagination actions
  setCollectionsPagination: (pagination: AllRecordsPagination) => void;
  setCollectionsCursor: (cursor: string | null) => void;
  setCollectionsLimit: (limit: number) => void;

  // ========================================
  // All Records Mode Actions
  // ========================================

  // View mode
  setCurrentViewMode: (mode: PageViewMode) => void;

  // All Records data
  setAllRecords: (records: AllRecordItem[]) => void;
  setConnectors: (connectors: Connector[]) => void;
  setAppNodes: (nodes: KnowledgeHubNode[]) => void;
  appendAppNodes: (appNodes: KnowledgeHubNode[]) => void;
  setAppRootListPagination: (p: { hasNext: boolean; nextCursor: string | null } | null) => void;
  setAppRootListFailed: (failed: boolean) => void;
  setAppChildPagination: (appId: string, p: { hasNext: boolean; nextCursor: string | null }) => void;
  setLoadingRootAppListMore: (loading: boolean) => void;
  cacheAppChildren: (appId: string, children: KnowledgeHubNode[]) => void;
  setConnectorAppTree: (appId: string, tree: EnhancedFolderTreeNode[]) => void;
  mergeConnectorAppTreeChildren: (
    appId: string,
    parentId: string,
    children: KnowledgeHubNode[],
    effectiveHasChildFolders?: boolean
  ) => void;
  setAppLoading: (appId: string, loading: boolean) => void;

  // All Records selection
  setAllRecordsSidebarSelection: (selection: AllRecordsSidebarSelection) => void;
  selectRecord: (id: string) => void;
  deselectRecord: (id: string) => void;
  selectAllRecords: () => void;
  clearRecordSelection: () => void;
  toggleRecordSelection: (id: string) => void;

  // All Records UI
  toggleSection: (sectionId: string) => void;
  setSectionExpanded: (sectionId: string, expanded: boolean) => void;
  setAllRecordsFilter: (filter: Partial<AllRecordsFilter>) => void;
  hydrateAllRecordsFilter: (filter: AllRecordsFilter) => void;
  clearAllRecordsFilter: () => void;
  setAllRecordsSort: (sort: AllRecordsSortConfig) => void;
  setAllRecordsSearchQuery: (query: string) => void;

  // All Records pagination
  setAllRecordsPagination: (pagination: AllRecordsPagination) => void;
  setAllRecordsCursor: (cursor: string | null) => void;
  setAllRecordsLimit: (limit: number) => void;

  // All Records loading
  setLoadingAllRecords: (loading: boolean) => void;
  setLoadingConnectors: (loading: boolean) => void;
  setLoadingFlatCollections: (loading: boolean) => void;
  setAllRecordsError: (error: string | null) => void;

  // All Records navigation stack
  pushNavigation: (node: { nodeType: string; nodeId: string; nodeName: string }) => void;
  popNavigation: () => void;
  clearNavigation: () => void;

  // All Records table data
  setAllRecordsTableData: (data: KnowledgeHubApiResponse | null) => void;
  syncAllRecordsPaginationMeta: (pagination: AllRecordsPagination) => void;
  setIsLoadingAllRecordsTable: (loading: boolean) => void;
  setAllRecordsTableError: (error: string | null) => void;

  // Refresh
  setIsRefreshing: (refreshing: boolean) => void;

  // Delete actions
  deleteNode: (
    nodeId: string,
    nodeType?: NodeType | 'kb' | 'folder' | 'record',
    kbId?: string,
    refreshData?: (deletedIds?: string[]) => Promise<void>
  ) => Promise<void>;
  setIsDeletingNode: (nodeId: string, deleting: boolean) => void;

  // Sidebar → Page action bridge
  setPendingSidebarAction: (
    action:
      | {
          type: 'reindex' | 'delete';
          nodeId: string;
          nodeName: string;
          nodeType?: NodeType;
          rootKbId?: string;
          statusFilters?: string[];
          indexingStatus?: string | null;
          hasChildren?: boolean;
          connector?: string;
          subType?: string;
        }
      | { type: 'create-collection' }
      | null
  ) => void;
  clearPendingSidebarAction: () => void;

  // Collection stats panel actions
  openCollectionStatsPanel: (collectionId: string, collectionName: string) => void;
  closeCollectionStatsPanel: () => void;
  setCollectionStats: (collectionId: string, stats: import('@/app/(main)/workspace/connectors/types').ConnectorStatsResponse['data']) => void;
  setCollectionStatsLoading: (loading: boolean) => void;

  // Bulk actions
  bulkReindexSelected: (
    items: Array<{ id: string; name: string; nodeType?: string; connector?: string; subType?: string }>,
    refreshData?: () => Promise<void>
  ) => Promise<void>;
  bulkDeleteSelected: (
    items: Array<{ id: string; name: string; nodeType: 'kb' | 'app' | 'folder' | 'record'; kbId?: string }>,
    refreshData?: (deletedIds?: string[]) => Promise<void>
  ) => Promise<void>;

  // Reset
  reset: () => void;
}

type KnowledgeBaseStore = KnowledgeBaseState & KnowledgeBaseActions;

const initialState: KnowledgeBaseState = {
  // Collections mode state
  knowledgeBases: [],
  currentKnowledgeBase: null,
  items: [],
  folderTree: [],
  selectedItems: new Set(),
  currentFolderId: null,
  breadcrumbs: [],
  viewMode: 'list',
  filter: {},
  sort: { field: 'updatedAt', order: 'desc' }, // Default to updatedAt desc (matches API default)
  searchQuery: '',
  expandedFolders: {},
  isLoading: false,
  isLoadingItems: false,
  error: null,
  nodes: [],
  categorizedNodes: null,
  loadingNodeIds: new Set(),
  nodeChildrenCache: new Map(),
  nodeChildrenPagination: new Map(),
  loadingNodeChildrenMoreIds: new Set(),
  tableData: null,
  isLoadingTableData: false,
  tableDataError: null,
  selectedNode: null,
  collectionsPagination: {
    cursor: null,
    limit: DEFAULT_PAGE_SIZE,
    totalItems: 0,
    startIndex: 0,
    endIndex: 0,
    hasNext: false,
    hasPrev: false,
    nextCursor: null,
    prevCursor: null,
  },

  // All Records mode state
  currentViewMode: 'collections',
  allRecords: [],
  connectors: [],
  appNodes: [],
  appChildrenCache: new Map(),
  appRootListPagination: null,
  appRootListFailed: false,
  appChildrenPagination: new Map(),
  loadingRootAppListMore: false,
  connectorAppTrees: new Map(),
  loadingAppIds: new Set(),
  allRecordsNavigationStack: [],
  allRecordsTableData: null,
  isLoadingAllRecordsTable: false,
  allRecordsTableError: null,
  allRecordsSidebarSelection: { type: 'all' },
  selectedRecords: new Set(),
  expandedSections: new Set(['collections']), // Collections expanded by default
  allRecordsFilter: {},
  allRecordsSort: { field: 'updatedAt', order: 'desc' },
  allRecordsSearchQuery: '',
  allRecordsPagination: {
    cursor: null,
    limit: DEFAULT_PAGE_SIZE,
    totalItems: 0,
    startIndex: 0,
    endIndex: 0,
    hasNext: false,
    hasPrev: false,
    nextCursor: null,
    prevCursor: null,
  },
  isLoadingAllRecords: false,
  isLoadingConnectors: false,
  isLoadingFlatCollections: false,
  allRecordsError: null,

  // Refresh state
  isRefreshing: false,

  // Delete state
  deletingNodeIds: new Set(),

  // Sidebar → Page action bridge
  pendingSidebarAction: null,

  // Collection stats panel
  collectionStatsPanel: {
    open: false,
    collectionId: null,
    collectionName: null,
  },
  collectionStats: {},
  collectionStatsLoading: false,
};

/**
 * The action already succeeded and its toast is showing; a failed re-fetch
 * must not turn that into "failed" (the next navigation reloads the data).
 */
async function refreshAfterBulkAction(refresh: () => Promise<void> | undefined): Promise<void> {
  try {
    await refresh();
  } catch (refreshError) {
    console.error('Failed to refresh data after bulk action:', refreshError);
  }
}

export const useKnowledgeBaseStore = create<KnowledgeBaseStore>()(
  devtools(
    immer((set, get) => ({
      ...initialState,

      setKnowledgeBases: (knowledgeBases) =>
        set((state) => {
          state.knowledgeBases = knowledgeBases;
        }),

      setCurrentKnowledgeBase: (kb) =>
        set((state) => {
          state.currentKnowledgeBase = kb;
        }),

      setItems: (items) =>
        set((state) => {
          state.items = items;
        }),

      setFolderTree: (tree) =>
        set((state) => {
          state.folderTree = tree;
        }),

      selectItem: (id) =>
        set((state) => {
          state.selectedItems.add(id);
        }),

      deselectItem: (id) =>
        set((state) => {
          state.selectedItems.delete(id);
        }),

      selectAllItems: () =>
        set((state) => {
          state.items.forEach((item) => state.selectedItems.add(item.id));
        }),

      clearSelection: () =>
        set((state) => {
          state.selectedItems.clear();
        }),

      toggleItemSelection: (id) =>
        set((state) => {
          if (state.selectedItems.has(id)) {
            state.selectedItems.delete(id);
          } else {
            state.selectedItems.add(id);
          }
        }),

      setCurrentFolderId: (folderId) =>
        set((state) => {
          state.currentFolderId = folderId;
          state.selectedItems.clear();
        }),

      setBreadcrumbs: (breadcrumbs) =>
        set((state) => {
          state.breadcrumbs = breadcrumbs;
        }),

      setViewMode: (mode) =>
        set((state) => {
          state.viewMode = mode;
        }),

      setFilter: (filter) =>
        set((state) => {
          state.filter = { ...state.filter, ...filter };
          state.collectionsPagination.cursor = null; // Back to the first page on filter change
        }),

      hydrateFilter: (filter) =>
        set((state) => {
          state.filter = filter; // Full replacement, no page reset (for URL hydration)
        }),

      clearFilter: () =>
        set((state) => {
          state.filter = {};
          state.collectionsPagination.cursor = null; // Back to the first page on filter clear
        }),

      setSort: (sort) =>
        set((state) => {
          state.sort = sort;
          // A cursor names a position in one ordering; keeping it across a sort
          // change would resume against an order that no longer applies.
          state.collectionsPagination.cursor = null;
        }),

      setSearchQuery: (query) =>
        set((state) => {
          state.searchQuery = query;
          state.collectionsPagination.cursor = null; // Back to the first page on search
        }),

      toggleFolderExpanded: (folderId) =>
        set((state) => {
          if (state.expandedFolders[folderId]) {
            delete state.expandedFolders[folderId];
          } else {
            state.expandedFolders[folderId] = true;
          }
        }),

      expandFolderExclusive: (folderId) =>
        set((state) => {
          // Helper: collect all descendant IDs from a tree node
          const collectDescendantIds = (nodes: EnhancedFolderTreeNode[]): string[] => {
            const ids: string[] = [];
            for (const node of nodes) {
              ids.push(node.id);
              if (node.children?.length) {
                ids.push(...collectDescendantIds(node.children as EnhancedFolderTreeNode[]));
              }
            }
            return ids;
          };

          // Helper: find the parent's children array (siblings) for a given folderId
          const findSiblings = (
            trees: EnhancedFolderTreeNode[],
            targetId: string
          ): EnhancedFolderTreeNode[] | null => {
            // Check if target is a root node
            for (const node of trees) {
              if (node.id === targetId) return trees;
            }
            // Recurse into children
            for (const node of trees) {
              if (node.children?.length) {
                const found = findSiblings(node.children as EnhancedFolderTreeNode[], targetId);
                if (found) return found;
              }
            }
            return null;
          };

          // Search in both shared and private trees
          const cat = state.categorizedNodes;
          let siblings: EnhancedFolderTreeNode[] | null = null;
          if (cat) {
            siblings = findSiblings(cat.shared, folderId) || findSiblings(cat.private, folderId);
          }

          if (siblings) {
            // Collapse each sibling (except the target) and all their descendants
            for (const sibling of siblings) {
              if (sibling.id !== folderId) {
                delete state.expandedFolders[sibling.id];
                if (sibling.children?.length) {
                  const descendantIds = collectDescendantIds(sibling.children as EnhancedFolderTreeNode[]);
                  for (const id of descendantIds) {
                    delete state.expandedFolders[id];
                  }
                }
              }
            }
          }

          // Expand the target folder
          state.expandedFolders[folderId] = true;
        }),

      setLoading: (loading) =>
        set((state) => {
          state.isLoading = loading;
        }),

      setLoadingItems: (loading) =>
        set((state) => {
          state.isLoadingItems = loading;
        }),

      setError: (error) =>
        set((state) => {
          state.error = error;
        }),

      setNodes: (nodes) =>
        set((state) => {
          state.nodes = nodes;
        }),

      addNodes: (nodes) =>
        set((state) => {
          const existingIds = new Set(state.nodes.map((n) => n.id));
          const newNodes = nodes.filter((n) => !existingIds.has(n.id));
          state.nodes.push(...newNodes);
        }),

      setCategorizedNodes: (categorized) =>
        set((state) => {
          state.categorizedNodes = categorized;
        }),

      setNodeLoading: (nodeId, loading) =>
        set((state) => {
          if (loading) {
            state.loadingNodeIds.add(nodeId);
          } else {
            state.loadingNodeIds.delete(nodeId);
          }
        }),

      cacheNodeChildren: (parentId, children) =>
        set((state) => {
          state.nodeChildrenCache.set(parentId, children);
        }),

      clearNodeCacheEntries: (nodeIds) =>
        set((state) => {
          for (const id of nodeIds) {
            state.nodeChildrenCache.delete(id);
            state.nodeChildrenPagination.delete(id);
            state.loadingNodeChildrenMoreIds.delete(id);
          }
        }),

      purgeDeletedIdsFromSidebarChildrenCaches: (deletedIds) =>
        set((state) => {
          const idSet = new Set(deletedIds.filter(Boolean));
          if (idSet.size === 0) return;

          for (const id of idSet) {
            state.nodeChildrenCache.delete(id);
            state.nodeChildrenPagination.delete(id);
            state.loadingNodeChildrenMoreIds.delete(id);
            delete state.expandedFolders[id];
          }

          for (const [parentId, children] of Array.from(state.nodeChildrenCache.entries())) {
            const next = children.filter((c) => !idSet.has(c.id));
            if (next.length !== children.length) {
              if (next.length === 0) {
                state.nodeChildrenCache.delete(parentId);
                delete state.expandedFolders[parentId];
              } else {
                state.nodeChildrenCache.set(parentId, next);
              }
            }
          }
        }),

      setNodeChildrenPagination: (parentId, meta) =>
        set((state) => {
          if (meta == null) {
            state.nodeChildrenPagination.delete(parentId);
          } else {
            state.nodeChildrenPagination.set(parentId, meta);
          }
        }),

      setLoadingNodeChildrenMore: (parentId, loading) =>
        set((state) => {
          if (loading) {
            state.loadingNodeChildrenMoreIds.add(parentId);
          } else {
            state.loadingNodeChildrenMoreIds.delete(parentId);
          }
        }),

      reMergeCachedChildrenIntoTree: () =>
        set((state) => {
          if (!state.categorizedNodes) return;

          for (const [parentId, cachedChildren] of Array.from(state.nodeChildrenCache.entries())) {
            if (state.expandedFolders[parentId] && cachedChildren.length > 0) {
              const parentNode = state.nodes.find(n => n.id === parentId);
              if (parentNode) {
                const section = categorizeNode(parentNode);
                state.categorizedNodes[section] = mergeChildrenIntoTree(
                  state.categorizedNodes[section],
                  parentId,
                  cachedChildren
                );
              }
            }
          }
        }),

      setTableData: (data) =>
        set((state) => {
          state.tableData = data;
        }),

      applyNodeRename: (nodeId, newName) =>
        set((state) => {
          for (const data of [state.tableData, state.allRecordsTableData]) {
            if (!data) continue;
            if (data.currentNode?.id === nodeId) data.currentNode.name = newName;
            if (data.parentNode?.id === nodeId) data.parentNode.name = newName;
            for (const crumb of data.breadcrumbs ?? []) {
              if (crumb.id === nodeId) crumb.name = newName;
            }
            for (const item of data.items ?? []) {
              if (item.id === nodeId) item.name = newName;
            }
          }
          const selection = state.allRecordsSidebarSelection;
          if (selection?.type === 'collection' && selection.id === nodeId) {
            selection.name = newName;
          }
          // The sidebar trees also feed the duplicate-name check, which must see
          // the new name even when the tree refresh after a rename fails.
          const renameInTree = (tree: FolderTreeNode[]): void => {
            for (const node of tree) {
              if (node.id === nodeId) node.name = newName;
              if (node.children?.length) renameInTree(node.children);
            }
          };
          if (state.categorizedNodes) {
            renameInTree(state.categorizedNodes.shared);
            renameInTree(state.categorizedNodes.private);
          }
          for (const node of state.nodes) {
            if (node.id === nodeId) node.name = newName;
          }
        }),

      setIsLoadingTableData: (loading) =>
        set((state) => {
          state.isLoadingTableData = loading;
        }),

      setTableDataError: (error) =>
        set((state) => {
          state.tableDataError = error;
        }),

      setSelectedNode: (node) =>
        set((state) => {
          state.selectedNode = node;
        }),

      clearTableData: () =>
        set((state) => {
          state.tableData = null;
          state.tableDataError = null;
          state.selectedNode = null;
        }),

      setCollectionsPagination: (pagination) =>
        set((state) => {
          state.collectionsPagination = pagination;
        }),

      setCollectionsCursor: (cursor) =>
        set((state) => {
          // Only the position moves. The flags and indices belong to the
          // response and are set when it arrives — guessing them here would
          // briefly show a page whose footer disagrees with its rows.
          state.collectionsPagination.cursor = cursor;
        }),

      setCollectionsLimit: (limit) =>
        set((state) => {
          state.collectionsPagination.limit = limit;
          // A cursor is tied to the page size it was issued for.
          state.collectionsPagination.cursor = null;
        }),

      // ========================================
      // All Records Mode Actions
      // ========================================

      setCurrentViewMode: (mode) =>
        set((state) => {
          state.currentViewMode = mode;
        }),

      setAllRecords: (records) =>
        set((state) => {
          state.allRecords = records;
          // This deprecated setter holds a client-side list, which is the whole
          // result: there is nothing to page to.
          state.allRecordsPagination.totalItems = records.length;
          state.allRecordsPagination.startIndex = records.length > 0 ? 1 : 0;
          state.allRecordsPagination.endIndex = records.length;
          state.allRecordsPagination.hasNext = false;
          state.allRecordsPagination.hasPrev = false;
          state.allRecordsPagination.nextCursor = null;
          state.allRecordsPagination.prevCursor = null;
        }),

      setConnectors: (connectors) =>
        set((state) => {
          state.connectors = connectors;
        }),

      setAppNodes: (nodes) =>
        set((state) => {
          state.appNodes = nodes;
        }),

      // Append like chat `CollectionsTab.loadMoreApps`: strict API page order at the end (no re-sort).
      appendAppNodes: (newAppNodes) =>
        set((state) => {
          const existingIds = new Set(state.appNodes.map((n) => n.id));
          const toAdd = newAppNodes.filter((n) => n.nodeType === 'app' && !existingIds.has(n.id));
          if (toAdd.length === 0) return;
          state.appNodes = [...state.appNodes, ...toAdd];
        }),

      setAppRootListPagination: (p) =>
        set((state) => {
          state.appRootListPagination = p;
        }),

      setAppRootListFailed: (failed) =>
        set((state) => {
          state.appRootListFailed = failed;
        }),

      setAppChildPagination: (appId, p) =>
        set((state) => {
          state.appChildrenPagination.set(appId, p);
        }),

      setLoadingRootAppListMore: (loading) =>
        set((state) => {
          state.loadingRootAppListMore = loading;
        }),

      cacheAppChildren: (appId, children) =>
        set((state) => {
          state.appChildrenCache.set(appId, children);
        }),

      setConnectorAppTree: (appId, tree) =>
        set((state) => {
          state.connectorAppTrees.set(appId, tree);
        }),

      mergeConnectorAppTreeChildren: (appId, parentId, children, effectiveHasChildFolders) =>
        set((state) => {
          const existing = state.connectorAppTrees.get(appId);
          if (!existing) return;
          const merged = mergeChildrenIntoTree(existing, parentId, children, effectiveHasChildFolders);
          state.connectorAppTrees.set(appId, merged);
        }),

      setAppLoading: (appId, loading) =>
        set((state) => {
          if (loading) {
            state.loadingAppIds.add(appId);
          } else {
            state.loadingAppIds.delete(appId);
          }
        }),

      setAllRecordsSidebarSelection: (selection) =>
        set((state) => {
          state.allRecordsSidebarSelection = selection;
          state.selectedRecords.clear();
          // Only reset pagination when explicitly switching to a different parent (not during auto-expansion sync)
          if (selection.type !== 'explorer') {
            state.allRecordsPagination.cursor = null;
          }
        }),

      selectRecord: (id) =>
        set((state) => {
          state.selectedRecords.add(id);
        }),

      deselectRecord: (id) =>
        set((state) => {
          state.selectedRecords.delete(id);
        }),

      selectAllRecords: () =>
        set((state) => {
          const items = state.allRecordsTableData?.items ?? state.allRecords;
          items.forEach((record) => state.selectedRecords.add(record.id));
        }),

      clearRecordSelection: () =>
        set((state) => {
          state.selectedRecords.clear();
        }),

      toggleRecordSelection: (id) =>
        set((state) => {
          if (state.selectedRecords.has(id)) {
            state.selectedRecords.delete(id);
          } else {
            state.selectedRecords.add(id);
          }
        }),

      toggleSection: (sectionId) =>
        set((state) => {
          if (state.expandedSections.has(sectionId)) {
            state.expandedSections.delete(sectionId);
          } else {
            state.expandedSections.add(sectionId);
          }
        }),

      setSectionExpanded: (sectionId, expanded) =>
        set((state) => {
          if (expanded) {
            state.expandedSections.add(sectionId);
          } else {
            state.expandedSections.delete(sectionId);
          }
        }),

      setAllRecordsFilter: (filter) =>
        set((state) => {
          state.allRecordsFilter = { ...state.allRecordsFilter, ...filter };
          state.allRecordsPagination.cursor = null;
        }),

      hydrateAllRecordsFilter: (filter) =>
        set((state) => {
          state.allRecordsFilter = filter; // Full replacement, no page reset (for URL hydration)
        }),

      clearAllRecordsFilter: () =>
        set((state) => {
          state.allRecordsFilter = {};
          state.allRecordsPagination.cursor = null;
        }),

      setAllRecordsSort: (sort) =>
        set((state) => {
          state.allRecordsSort = sort;
          state.allRecordsPagination.cursor = null;
        }),

      setAllRecordsSearchQuery: (query) =>
        set((state) => {
          state.allRecordsSearchQuery = query;
          state.allRecordsPagination.cursor = null;
        }),

      setAllRecordsPagination: (pagination) =>
        set((state) => {
          state.allRecordsPagination = pagination;
        }),

      setAllRecordsCursor: (cursor) =>
        set((state) => {
          state.allRecordsPagination.cursor = cursor;
        }),

      setAllRecordsLimit: (limit) =>
        set((state) => {
          state.allRecordsPagination.limit = limit;
          state.allRecordsPagination.cursor = null;
        }),

      setLoadingAllRecords: (loading) =>
        set((state) => {
          state.isLoadingAllRecords = loading;
        }),

      setLoadingConnectors: (loading) =>
        set((state) => {
          state.isLoadingConnectors = loading;
        }),

      setLoadingFlatCollections: (loading) =>
        set((state) => {
          state.isLoadingFlatCollections = loading;
        }),

      setAllRecordsError: (error) =>
        set((state) => {
          state.allRecordsError = error;
        }),

      // All Records navigation stack
      pushNavigation: (node) =>
        set((state) => {
          state.allRecordsNavigationStack.push(node);
        }),

      popNavigation: () =>
        set((state) => {
          state.allRecordsNavigationStack.pop();
        }),

      clearNavigation: () =>
        set((state) => {
          state.allRecordsNavigationStack = [];
        }),

      // All Records table data
      setAllRecordsTableData: (data) =>
        set((state) => {
          state.allRecordsTableData = data;
        }),

      // Sync only derived pagination metadata from API response (totalItems, totalPages, hasNext, hasPrev).
      // Does NOT overwrite page/limit — those are the source of truth from user actions.
      syncAllRecordsPaginationMeta: (pagination: AllRecordsPagination) =>
        set((state) => {
          // Everything the response decided. `cursor` is deliberately left
          // alone: it is the position the user asked for, and overwriting it
          // from a response would fight the fetch effect that watches it.
          state.allRecordsPagination.totalItems = pagination.totalItems;
          state.allRecordsPagination.startIndex = pagination.startIndex;
          state.allRecordsPagination.endIndex = pagination.endIndex;
          state.allRecordsPagination.hasNext = pagination.hasNext;
          state.allRecordsPagination.hasPrev = pagination.hasPrev;
          state.allRecordsPagination.nextCursor = pagination.nextCursor;
          state.allRecordsPagination.prevCursor = pagination.prevCursor;
        }),

      setIsLoadingAllRecordsTable: (loading) =>
        set((state) => {
          state.isLoadingAllRecordsTable = loading;
        }),

      setAllRecordsTableError: (error) =>
        set((state) => {
          state.allRecordsTableError = error;
        }),

      setIsRefreshing: (refreshing) =>
        set((state) => {
          state.isRefreshing = refreshing;
        }),

      deleteNode: async (nodeId, nodeType, kbId, refreshData) => {
        const { KnowledgeBaseApi } = await import('./api');
        const { toast } = await import('@/lib/store/toast-store');

        set((state) => {
          state.deletingNodeIds.add(nodeId);
        });

        try {
          // Delegate to centralized deleteNode API method
          await KnowledgeBaseApi.deleteNode({
            nodeId,
            nodeType,
            rootKbId: kbId,
          });

          // Remove the node from state
          set((state) => {
            // Remove from table data
            if (state.tableData?.items) {
              state.tableData.items = state.tableData.items.filter((item) => item.id !== nodeId);
            }

            // Remove from all records table data
            if (state.allRecordsTableData?.items) {
              state.allRecordsTableData.items = state.allRecordsTableData.items.filter(
                (item) => item.id !== nodeId
              );
            }

            // Remove from nodes
            state.nodes = state.nodes.filter((node) => node.id !== nodeId);

            // Clear selection
            state.selectedItems.delete(nodeId);
            state.selectedRecords.delete(nodeId);

            state.deletingNodeIds.delete(nodeId);
          });

          // Optimistic sidebar update: clears the node immediately for callers that
          // don't supply a refreshData callback. When refreshData IS supplied it resolves
          // to refreshDataAfterDelete, which also purges — the second call is a no-op.
          get().purgeDeletedIdsFromSidebarChildrenCaches([nodeId]);

          // Show success toast immediately
          toast.success('Deleted successfully', {
            description: `The ${nodeType === 'kb' || nodeType === 'app' ? 'knowledge base' : nodeType === 'folder' ? 'collection' : 'file'} has been deleted.`,
          });

          // Orchestrate refresh: Re-fetch sidebar and content data
          // This happens after toast, errors are logged but don't affect user feedback
          if (refreshData) {
            refreshData([nodeId]).catch((refreshError) => {
              console.error('Failed to refresh data after deletion:', refreshError);
            });
          }
        } catch (error: unknown) {
          set((state) => {
            state.deletingNodeIds.delete(nodeId);
          });

          const [{ toastApiFailure }, { isProcessedError }] = await Promise.all([
            import('@/lib/api/error-toast'),
            import('@/lib/api/api-error'),
          ]);
          // Only the server's reason: a refusal our own code raised before any request names ids.
          toastApiFailure(
            isProcessedError(error) ? error : null,
            i18n.t('kb.toasts.deleteError'),
            i18n.t('kb.toasts.deleteErrorDescription'),
          );

          throw error;
        }
      },

      setIsDeletingNode: (nodeId, deleting) =>
        set((state) => {
          if (deleting) {
            state.deletingNodeIds.add(nodeId);
          } else {
            state.deletingNodeIds.delete(nodeId);
          }
        }),

      setPendingSidebarAction: (action) =>
        set((state) => {
          state.pendingSidebarAction = action;
        }),

      clearPendingSidebarAction: () =>
        set((state) => {
          state.pendingSidebarAction = null;
        }),

      // Collection stats panel actions
      openCollectionStatsPanel: (collectionId, collectionName) =>
        set((state) => {
          state.collectionStatsPanel = {
            open: true,
            collectionId,
            collectionName,
          };
        }),

      closeCollectionStatsPanel: () =>
        set((state) => {
          state.collectionStatsPanel = {
            open: false,
            collectionId: null,
            collectionName: null,
          };
        }),

      setCollectionStats: (collectionId, stats) =>
        set((state) => {
          state.collectionStats[collectionId] = stats;
        }),

      setCollectionStatsLoading: (loading) =>
        set((state) => {
          state.collectionStatsLoading = loading;
        }),

      bulkReindexSelected: async (items, refreshData) => {
        const { KnowledgeBaseApi } = await import('./api');
        const { toast } = await import('@/lib/store/toast-store');

        const toastId = toast.loading(`Re-indexing ${items.length} items...`, {
          icon: 'lap_timer',
        });

        try {
          const results = await KnowledgeBaseApi.bulkReindex(
            items.map(i => ({ id: i.id, nodeType: i.nodeType, connector: i.connector, subType: i.subType }))
          );
          const successCount = results.filter(r => r.status === 'fulfilled').length;
          const failCount = results.filter(r => r.status === 'rejected').length;

          if (failCount === 0) {
            toast.update(toastId, {
              variant: 'success',
              title: `Successfully reindexed ${successCount} items`,
            });
          } else {
            toast.update(toastId, {
              variant: 'warning',
              title: `Reindexed ${successCount} items, ${failCount} failed`,
              // A refusal only an admin can lift says what to do next; no other failure has words for the reader here.
              description: results
                .map((r) => (r.status === 'rejected' ? refusalMessage(r.reason) : undefined))
                .find((m) => m !== undefined),
            });
          }

          // Clear selection after bulk action
          set((state) => {
            state.selectedItems.clear();
            state.selectedRecords.clear();
          });

          await refreshAfterBulkAction(() => refreshData?.());
        } catch (error: unknown) {
          toast.update(toastId, {
            variant: 'error',
            title: i18n.t('kb.toasts.bulkReindexError'),
            description: (error as Error).message,
          });
          throw error;
        }
      },

      bulkDeleteSelected: async (items, refreshData) => {
        const { KnowledgeBaseApi } = await import('./api');
        const { toast } = await import('@/lib/store/toast-store');

        // Mark all as deleting
        set((state) => {
          items.forEach(item => state.deletingNodeIds.add(item.id));
        });

        const toastId = toast.loading(`Deleting ${items.length} items...`);

        try {
          const results = await KnowledgeBaseApi.bulkDelete(items);
          const successCount = results.filter(r => r.status === 'fulfilled').length;
          const failCount = results.filter(r => r.status === 'rejected').length;

          if (failCount === 0) {
            toast.update(toastId, {
              variant: 'success',
              title: `Successfully deleted ${successCount} items`,
            });
          } else {
            // Name what was kept, and say why when the server refused it.
            const failedNames = items.filter((_, i) => results[i].status === 'rejected').map((item) => item.name);
            const refused = results.every((r) => {
              if (r.status !== 'rejected') return true;
              const err = r.reason as { statusCode?: number; response?: { status?: number } };
              return (err?.statusCode ?? err?.response?.status) === 403;
            });
            const firstNames = failedNames.slice(0, 3).join(', ');
            const names = failedNames.length > 3
              ? i18n.t('kb.toasts.bulkDeleteNames', { names: firstNames, count: failedNames.length - 3 })
              : firstNames;
            toast.update(toastId, {
              variant: successCount === 0 ? 'error' : 'warning',
              title: successCount === 0
                ? i18n.t('kb.toasts.bulkDeleteNone', { count: failCount })
                : i18n.t('kb.toasts.bulkDeletePartial', { deleted: successCount, failed: failCount }),
              description: i18n.t(refused ? 'kb.toasts.bulkDeleteRefused' : 'kb.toasts.bulkDeleteKept', { names }),
            });
          }

          const successfulIds = items
            .filter((_, i) => results[i].status === 'fulfilled')
            .map((item) => item.id);
          const deleted = new Set(successfulIds);

          // Clear selection and deleting state, and drop the deleted rows here
          // rather than relying on the best-effort refresh (as deleteNode does).
          set((state) => {
            items.forEach(item => {
              state.deletingNodeIds.delete(item.id);
              state.selectedItems.delete(item.id);
              state.selectedRecords.delete(item.id);
            });
            if (state.tableData?.items) {
              state.tableData.items = state.tableData.items.filter((item) => !deleted.has(item.id));
            }
            if (state.allRecordsTableData?.items) {
              state.allRecordsTableData.items = state.allRecordsTableData.items.filter(
                (item) => !deleted.has(item.id)
              );
            }
            state.nodes = state.nodes.filter((node) => !deleted.has(node.id));
          });

          // Optimistic sidebar update for callers without a refreshData callback.
          // When refreshData resolves to refreshDataAfterDelete the second purge is a no-op.
          if (successfulIds.length > 0) {
            get().purgeDeletedIdsFromSidebarChildrenCaches(successfulIds);
          }

          await refreshAfterBulkAction(() => refreshData?.(successfulIds));
        } catch (error: unknown) {
          // Clear deleting state on error
          set((state) => {
            items.forEach(item => state.deletingNodeIds.delete(item.id));
          });

          toast.update(toastId, {
            variant: 'error',
            title: i18n.t('kb.toasts.bulkDeleteError'),
            description: (error as Error).message,
          });
          throw error;
        }
      },

      reset: () => set(initialState),
    })),
    { name: 'KnowledgeBaseStore' }
  )
);

// Selectors - Collections mode
export const selectKnowledgeBases = (state: KnowledgeBaseStore) => state.knowledgeBases;
export const selectCurrentKnowledgeBase = (state: KnowledgeBaseStore) => state.currentKnowledgeBase;
export const selectItems = (state: KnowledgeBaseStore) => state.items;
export const selectSelectedItems = (state: KnowledgeBaseStore) => state.selectedItems;
export const selectViewMode = (state: KnowledgeBaseStore) => state.viewMode;
export const selectIsLoading = (state: KnowledgeBaseStore) => state.isLoading;
export const selectFilter = (state: KnowledgeBaseStore) => state.filter;

// Selectors - All Records mode
export const selectCurrentViewMode = (state: KnowledgeBaseStore) => state.currentViewMode;
export const selectAllRecords = (state: KnowledgeBaseStore) => state.allRecords;
export const selectConnectors = (state: KnowledgeBaseStore) => state.connectors;
export const selectAppNodes = (state: KnowledgeBaseStore) => state.appNodes;
export const selectAppChildrenCache = (state: KnowledgeBaseStore) => state.appChildrenCache;
export const selectLoadingAppIds = (state: KnowledgeBaseStore) => state.loadingAppIds;
export const selectAllRecordsSidebarSelection = (state: KnowledgeBaseStore) =>
  state.allRecordsSidebarSelection;
export const selectSelectedRecords = (state: KnowledgeBaseStore) => state.selectedRecords;
export const selectExpandedSections = (state: KnowledgeBaseStore) => state.expandedSections;
export const selectAllRecordsFilter = (state: KnowledgeBaseStore) => state.allRecordsFilter;
export const selectAllRecordsSort = (state: KnowledgeBaseStore) => state.allRecordsSort;
export const selectAllRecordsSearchQuery = (state: KnowledgeBaseStore) =>
  state.allRecordsSearchQuery;
export const selectAllRecordsPagination = (state: KnowledgeBaseStore) =>
  state.allRecordsPagination;
export const selectIsLoadingAllRecords = (state: KnowledgeBaseStore) => state.isLoadingAllRecords;
export const selectIsLoadingConnectors = (state: KnowledgeBaseStore) => state.isLoadingConnectors;
export const selectAllRecordsError = (state: KnowledgeBaseStore) => state.allRecordsError;

// Selectors - Available Filters (from API response)
export const selectAvailableFilters = (state: KnowledgeBaseStore) =>
  state.tableData?.filters?.available;
export const selectAllRecordsAvailableFilters = (state: KnowledgeBaseStore) =>
  state.allRecordsTableData?.filters?.available;
