// Knowledge Base API - Action Operations (CRUD)

import type { AxiosRequestConfig } from 'axios';
import { isTransientError, parseRetryAfter } from '@/lib/api/api-error';
import { isSessionReconnecting } from '@/lib/api/refresh-retry';
import { knowledgeHubBrowseRoute, type KnowledgeHubViewer } from './knowledge-hub-viewer';
import { asArray } from '@/lib/utils/safe';
import { PEOPLE_LOOKUP_LIMIT } from '@/app/(main)/chat/types';
import { apiClient, type ProcessedError } from '@/lib/api';
import { onSessionEnd } from '@/lib/api/session-cache';
import { listedWith, type Listed } from '@/lib/api/sources-left-out';
import { streamSSEUpload, type SSEEvent } from '@/lib/api/streaming';
import type {
  KnowledgeHubApiResponse,
  KnowledgeHubPerson,
  NodeType,
  KnowledgeHubQueryParams,
  RecordDetailsResponse,
} from './types';
import { getOrgIdFromToken, getUserIdFromToken } from '@/lib/utils/jwt';
import { useAuthStore } from '@/config';
import { selectRecordPreviewCacheEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { evictRecordContent } from '@/lib/record-content';
import { mintGrant, connectorLabel, type Grant } from '@/lib/record-content/grant';
import { FOLDER_REINDEX_DEPTH } from './constants';
import { DEFAULT_PAGE_SIZE } from './store';
import { isKbCollectionsHubApp } from './utils/all-records-transformer';
import { getReindexNodeFromHubItem, isKbCollectionNode } from './utils/reindex-label';
import { normalizeKbId } from './utils/resolve-root-kb-id';
import { isElectron } from '@/lib/electron';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';
import { quietRejectedCursor } from './utils/cursor-recovery';
import { ConnectorsApi } from '../workspace/connectors/api';
import type { ReindexStage } from '../workspace/connectors/types';
import { recordStep } from '@/app/(main)/components/getting-started/store';

const BASE_URL = '/api/v1/knowledgeBase';

/** A 422 (view too large to list) and a 503 (busy, retried by the page) are explained in the All Records table, not in a toast. */
function quietListingRefusals(cursor: string | null | undefined, quietBadRequest = false) {
  const quietCursor = quietRejectedCursor(cursor);
  // A listing narrowed by an edition's extra parameters explains its refusals itself, so its 400 is quiet too.
  return (error: ProcessedError) =>
    error.statusCode === 422 || error.statusCode === 503 || (quietBadRequest && error.statusCode === 400) || quietCursor(error);
}

/** How often a listing answered 503 (the database briefly unavailable or busy) is asked again before the failure is shown. */
export const BUSY_RETRIES = 3;
const DEFAULT_BUSY_WAIT_S = 5;
const DOWNLOAD_LINK_TIMEOUT_MS = 15_000;
/** Every delete is a transaction of its own: a large selection sent at once would keep everyone else waiting. */
const BULK_DELETE_CONCURRENCY = 5;

/**
 * A Knowledge Hub read that the server answers 503 is asked again by itself, after the seconds its Retry-After asked for,
 * up to `retries` times; only the last answer can toast. The All Records table counts down on screen instead, so its
 * reads (`quietRefusals`, `getAllRootItems`) are not retried here.
 */
async function getRetryingBusy<T>(url: string, config: AxiosRequestConfig, retries = BUSY_RETRIES) {
  const quiet = config.suppressErrorToast;
  for (let tries = 0; ; tries += 1) {
    const last = tries >= retries;
    try {
      return await apiClient.get<T>(url, last ? config : {
        ...config,
        suppressErrorToast: (e: ProcessedError) => e.statusCode === 503 || (typeof quiet === 'function' ? quiet(e) : !!quiet),
      });
    } catch (error) {
      const busy = (error as ProcessedError | undefined)?.statusCode === 503;
      if (last || !busy || config.signal?.aborted) throw error;
      const headers = ((error as ProcessedError).originalError as { response?: { headers?: Record<string, unknown> } } | undefined)
        ?.response?.headers;
      const seconds = parseRetryAfter(headers?.['retry-after']) ?? DEFAULT_BUSY_WAIT_S;
      await waitUnlessAborted(seconds * 1000, config.signal);
    }
  }
}

/** Saves `href` through an anchor click, as the file name given (cross-origin, the server's name wins). */
function clickDownloadLink(href: string, fileName?: string): void {
  const link = document.createElement('a');
  link.href = href;
  link.download = fileName || 'download';
  document.body.appendChild(link);
  link.click();
  link.remove();
}

/** Resolves after `ms`, or as soon as `signal` aborts; the next request then rejects as cancelled without being sent. */
function waitUnlessAborted(ms: number, signal: AxiosRequestConfig['signal']) {
  return new Promise<void>((resolve) => {
    const done = () => {
      clearTimeout(timer);
      signal?.removeEventListener?.('abort', done);
      resolve();
    };
    const timer = setTimeout(done, ms);
    signal?.addEventListener?.('abort', done);
  });
}

const pendingGetNodeChildren = new Map<string, Promise<KnowledgeHubApiResponse>>();

/** Stops later callers sharing a request made for the previous session (sign-out). */
export function forgetPendingNodeChildrenRequests(): void {
  pendingGetNodeChildren.clear();
}
// Here and not only with the Collections pages: a session that only opened chats asks for node places too, and a
// request of the ended session never settles.
onSessionEnd(forgetPendingNodeChildrenRequests);

function getNodeChildrenCacheKey(
  nodeType: NodeType,
  nodeId: string,
  params?: {
    cursor?: string;
    limit?: number;
    include?: string;
    onlyContainers?: boolean;
    sortBy?: string;
    sortOrder?: 'asc' | 'desc';
    viewer?: KnowledgeHubViewer | null;
  }
) {
  const viewer = params?.viewer?.id ?? '';
  // Shared only by callers of the same person and org: a request still out for the last person is never the next one's.
  const asker = `${getOrgIdFromToken() ?? ''}|${getUserIdFromToken() ?? useAuthStore.getState().user?.id ?? ''}`;
  const cursor = params?.cursor ?? '';
  const limit = params?.limit ?? 50;
  const include = params?.include ?? '';
  const sortBy = params?.sortBy ?? '';
  const sortOrder = params?.sortOrder ?? '';
  const onlyContainers = params?.onlyContainers !== false;
  return `${asker}\0${viewer}\0${nodeType}\0${nodeId}\0${cursor}\0${limit}\0${include}\0${onlyContainers ? '1' : '0'}\0${sortBy}\0${sortOrder}`;
}

function filterSidebarItems(items: KnowledgeHubApiResponse['items']) {
  return asArray(items).filter(
    item => item.nodeType !== 'record' || item.hasChildren !== false
  );
}

function withSidebarFilteredItems(data: KnowledgeHubApiResponse): KnowledgeHubApiResponse {
  return {
    ...data,
    items: filterSidebarItems(data.items),
  };
}

// File metadata for folder uploads (preserves folder hierarchy)
export interface FileMetadata {
  file_path: string;
  last_modified: number;
}

// ============================================================================
// GET OPERATIONS - Knowledge Hub APIs (Read-only hierarchical navigation)
// ============================================================================

/**
 * Knowledge Hub Get Operations
 * 
 * These APIs handle all read operations for the Collections view.
 * They provide convenient wrappers around the 2 core API endpoints with
 * pre-configured parameters for common use cases.
 */
export const KnowledgeHubApi = {
  /**
   * Collections View: Initial sidebar load
   *
   * Fetches top-level nodes for the sidebar navigation tree. Leaf records
   * (`hasChildren: false`) are omitted; record groups and containers remain.
   *
   * @returns Root navigation nodes with counts
   */
  async initializeSidebar() {
    const { data } = await getRetryingBusy<KnowledgeHubApiResponse>(
      `${BASE_URL}/knowledge-hub/nodes`,
      {
        params: {
          limit: DEFAULT_PAGE_SIZE,
          include: 'counts',
        },
      }
    );

    return withSidebarFilteredItems(data);
  },

  /**
   * Collections View: Expand folder in sidebar
   *
   * Fetches children of a specific folder/KB for sidebar expansion. Omits leaf
   * records (same rule as {@link initializeSidebar}).
   *
   * @param nodeId - ID of the folder/KB to expand
   * @returns Child navigation nodes
   */
  async expandFolder(nodeId: string) {
    const { data } = await getRetryingBusy<KnowledgeHubApiResponse>(
      `${BASE_URL}/knowledge-hub/nodes`,
      {
        params: {
          nodeId,
          limit: DEFAULT_PAGE_SIZE,
        },
      }
    );

    return withSidebarFilteredItems(data);
  },

  /**
   * Collections View: Load data area for selected folder
   * 
   * Fetches all items (files + folders) within a selected node for the data table.
   * Includes full metadata: breadcrumbs, permissions, filters, counts.
   * 
   * @param nodeType - Type of the selected node (kb, folder, app, recordGroup)
   * @param nodeId - ID of the selected node
   * @param params - Optional filters, pagination, sorting
   * @returns Complete data area response with items and metadata
   */
  async loadFolderData(
    nodeType: NodeType,
    nodeId: string,
    params?: Partial<KnowledgeHubQueryParams>,
    /** `background`: a refresh nobody asked for; it shows no error and is not retried here (its caller asks again later). */
    options?: { quietRefusals?: boolean; quietBadRequest?: boolean; background?: boolean; signal?: AbortSignal }
  ) {
    const { data } = await getRetryingBusy<KnowledgeHubApiResponse>(
      `${BASE_URL}/knowledge-hub/nodes/${nodeType}/${nodeId}`,
      {
        params: {
          limit: DEFAULT_PAGE_SIZE,
          include: 'counts,permissions,breadcrumbs,availableFilters',
          // Data area: Never use onlyContainers (we need both folders AND files)
          ...params,
        },
        signal: options?.signal,
        // A 404 (deleted, or access removed) is told by the page in its own words.
        suppressErrorToast: options?.background || ((e: ProcessedError) => e.statusCode === 404 ||
          (options?.quietRefusals ? quietListingRefusals(params?.cursor, options.quietBadRequest) : quietRejectedCursor(params?.cursor))(e)),
      },
      // The All Records table counts a 503 down on screen and asks again itself.
      options?.quietRefusals || options?.background ? 0 : BUSY_RETRIES
    );
    return data;
  },

  /**
   * Collections View: Search/filter within folder
   * 
   * Same as loadFolderData but explicitly for filtering.
   * Pass filters via params (q, recordTypes, sortBy, etc.)
   * 
   * @param nodeType - Type of the current node
   * @param nodeId - ID of the current node
   * @param filters - Search query, filters, sorting
   * @returns Filtered data area response
   */
  async filterFolderData(
    nodeType: NodeType,
    nodeId: string,
    filters: KnowledgeHubQueryParams
  ) {
    return this.loadFolderData(nodeType, nodeId, filters);
  },

  /**
   * All Records View: Global search/filter
   * 
   * Search across all accessible nodes with filters.
   * Used when no specific folder is selected (All Records mode).
   * 
   * @param params - Search query, filters, sorting, pagination
   * @returns Filtered results across all sources
   */
  /**
   * The Author filter's options: people whose name starts with `q` who authored a record the caller can read in
   * `connectorIds` (the open collection or app; every source when omitted). Asked only when the filter is opened or
   * typed into, never with the listing. An empty `q` returns the caller, then the authors of the caller's most recent readable records.
   * With `members`, other members of the org follow, marked `linked: false`: no record the lookup read links them.
   * `role: 'editor'` looks up last editors instead of authors (the Last modified by filter).
   */
  async searchAuthors(
    params: { q: string; connectorIds?: string[]; role?: 'author' | 'editor' },
    signal?: AbortSignal,
  ): Promise<Listed<KnowledgeHubPerson>> {
    const { data, headers } = await apiClient.get<unknown>('/api/v1/search/people', {
      params: {
        q: params.q,
        ...(params.connectorIds?.length ? { connectorIds: params.connectorIds.join(',') } : {}),
        ...(params.role && params.role !== 'author' ? { role: params.role } : {}),
        limit: PEOPLE_LOOKUP_LIMIT,
        members: true,
      },
      signal,
      suppressErrorToast: true,
    });
    return listedWith(asArray(Array.isArray(data) ? (data as Array<Partial<KnowledgeHubPerson> | null>) : null).flatMap((row) => {
      if (!row || typeof row.id !== 'string' || !row.id || typeof row.name !== 'string') return [];
      return [{ id: row.id, name: row.name, isCurrentUser: row.isCurrentUser === true, linked: row.linked !== false }];
    }), headers);
  },

  async searchAllRecords(params: KnowledgeHubQueryParams, options?: { suppressErrorToast?: boolean }) {
    const { data } = await apiClient.get<KnowledgeHubApiResponse>(
      `${BASE_URL}/knowledge-hub/nodes`,
      {
        params: {
          limit: DEFAULT_PAGE_SIZE,
          include: 'counts,permissions,availableFilters',
          // Data area: Never use onlyContainers (we need all record types)
          ...params,
        },
        ...options,
      }
    );
    return data;
  },

  /**
   * Get node children (sidebar tree expansion by default).
   *
   * Sends `onlyContainers` to the API (default `true`, as required for sidebar
   * child lists). When `onlyContainers` is `false`, returns the raw response
   * (no client-side leaf-record stripping).
   *
   * @param nodeType - Type of parent node
   * @param nodeId - ID of parent node
   * @param params - Pagination, `include`, and `onlyContainers` (default true)
   */
  async getNodeChildren(
    nodeType: NodeType,
    nodeId: string,
    params?: {
      onlyContainers?: boolean;
      cursor?: string;
      limit?: number;
      include?: string;
      sortBy?: string;
      sortOrder?: 'asc' | 'desc';
      /** No error toast: the caller handles a failure itself. */
      quiet?: boolean;
      /** Browse as someone else; see knowledge-hub-viewer. */
      viewer?: KnowledgeHubViewer | null;
    }
  ) {
    const key = getNodeChildrenCacheKey(nodeType, nodeId, params);
    const route = knowledgeHubBrowseRoute(params?.viewer);
    const existing = pendingGetNodeChildren.get(key);
    if (existing) return existing;

    const onlyContainers = params?.onlyContainers !== false;

    const promise = (async (): Promise<KnowledgeHubApiResponse> => {
      try {
        const { data } = await getRetryingBusy<KnowledgeHubApiResponse>(
          `${route.base}/knowledge-hub/nodes/${nodeType}/${nodeId}`,
          {
            params: {
              ...route.params,
              // Omitted, not defaulted: no cursor means the first page.
              ...(params?.cursor ? { cursor: params.cursor } : {}),
              limit: params?.limit ?? 50,
              include: params?.include,
              onlyContainers,
              ...(params?.sortBy != null ? { sortBy: params.sortBy } : {}),
              ...(params?.sortOrder != null ? { sortOrder: params.sortOrder } : {}),
            },
            ...(params?.quiet ? { suppressErrorToast: true } : {}),
          }
        );

        return onlyContainers ? withSidebarFilteredItems(data) : data;
      } finally {
        pendingGetNodeChildren.delete(key);
      }
    })();

    pendingGetNodeChildren.set(key, promise);
    return promise;
  },

  /**
   * Nodes whose name contains `q`, at any depth: everywhere the user can
   * reach, or under one node when `parent` is given.
   */
  async searchNodes(params: {
    q: string;
    parent?: { nodeType: string; id: string };
    origins?: 'CONNECTOR' | 'COLLECTION';
    limit?: number;
    cursor?: string | null;
    signal?: AbortSignal;
    /** False keeps the search on this level. A global flatten only walks connectors, so a root collection is invisible to it. */
    flattened?: boolean;
    /** Search as someone else; see knowledge-hub-viewer. */
    viewer?: KnowledgeHubViewer | null;
    /** Only these node types (e.g. 'record'). The server filters before the limit. */
    nodeTypes?: string;
    /** Without `parent`: only under these apps (connectors and collections), in one request. */
    connectorIds?: readonly string[];
  }): Promise<KnowledgeHubApiResponse> {
    // An empty list would search everything the user can reach, not nothing.
    if (params.connectorIds && params.connectorIds.length === 0) throw new Error('searchNodes: connectorIds is empty');
    const route = knowledgeHubBrowseRoute(params.viewer);
    const path = params.parent
      ? `${route.base}/knowledge-hub/nodes/${params.parent.nodeType}/${params.parent.id}`
      : `${route.base}/knowledge-hub/nodes`;
    const { data } = await apiClient.get<KnowledgeHubApiResponse>(path, {
      params: {
        ...route.params,
        q: params.q,
        flattened: params.flattened !== false,
        onlyContainers: false,
        limit: params.limit ?? 20,
        sortBy: 'name',
        sortOrder: 'asc',
        ...(params.origins ? { origins: params.origins } : {}),
        ...(params.nodeTypes ? { nodeTypes: params.nodeTypes } : {}),
        ...(params.connectorIds ? { connectorIds: params.connectorIds.join(',') } : {}),
        ...(params.cursor ? { cursor: params.cursor } : {}),
      },
      signal: params.signal,
      // The picker shows its own message when a search fails.
      suppressErrorToast: true,
    });
    return data;
  },

  /**
   * Get node table data (all items in a folder for data table)
   *
   * Fetches top-level nodes. When onlyContainers is not false, delegates to
   * initializeSidebar for the same root /knowledge-hub/nodes request used by the sidebar.
   *
   * @param params - Query parameters
   * @returns Root nodes
   */
  async getRootNodes(params?: { cursor?: string; limit?: number; onlyContainers?: boolean }) {
    if (params?.onlyContainers !== false) {
      return this.initializeSidebar();
    }
    
    // For data view: get all items
    return this.getAllRootItems(params);
  },

  /**
   * All Records View: Get all root items
   *
   * Fetches all accessible items at root level (not just containers).
   * Used for populating the All Records data table.
   *
   * @param params - Optional filters, pagination, sorting
   * @returns All root-level items with metadata
   */
  async getAllRootItems(
    params?: Partial<KnowledgeHubQueryParams>,
    options?: { signal?: AbortSignal; quietBadRequest?: boolean; background?: boolean }
  ) {
    const { data } = await apiClient.get<KnowledgeHubApiResponse>(
      `${BASE_URL}/knowledge-hub/nodes`,
      {
        params: {
          limit: DEFAULT_PAGE_SIZE,
          include: 'counts,permissions,breadcrumbs,availableFilters',
          // Data area: Never use onlyContainers (we need all root items including records)
          ...params,
        },
        signal: options?.signal,
        suppressErrorToast: options?.background || quietListingRefusals(params?.cursor, options?.quietBadRequest),
      }
    );
    return data;
  },

  // ============================================================================
  // Low-level API methods (for advanced use cases)
  // ============================================================================

  /**
   * API 1: Get Navigation Nodes (Root or Filtered)
   * 
   * Low-level method for custom queries. Prefer using the higher-level methods above.
   * 
   * GET /api/v1/knowledgeBase/knowledge-hub/nodes
   * 
   * @param params Query parameters for filtering, pagination, sorting
   * @returns Root nodes or filtered results with metadata
   */
  async getNavigationNodes(
    params?: KnowledgeHubQueryParams,
    options?: { signal?: AbortSignal; background?: boolean }
  ): Promise<KnowledgeHubApiResponse> {
    const { data } = await getRetryingBusy<KnowledgeHubApiResponse>(
      `${BASE_URL}/knowledge-hub/nodes`,
      { params, signal: options?.signal, suppressErrorToast: options?.background || quietRejectedCursor(params?.cursor) },
      options?.background ? 0 : BUSY_RETRIES
    );
    return data;
  },

  /**
   * API 2: Get Data Nodes (Children of Specific Node)
   * 
   * Low-level method for custom queries. Prefer using loadFolderData/filterFolderData.
   * 
   * GET /api/v1/knowledgeBase/knowledge-hub/nodes/:nodeType/:nodeId
   * 
   * @param nodeType Type of parent node (app, kb, folder, recordGroup, record)
   * @param nodeId UUID of parent node
   * @param params Query parameters for filtering, pagination, sorting
   * @returns Child items with pagination and metadata
   */
  async getDataNodes(
    nodeType: NodeType,
    nodeId: string,
    params?: KnowledgeHubQueryParams
  ): Promise<KnowledgeHubApiResponse> {
    const { data } = await apiClient.get<KnowledgeHubApiResponse>(
      `${BASE_URL}/knowledge-hub/nodes/${nodeType}/${nodeId}`,
      { params }
    );
    return data;
  },
};

// ============================================================================
// ACTION OPERATIONS - KB CRUD APIs (Create, Update, Delete)
// ============================================================================

/** `GET /api/v1/connectors/record/{recordId}/blocks/{blockIndex}`: absent fields do not apply to the file type. */
export interface RecordBlockPosition {
  recordId: string;
  blockIndex: number;
  pageNum?: number[];
  slideNumber?: number;
  blockNum?: number[];
  sheetName?: string;
  sheetNum?: number;
  boundingBox?: Array<{ x: number; y: number }>;
  text?: string;
}

/**
 * Knowledge Base Action Operations
 * 
 * These APIs handle all write operations for managing knowledge bases,
 * folders, and records (upload, create, update, delete, permissions).
 */
export const KnowledgeBaseApi = {
  // Get upload limits from server (max file size)
  async getUploadLimits() {
    const { data } = await apiClient.get<{ maxFileSizeBytes?: number }>(
      '/api/v1/knowledgebase/limits',
      { suppressErrorToast: true }
    );
    return data;
  },

  // List all knowledge bases
  async listKnowledgeBases() {
    const { data } = await apiClient.get<{ knowledgeBases: Record<string, unknown>[]; total: number }>(BASE_URL);
    return data;
  },

  // Create knowledge base (collection)
  async createKnowledgeBase(kbName: string, kbDescription?: string) {
    const { data } = await apiClient.post<{
      id: string;
      name: string;
      createdAtTimestamp: number;
      updatedAtTimestamp: number;
      userRole: string;
    }>(BASE_URL, {
      kbName,
      kbDescription: kbDescription || '',
      // isPrivate: false, // Reserved for future use - will distinguish workspace vs private
    }, {
      suppressErrorToast: true,
    });
    recordStep('collection');
    return data;
  },

  // Get single knowledge base
  async getKnowledgeBase(id: string) {
    const { data } = await apiClient.get<Record<string, unknown>>(`${BASE_URL}/${id}`);
    return data;
  },

  // Get knowledge base folder structure
  async getFolderTree(knowledgeBaseId: string) {
    const { data } = await apiClient.get<{ folders: Record<string, unknown>[] }>(`${BASE_URL}/${knowledgeBaseId}/folders`);
    return data;
  },

  // Get items in a folder (or root)
  async getItems(
    knowledgeBaseId: string,
    folderId?: string | null,
    params?: {
      page?: number;
      limit?: number;
      search?: string;
      sortField?: string;
      sortOrder?: string;
    }
  ) {
    const basePath = folderId
      ? `${BASE_URL}/${knowledgeBaseId}/folders/${folderId}/items`
      : `${BASE_URL}/${knowledgeBaseId}/items`;

    const { data } = await apiClient.get<{ items: Record<string, unknown>[]; total: number; page: number; limit: number }>(
      basePath,
      { params }
    );
    return data;
  },

  // Create folder (root or nested via optional folderId query param)
  async createFolder(knowledgeBaseId: string, name: string, description?: string, parentId?: string | null) {
    const endpoint = `${BASE_URL}/${knowledgeBaseId}/folder`;

    const { data } = await apiClient.post<Record<string, unknown>>(
      endpoint,
      {
        folderName: name,
        // Note: API currently doesn't support description in request body
        // If description is needed in future, add it here
      },
      {
        params: parentId ? { folderId: parentId } : undefined,
        suppressErrorToast: true,
      },
    );
    return data;
  },

  /**
   * Upload a batch of files to a KB (root when `folderId` is null) and consume
   * the streaming SSE response: the POST itself emits a per-file
   * `file:succeeded` / `file:failed` and a final `done`. Resolves when the
   * stream ends. Uses native fetch (axios cannot read streaming responses), so
   * the upload byte-% is not surfaced — per-file events drive the UI instead.
   */
  async streamUpload(
    knowledgeBaseId: string,
    folderId: string | null,
    files: File[],
    filesMetadata: FileMetadata[] | undefined,
    options: {
      onEvent: (event: SSEEvent) => void;
      onError: (error: Error) => void;
      signal?: AbortSignal;
    }
  ): Promise<void> {
    const formData = new FormData();
    files.forEach((file) => formData.append('files', file));

    if (filesMetadata && filesMetadata.length === files.length) {
      // Folder upload: per-file path + last-modified metadata.
      formData.append('files_metadata', JSON.stringify(filesMetadata));
    } else {
      files.forEach((file) => formData.append('file_paths', file.name));
      files.forEach((file) =>
        formData.append('last_modified', file.lastModified.toString())
      );
    }

    // Note: lowercase 'knowledgebase' in URL (Express routing is case-insensitive).
    const url = `/api/v1/knowledgebase/${knowledgeBaseId}/upload${
      folderId ? `?folderId=${encodeURIComponent(folderId)}` : ''
    }`;

    // Errors (rate limit, payload-too-large, 5xx, transport) surface through
    // `streamSSEUpload`, which reads the server's structured error body and
    // reports the EXACT message via `onError` — the caller fails the affected
    // rows with that reason. No automatic retry: the user decides whether to
    // re-upload, so a rate limit (or any failure) is reported, not hidden.
    await streamSSEUpload(url, formData, options);
  },

  // Rename knowledge base
  async renameKnowledgeBase(kbId: string, kbName: string) {
    const { data } = await apiClient.put(`${BASE_URL}/${kbId}`, { kbName });
    return data;
  },

  // Delete knowledge base
  async deleteKnowledgeBase(kbId: string) {
    await apiClient.delete(`${BASE_URL}/${kbId}`, { suppressErrorToast: true });
  },

  // Delete folder (from new API structure)
  async deleteFolder(kbId: string, folderId: string) {
    const normalizedKbId = normalizeKbId(kbId);
    if (!normalizedKbId) {
      throw new Error('Knowledge base id is required to delete a folder');
    }
    await apiClient.delete(`${BASE_URL}/${normalizedKbId}/folder/${folderId}`, { suppressErrorToast: true });
  },

  // Delete record (file)
  async deleteRecord(recordId: string) {
    await apiClient.delete(`${BASE_URL}/record/${recordId}`, { suppressErrorToast: true });
  },

  // Replace record (update file)
  async replaceRecord(
    recordId: string,
    file?: File,
    recordName?: string,
    onProgress?: (progress: number) => void
  ) {
    const formData = new FormData();
    
    // Add file if provided
    if (file) {
      formData.append('file', file);
    }
    
    // Add recordName if provided
    if (recordName) {
      formData.append('recordName', recordName);
    }

    const { data } = await apiClient.put(
      `${BASE_URL}/record/${recordId}`,
      formData,
      {
        headers: {
          'Content-Type': 'multipart/form-data',
        },
        // No client limit, like a collection upload: a large file on a slow link takes longer
        // than the default, and the server bounds the request itself.
        timeout: 0,
        onUploadProgress: (progressEvent) => {
          if (progressEvent.total && onProgress) {
            const progress = Math.round((progressEvent.loaded * 100) / progressEvent.total);
            onProgress(progress);
          }
        },
      }
    );
    return data;
  },

  // Rename item (legacy - uses PATCH endpoint)
  async renameItem(knowledgeBaseId: string, itemId: string, newName: string) {
    const { data } = await apiClient.patch<Record<string, unknown>>(`${BASE_URL}/${knowledgeBaseId}/items/${itemId}`, {
      name: newName,
    });
    return data;
  },

  // Rename folder
  async renameFolder(rootKbId: string, folderId: string, newName: string) {
    const normalizedKbId = normalizeKbId(rootKbId);
    if (!normalizedKbId) {
      throw new Error('Knowledge base id is required to rename a folder');
    }
    const { data } = await apiClient.put(`${BASE_URL}/${normalizedKbId}/folder/${folderId}`, {
      folderName: newName,
    }, {
      suppressErrorToast: true,
    });
    return data;
  },

  /**
   * Unified rename dispatcher — dispatches to renameKnowledgeBase or renameFolder
   * based on nodeType and whether the node is the root KB itself.
   */
  async renameNode(args: {
    nodeId: string;
    newName: string;
    nodeType?: string;
    rootKbId?: string;
  }) {
    const { nodeId, newName, nodeType, rootKbId } = args;
    const normalizedRootKbId = normalizeKbId(rootKbId);
    if (nodeType === 'kb' || nodeType === 'app') {
      return this.renameKnowledgeBase(nodeId, newName);
    }
    if (
      (nodeType === 'folder' || nodeType === 'recordGroup') &&
      normalizedRootKbId &&
      normalizedRootKbId !== nodeId
    ) {
      return this.renameFolder(normalizedRootKbId, nodeId, newName);
    }
    if ((nodeType === 'folder' || nodeType === 'recordGroup') && normalizedRootKbId === nodeId) {
      return this.renameKnowledgeBase(nodeId, newName);
    }
    throw new Error(`Cannot rename "${nodeId}": node type ${nodeType ?? 'unknown'} without its collection`);
  },

  /**
   * Unified delete dispatcher — dispatches to deleteKnowledgeBase, deleteFolder,
   * or deleteRecord based on nodeType and whether the node is the root KB itself.
   */
  async deleteNode(args: {
    nodeId: string;
    nodeType?: string;
    rootKbId?: string;
  }) {
    const { nodeId, nodeType, rootKbId } = args;
    const normalizedRootKbId = normalizeKbId(rootKbId);
    if (nodeType === 'record') {
      return this.deleteRecord(nodeId);
    }
    if (
      nodeType === 'folder' &&
      normalizedRootKbId &&
      normalizedRootKbId !== nodeId
    ) {
      return this.deleteFolder(normalizedRootKbId, nodeId);
    }
    if (nodeType === 'kb' || nodeType === 'app' || (nodeType === 'folder' && normalizedRootKbId === nodeId)) {
      return this.deleteKnowledgeBase(nodeId);
    }
    throw new Error(`Cannot delete "${nodeId}": node type ${nodeType ?? 'unknown'} without its collection`);
  },

  // Rename record (file)
  async renameRecord(recordId: string, newName: string) {
    const formData = new FormData();
    formData.append('recordName', newName);
    const { data } = await apiClient.put(
      `${BASE_URL}/record/${recordId}`,
      formData,
      {
        headers: { 'Content-Type': 'multipart/form-data' },
        suppressErrorToast: true,
      }
    );
    return data;
  },

  // Move item
  async moveItem(knowledgeBaseId: string, itemId: string, newParentId: string) {
    const { data } = await apiClient.put<Record<string, unknown>>(`${BASE_URL}/${knowledgeBaseId}/record/${itemId}/move`, {
      newParentId,
    });
    return data;
  },

  // Reindex item (works for both records and folders)
  // depth=0 for single record, depth=100 for folder (reindex all children)
  async reindexItem(
    recordId: string,
    depth: number = 0,
    statusFilters?: string[],
    // A user's Force reindex: every stored result is bypassed and paid for again.
    force?: boolean
  ) {
    const body: { depth: number; statusFilters?: string[]; force?: boolean } = { depth };
    if (statusFilters?.length) {
      body.statusFilters = statusFilters;
    }
    if (force) {
      body.force = true;
    }
    const { data } = await apiClient.post<Record<string, unknown>>(
      `${BASE_URL}/reindex/record/${recordId}`,
      body,
      { suppressErrorToast: true }
    );
    return data;
  },

  // Reindex record group (folders inside app nodes like Sharepoint, OneDrive)
  async reindexRecordGroup(
    recordGroupId: string,
    depth: number = FOLDER_REINDEX_DEPTH,
    statusFilters?: string[],
  ) {
    const body: { force: boolean; depth: number; statusFilters?: string[] } = {
      force: false,
      depth,
    };
    if (statusFilters?.length) {
      body.statusFilters = statusFilters;
    }
    const { data } = await apiClient.post<Record<string, unknown>>(
      `${BASE_URL}/reindex/record-group/${recordGroupId}`,
      body,
      { suppressErrorToast: true }
    );
    return data;
  },

  // Reindex an entire KB. A KB is itself a connector instance, so this
  // delegates to the shared connector-wide reindex endpoint. Omitting
  // statusFilters means "reindex everything" for a KB connector (unlike
  // other connectors, which default server-side to FAILED-only).
  async reindexKnowledgeBase(
    kbId: string,
    statusFilters?: string[],
    stages?: ReindexStage[]
  ) {
    return ConnectorsApi.reindexConnector(kbId, statusFilters, stages);
  },

  // Download a record's file: from a link the browser saves itself when the server gives one, else through the stream
  async streamDownloadRecord(
    recordId: string,
    fileName?: string,
    options?: { version?: number; suppressErrorToast?: AxiosRequestConfig['suppressErrorToast'] }
  ): Promise<void> {
    const params: Record<string, number> = {};
    if (options?.version !== undefined) {
      params.version = options.version;
    }
    // The desktop app opens a link to another origin in the system browser, so it keeps the stream.
    if (!isElectron()) {
      const suppress = options?.suppressErrorToast;
      let data: { url: string | null } | undefined;
      try {
        ({ data } = await apiClient.get<{ url: string | null }>(`${BASE_URL}/record/${recordId}/download-link`, {
          params,
          // A small JSON answer: a hung call falls back to the stream soon, whose own timeout covers the transfer.
          timeout: DOWNLOAD_LINK_TIMEOUT_MS,
          // A failure that falls back to the stream stays quiet: the stream's own failure is the one to show.
          suppressErrorToast: (error) =>
            isTransientError(error) || (typeof suppress === 'function' ? suppress(error) : suppress === true),
        }));
      } catch (error) {
        // No answer or a server failure: the stream, the path before links, may still serve the file. A refusal stands,
        // and so does a session that could not be renewed: the stream would only wait through another renewal.
        if (!isTransientError(error) || isSessionReconnecting()) throw error;
      }
      if (data?.url) {
        // The browser's download manager writes the file: no Blob in the tab and no request timeout.
        // A path is on the API (local storage): joined to its base as apiClient joins one, so a base with a path keeps it.
        const href = /^\/(?!\/)/.test(data.url) ? `${getApiBaseUrl().replace(/\/+$/, '')}${data.url}` : data.url;
        // A secure page's download from an http link (a storage endpoint without TLS) is blocked by the browser.
        const blocked = window.location.protocol === 'https:' && new URL(href, window.location.href).protocol === 'http:';
        if (!blocked) {
          clickDownloadLink(href, fileName);
          return;
        }
      }
    }
    const response = await apiClient.get(`${BASE_URL}/stream/record/${recordId}`, {
      responseType: 'blob',
      timeout: 300000,
      params,
      suppressErrorToast: options?.suppressErrorToast,
    });

    // response.data is already a Blob with the correct MIME type when responseType is 'blob'
    const blob: Blob = response.data;
    const url = window.URL.createObjectURL(blob);
    clickDownloadLink(url, fileName);
    window.URL.revokeObjectURL(url);
  },

  /**
   * Get full record details including metadata and permissions
   */
  async getRecordDetails(
    recordId: string,
    options?: { suppressErrorToast?: AxiosRequestConfig['suppressErrorToast'] }
  ) {
    const { data } = await apiClient.get<RecordDetailsResponse>(
      `${BASE_URL}/record/${recordId}`,
      { suppressErrorToast: options?.suppressErrorToast }
    );
    return data;
  },

  /**
   * Details call of an open: it sends the content-open header, so the server applies the stream
   * route's connector refusals too, and it alone mints the single-use grant the content cache
   * accepts for a connector record. A refusal evicts every variant of the record.
   */
  async getRecordDetailsForOpen(
    recordId: string,
    options?: { suppressErrorToast?: AxiosRequestConfig['suppressErrorToast'] }
  ): Promise<{ details: RecordDetailsResponse; grant: Grant | null }> {
    // The owner is read when the question is asked, so an answer that lands after the account changed
    // cannot mint a grant for the new owner.
    const asked = getOrgIdFromToken() && getUserIdFromToken() ? `${getOrgIdFromToken()}|${getUserIdFromToken()}` : null;
    // With the cache off, this is the plain details request: no connector refusals are added to it.
    const contentOpen = selectRecordPreviewCacheEnabled(useFeatureFlagsStore.getState());
    try {
      const { data } = await apiClient.get<RecordDetailsResponse>(
        `${BASE_URL}/record/${recordId}`,
        {
          headers: contentOpen ? { 'X-Record-Content-Open': '1' } : undefined,
          suppressErrorToast: options?.suppressErrorToast,
        }
      );
      const answered =
        getOrgIdFromToken() && getUserIdFromToken()
          ? `${getOrgIdFromToken()}|${getUserIdFromToken()}`
          : null;
      const grant = asked && answered === asked ? mintGrant(recordId, connectorLabel(data?.record ?? {}), asked) : null;
      return { details: data, grant };
    } catch (error) {
      const status = (error as { statusCode?: number })?.statusCode;
      if (status === 403 || status === 404 || status === 409) evictRecordContent(recordId);
      throw error;
    }
  },

  /**
   * Where one block of a record is in its file (page or slide, box, sheet and row), for a citation link
   * (`/record/{id}/preview#blockIndex=N`) to open the preview at it. Quiet: the record still opens without it.
   */
  async getRecordBlockPosition(recordId: string, blockIndex: number): Promise<RecordBlockPosition> {
    const { data } = await apiClient.get<RecordBlockPosition>(
      `/api/v1/connectors/record/${encodeURIComponent(recordId)}/blocks/${blockIndex}`,
      { suppressErrorToast: true },
    );
    return data;
  },

  /**
   * Stream record file using recordId
   * Returns blob that can be converted to object URL
   * Works for both UPLOAD (collection) and CONNECTOR (external) sources
   *
   * @param recordId - The ID of the record to stream
   * @param options.convertTo - Optional format conversion (e.g. 'pdf').
   *   Used for PPT/PPTX files which need server-side conversion to PDF for preview.
   * @param options.version - Optional artifact registry version to pin the
   *   content to (ARTIFACT records only) — omit for the latest version.
   */
  async streamRecord(
    recordId: string,
    options?: { convertTo?: string; version?: number; suppressErrorToast?: AxiosRequestConfig['suppressErrorToast'] }
  ): Promise<Blob> {
    const params: Record<string, string | number> = {};
    if (options?.convertTo) {
      params.convertTo = options.convertTo;
    } else {
      // A preview: a scanned PDF comes with its OCR text layer when one is kept. Downloads use streamDownloadRecord.
      params.textLayer = 'true';
    }
    if (options?.version !== undefined) {
      params.version = options.version;
    }
    const { data } = await apiClient.get(
      `${BASE_URL}/stream/record/${recordId}`,
      { responseType: 'blob', params, suppressErrorToast: options?.suppressErrorToast }
    );
    return data;
  },

  /**
   * Bulk reindex multiple records
   * @param items - Array of items with id and nodeType to reindex
   * @returns Promise.allSettled results for each reindex operation
   */
  async bulkReindex(
    items: Array<{ id: string; nodeType?: string; connector?: string; subType?: string }>
  ) {
    const results = await Promise.allSettled(
      items.map(item => {
        const reindexNode = getReindexNodeFromHubItem({
          nodeType: item.nodeType,
          connector: item.connector,
          subType: item.subType,
        });
        
        if (isKbCollectionNode(reindexNode)) {
          return this.reindexKnowledgeBase(item.id);
        }
        if (item.nodeType === 'recordGroup' || item.nodeType === 'app') {
          return this.reindexRecordGroup(item.id);
        }
        return this.reindexItem(item.id, FOLDER_REINDEX_DEPTH);
      })
    );
    return results;
  },

  /**
   * Bulk delete multiple items, at most BULK_DELETE_CONCURRENCY at a time
   * @param items - Array of items with id, nodeType, and optional kbId
   * @returns Promise.allSettled results for each delete operation
   */
  async bulkDelete(
    items: Array<{ id: string; nodeType: 'kb' | 'app' | 'folder' | 'record'; kbId?: string }>
  ) {
    const results: PromiseSettledResult<unknown>[] = [];
    let next = 0;
    const deleteTheRest = async () => {
      while (next < items.length) {
        const index = next++;
        const { id: nodeId, nodeType, kbId: rootKbId } = items[index];
        [results[index]] = await Promise.allSettled([this.deleteNode({ nodeId, nodeType, rootKbId })]);
      }
    };
    await Promise.all(Array.from({ length: BULK_DELETE_CONCURRENCY }, deleteTheRest));
    return results;
  },

  /**
   * Get indexing stats for a KB collection (delegates to ConnectorsApi)
   * @param kbId - Knowledge base collection ID
   * @returns Promise with connector stats response
   */
  async getCollectionStats(kbId: string, options?: { suppressErrorToast?: boolean }) {
    return ConnectorsApi.getConnectorStats(kbId, options);
  },
};

