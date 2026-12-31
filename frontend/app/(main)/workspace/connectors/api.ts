import { keepLinkSignIn, takeLinkSignIn } from './link-sign-in';
import { apiClient } from '@/lib/api';
import { publicAuthClient } from '@/lib/api/public-auth-client';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import { REVEAL_PARAMS } from '@/lib/hooks/use-secret-reveal-available';
import { desktopAuthorizeParams } from '@/lib/electron';
import type { ConnectorOAuthCallbackRaw } from '@/app/(main)/connectors/oauth/connector-oauth-callback-response';
import type {
  Connector,
  ConnectorInstance,
  ConnectorListResponse,
  ConnectorScope,
  ConnectorSchemaResponse,
  ConnectorConfig,
  FilterOptionsResponse,
  ConnectorStatsResponse,
  ConnectionCheckResponse,
  PermissionStatus,
  ConnectorDeletionStatus,
  PermissionFilter,
  PermissionFilterMode,
  ReindexStage,
  CodeGraphRepo,
  AccessExplanation,
  UserAccessConnection,
  UserAccessConnector,
  UserAccessRoster,
  UserAccessInviteResult,
  UserAccessLinkInfo,
  RecordsWhenOff,
} from './types';
import { CONNECTOR_INSTANCE_STATUS } from './constants';
import { trimConnectorConfig } from './utils/trim-config';
import { expandRelativeDatetimeFiltersForSave } from './utils/expand-relative-datetime-filters-for-save';
import { pruneInactiveFilterValues } from './utils/prune-inactive-filter-values';
import { isDesktopOfflineError } from './utils/local-fs-helpers';
import { browserOAuthBaseUrl } from '@/lib/api/frontend-public-url';
import type { ConnectorProgress } from './utils/connector-progress';
const BASE_URL = '/api/v1/connectors';

/** Normalized DELETE /connectors/:id body for optimistic UI merge. */
export type DeleteConnectorInstanceMerge = {
  _key: string;
  type: string;
  status: string | null;
};

/** Fields read from DELETE /connectors/:id JSON (may be partial or empty). */
interface DeleteConnectorInstanceResponseBody {
  _key?: string;
  type?: string;
  status?: string | null;
}

function resolveDeleteInstanceResponseStatus(
  body: DeleteConnectorInstanceResponseBody
): string | null {
  if (!('status' in body)) {
    return CONNECTOR_INSTANCE_STATUS.DELETING;
  }
  const s = body.status;
  if (typeof s === 'string' && s.length > 0) {
    return s;
  }
  if (s === null) {
    return CONNECTOR_INSTANCE_STATUS.DELETING;
  }
  return CONNECTOR_INSTANCE_STATUS.DELETING;
}

function parseDeleteConnectorInstanceBody(
  data: DeleteConnectorInstanceResponseBody | null | undefined,
  fallbackConnectorId: string
): DeleteConnectorInstanceMerge {
  if (data && typeof data === 'object' && typeof data._key === 'string') {
    return {
      _key: data._key,
      type: typeof data.type === 'string' ? data.type : '',
      status: resolveDeleteInstanceResponseStatus(data),
    };
  }
  return {
    _key: fallbackConnectorId,
    type: '',
    status: CONNECTOR_INSTANCE_STATUS.DELETING,
  };
}

export interface ConnectorFileEvent {
  type: string;
  path: string;
  oldPath?: string;
  timestamp: number;
  size?: number;
  isDirectory: boolean;
}

/** 202 response from the admin vector-store cleanup / reindex routes. */
export interface VectorStoreJobResponse {
  accepted: boolean;
  operation: 'cleanup' | 'reindex';
}

export const ConnectorsApi = {
  // ── List & Registry ──

  /**
   * Fetch active (configured) connectors for a given scope.
   */
  async getActiveConnectors(
    scope: ConnectorScope,
    page = 1,
    limit = 100,
    options?: { suppressErrorToast?: boolean }
  ): Promise<ConnectorListResponse> {
    const { data } = await apiClient.get<ConnectorListResponse>(BASE_URL, {
      params: { scope, page, limit },
      ...options,
    });
    return data;
  },

  /**
   * Fetch the full connector registry (all available connectors).
   */
  async getRegistryConnectors(
    scope: ConnectorScope,
    page = 1,
    limit = 100
  ): Promise<ConnectorListResponse> {
    const { data } = await apiClient.get<ConnectorListResponse>(
      `${BASE_URL}/registry`,
      { params: { scope, page, limit } }
    );
    return data;
  },

  // ── Schema ──

  /** Fetch connector schema from registry */
  async getConnectorSchema(
    connectorType: string
  ): Promise<ConnectorSchemaResponse> {
    const { data } = await apiClient.get<ConnectorSchemaResponse>(
      `${BASE_URL}/registry/${connectorType}/schema`
    );
    return data;
  },

  /**
   * Try auth settings before saving them; `connectorId` when editing an instance.
   * `authType` names the chosen form when a connector offers several: `auth` holds only its fields.
   */
  async testConnection(
    connectorType: string,
    payload: { auth: Record<string, unknown>; authType?: string; connectorId?: string }
  ): Promise<ConnectionCheckResponse> {
    const { data } = await apiClient.post<ConnectionCheckResponse>(
      `${BASE_URL}/registry/${encodeURIComponent(connectorType)}/test-connection`,
      payload
    );
    return data;
  },

  /** Public IPs connectors connect from, for the user's firewall allowlist. */
  async getEgressIps(): Promise<string[]> {
    const { data } = await apiClient.get<{ egressIps?: string[] }>(
      `${BASE_URL}/network/egress-ips`
    );
    return data.egressIps ?? [];
  },

  // ── Instance Management ──

  /** Create a new connector instance */
  async createConnectorInstance(payload: {
    connectorType: string;
    instanceName: string;
    scope: 'personal' | 'team';
    authType: string;
    config: { auth: Record<string, unknown> };
    baseUrl?: string;
    /** Explicit replacement of stored settings that cannot be read; the server accepts it only from an admin session. */
    replaceUnreadable?: boolean;
  }, config?: { suppressErrorToast?: boolean }) {
    const { data } = await (config ? apiClient.post(BASE_URL, payload, config) : apiClient.post(BASE_URL, payload));
    revalidateSwrNamespace(SWR_NS.teamConnectorLists);
    return data;
  },

  /** Delete a connector instance; response is normalized for optimistic store merge. */
  async deleteConnectorInstance(connectorId: string): Promise<DeleteConnectorInstanceMerge> {
    const { data } = await apiClient.delete<DeleteConnectorInstanceResponseBody | null>(
      `${BASE_URL}/${connectorId}`,
      { suppressErrorToast: true }
    );
    revalidateSwrNamespace(SWR_NS.teamConnectorLists);
    return parseDeleteConnectorInstanceBody(data ?? null, connectorId);
  },

  /** Update connector instance name. The inline rename words a refusal beside the field, so it raises no toast. */
  async updateConnectorInstanceName(connectorId: string, instanceName: string) {
    const { data } = await apiClient.put(
      `${BASE_URL}/${connectorId}/name`,
      { instanceName },
      { suppressErrorToast: true }
    );
    revalidateSwrNamespace(SWR_NS.teamConnectorLists);
    return data;
  },

  /** What the connector's records do while it is off. The settings tab words a refusal itself, so no toast. */
  async updateRecordsWhenOff(connectorId: string, recordsWhenOff: RecordsWhenOff) {
    const { data } = await apiClient.put<{ success: boolean; connector: { _key: string; recordsWhenOff: RecordsWhenOff } }>(
      `${BASE_URL}/${connectorId}/records-when-off`,
      { recordsWhenOff },
      { suppressErrorToast: true }
    );
    revalidateSwrNamespace(SWR_NS.teamConnectorLists);
    return data;
  },

  // ── Configuration ──

  /** Fetch saved config for an existing connector instance */
  async getConnectorConfig(connectorId: string): Promise<ConnectorConfig> {
    const { data } = await apiClient.get<{ success: boolean; config: ConnectorConfig }>(
      `${BASE_URL}/${connectorId}/config`
    );
    return data.config;
  },

  /** Save auth config only */
  async saveAuthConfig(
    connectorId: string,
    payload: {
      auth: Record<string, unknown>;
      baseUrl: string;
      /** Explicit replacement of stored settings that cannot be read; the server accepts it only from an admin session. */
      replaceUnreadable?: boolean;
    }
  ) {
    const { data } = await apiClient.put(
      `${BASE_URL}/${connectorId}/config/auth`,
      payload
    );
    // The panel saves auth without bumping the catalog, so the cards' configs are refreshed here.
    revalidateSwrNamespace(SWR_NS.connectorConfigs);
    // Signing an app in changes what the list says about it.
    revalidateSwrNamespace(SWR_NS.teamConnectorLists);
    return data;
  },

  /** Save filters + sync config */
  async saveFiltersSyncConfig(
    connectorId: string,
    payload: {
      sync: {
        selectedStrategy: string;
        customValues?: Record<string, unknown>;
        [key: string]: unknown;
      };
      filters: {
        sync?: { values?: Record<string, unknown> };
        indexing?: { values?: Record<string, unknown> };
      };
      baseUrl: string;
    }
  ) {
    const f = payload.filters;
    const body =
      f != null
        ? {
            ...payload,
            filters: {
              ...f,
              ...(f.sync
                ? {
                    sync: {
                      ...f.sync,
                      values: trimConnectorConfig(
                        expandRelativeDatetimeFiltersForSave(
                          pruneInactiveFilterValues(
                            (f.sync.values ?? {}) as Record<string, unknown>
                          )
                        )
                      ),
                    },
                  }
                : {}),
              ...(f.indexing
                ? {
                    indexing: {
                      ...f.indexing,
                      values: trimConnectorConfig(
                        expandRelativeDatetimeFiltersForSave(
                          pruneInactiveFilterValues(
                            (f.indexing.values ?? {}) as Record<string, unknown>
                          )
                        )
                      ),
                    },
                  }
                : {}),
            },
          }
        : payload;

    const { data } = await apiClient.put(
      `${BASE_URL}/${connectorId}/config/filters-sync`,
      body
    );
    return data;
  },

  // ── OAuth ──

  /** List saved OAuth app registrations for a connector type (same contract as legacy UI). */
  async listOAuthConfigs(
    connectorType: string,
    page = 1,
    limit = 100,
    search?: string
  ): Promise<{ oauthConfigs: unknown[]; pagination?: unknown }> {
    const params: Record<string, string | number> = { page, limit };
    if (search) params.search = search;
    const { data } = await apiClient.get<{
      oauthConfigs?: unknown[];
      pagination?: unknown;
    }>(`/api/v1/oauth/${encodeURIComponent(connectorType)}`, { params });
    return {
      oauthConfigs: data.oauthConfigs ?? [],
      pagination: data.pagination,
    };
  },

  /** Fetch one OAuth config by id (admin fallback when list entry has no embedded config). */
  async getOAuthConfig(
    connectorType: string,
    oauthConfigId: string,
    options?: { reveal?: boolean }
  ): Promise<Record<string, unknown>> {
    const { data } = await apiClient.get<{ oauthConfig?: Record<string, unknown> }>(
      `/api/v1/oauth/${encodeURIComponent(connectorType)}/${encodeURIComponent(oauthConfigId)}`,
      { params: options?.reveal ? REVEAL_PARAMS : undefined }
    );
    return (data.oauthConfig ?? {}) as Record<string, unknown>;
  },

  /** Get OAuth authorization URL (opens in popup for user consent) */
  async getOAuthAuthorizationUrl(
    connectorId: string
  ): Promise<{ authorizationUrl: string; state: string }> {
    const baseUrl = browserOAuthBaseUrl();
    const { data } = await apiClient.get<{
      authorizationUrl: string;
      state: string;
    }>(
      `${BASE_URL}/${connectorId}/oauth/authorize`,
      { params: { baseUrl, ...desktopAuthorizeParams() } }
    );
    return data;
  },

  // ── Filter Options (dynamic) ──

  /** Fetch available filter options for a specific filter field */
  async getFilterFieldOptions(
    connectorId: string,
    filterKey: string,
    params?: {
      page?: number;
      limit?: number;
      search?: string;
      cursor?: string;
      /** Scope repository options to those under these parent containers (GitLab groups / GitHub orgs) */
      contextGroupPath?: string[];
      /** Exclude repository options under these parent containers */
      excludeContextGroupPath?: string[];
      /** Saved values to look up instead of listing options (their labels, and `missing`) */
      ids?: string[];
    }
  ): Promise<FilterOptionsResponse> {
    // Filter-option lookups can hit very large upstreams (e.g. GitLab orgs
    // with thousands of repos, Confluence with many spaces) and the global
    // 90s axios timeout is not enough for cold-cache calls. Allow up to
    // 5 minutes for this specific endpoint; the dropdown shows a loading
    // spinner the whole time so the user is never blocked.
    const FILTER_OPTIONS_TIMEOUT_MS = 5 * 60 * 1000;
    const { data } = await apiClient.get<FilterOptionsResponse>(
      `${BASE_URL}/${connectorId}/filters/${filterKey}/options`,
      { params, timeout: FILTER_OPTIONS_TIMEOUT_MS }
    );
    return data;
  },

  // ── Toggle ──

  /**
   * Turn sync or agent on (`enabled: true`) or off for a connector instance.
   * Naming the state, rather than flipping, makes a resent request harmless:
   * the backend changes nothing when the connector is already there. Only the Local FS
   * desktop-offline refusal is suppressed, because callers render that as an
   * info toast; every other failure keeps the generic error toast and its
   * backend message. `device` is the desktop enabling a Local FS connector;
   * the backend claims it as owner on first enable and refuses any other.
   * `forConfigSave` marks an off made only to save a configuration change: it hides the records only after 30 minutes.
   */
  async toggleConnector(
    connectorId: string,
    type: 'sync' | 'agent',
    enabled: boolean,
    device?: { deviceId: string; deviceName: string },
    options?: { forConfigSave?: boolean }
  ) {
    const { data } = await apiClient.post(
      `${BASE_URL}/${connectorId}/toggle`,
      { type, enabled, ...device, ...(options?.forConfigSave ? { forConfigSave: true } : {}) },
      { suppressErrorToast: isDesktopOfflineError }
    );
    revalidateSwrNamespace(SWR_NS.teamConnectorLists);
    return data;
  },

  // ── Instance Details ──

  /** Fetch a specific connector instance. Backend returns `{ success, connector }`. */
  async getConnectorInstance(connectorId: string): Promise<ConnectorInstance> {
    const { data } = await apiClient.get<{ success: boolean; connector: ConnectorInstance }>(
      `${BASE_URL}/${connectorId}`
    );
    if (!data?.connector) {
      throw new Error(`getConnectorInstance: empty response for ${connectorId}`);
    }
    return data.connector;
  },

  // ── Reindex Failed ──

  /**
   * Resync records for a connector instance.
   * `connectorType` must be the connector **type** (e.g. "Google Drive"), matching the legacy UI.
   */
  async resyncConnector(connectorId: string, connectorType: string, fullSync?: boolean) {
    if (!connectorType) {
      throw new Error('resyncConnector: connectorType is required');
    }
    const { data } = await apiClient.post(
      `${BASE_URL}/${connectorId}/resync`,
      {
        connectorName: connectorType,
        ...(fullSync !== undefined ? { fullSync } : {}),
      },
      // See toggleConnector: suppresses only the desktop-offline refusal.
      { suppressErrorToast: isDesktopOfflineError }
    );
    return data;
  },

  /**
   * Ask the backend to stop the in-flight sync for a connector.
   *
   * Best-effort by nature: the request returns as soon as the stop is signalled,
   * but the running sync unwinds asynchronously, so the instance can still
   * report SYNCING for a while afterwards. Callers should refresh rather than
   * assume the connector is idle on return.
   */
  async stopConnectorSync(connectorId: string) {
    const { data } = await apiClient.post(`${BASE_URL}/${connectorId}/sync/stop`, {});
    return data;
  },

  /**
   * Reindex all records for a connector instance, optionally filtered by
   * indexing status. Omitting statusFilters reindexes everything for a KB
   * connector; other connector types default server-side to FAILED-only.
   * With `stages`, only those pipeline stages re-run and statusFilters match
   * the stage's own status (classify -> extractionStatus,
   * entities -> entitiesStatus).
   */
  async reindexConnector(
    connectorId: string,
    statusFilters?: string[],
    stages?: ReindexStage[]
  ) {
    const { data } = await apiClient.post(
      `${BASE_URL}/${connectorId}/reindex`,
      {
        ...(statusFilters?.length ? { statusFilters } : {}),
        ...(stages?.length ? { stages } : {}),
      }
    );
    return data;
  },

  /**
   * Complete connector OAuth in a popup: forwards to Node, which proxies the connector service.
   * Same contract as the legacy SPA `/connectors/oauth/callback/...` page.
   */
  async completeConnectorOAuthCallback(params: {
    code: string;
    state: string;
    oauthError: string | null;
    baseUrl: string;
  }): Promise<ConnectorOAuthCallbackRaw> {
    const query: Record<string, string> = {
      code: params.code,
      state: params.state,
      baseUrl: params.baseUrl,
    };
    if (params.oauthError) {
      query.error = params.oauthError;
    }
    try {
      const { data } = await apiClient.get<ConnectorOAuthCallbackRaw>('/api/v1/connectors/oauth/callback', {
        params: query,
        suppressErrorToast: true,
      });
      return data ?? {};
    } finally {
      // The desktop app completes OAuth here even when the instance panel was closed meanwhile.
      // After a failure too: a failed sign-in can mark the connector signed out.
      revalidateSwrNamespace(SWR_NS.connectorConfigs);
    }
  },

  // ── Vector store (admin) ──

  /**
   * Drop and recreate the shared `records` vector collection.
   *
   * Deployment-wide and destructive: it removes embeddings for every
   * organisation, and search stays empty until a reindex completes. Returns 409
   * while a cleanup or reindex is already running.
   */
  async cleanupVectorStore(): Promise<VectorStoreJobResponse> {
    const { data } = await apiClient.post<VectorStoreJobResponse>(
      `${BASE_URL}/vector-store/cleanup`
    );
    return data;
  },

  /**
   * Re-embed every record from its stored blob, without re-downloading or
   * re-parsing the source. Long-running; returns 202 once accepted, or 409 if a
   * cleanup or reindex is already running.
   */
  async reindexVectorStore(): Promise<VectorStoreJobResponse> {
    const { data } = await apiClient.post<VectorStoreJobResponse>(
      `${BASE_URL}/vector-store/reindex`
    );
    return data;
  },

  // ── Stats ──

  /** Fetch indexing stats for a connector instance */
  async getConnectorStats(
    connectorId: string,
    options?: { suppressErrorToast?: boolean }
  ): Promise<ConnectorStatsResponse> {
    const { data } = await apiClient.get<ConnectorStatsResponse>(
      `${BASE_URL}/${connectorId}/stats`,
      { suppressErrorToast: options?.suppressErrorToast }
    );
    return data;
  },

  /** What a connector (or collection) is doing now; `full` adds recent runs and stats by reason. */
  async getConnectorProgress(
    connectorId: string,
    detail: 'summary' | 'full' = 'summary',
    options?: { suppressErrorToast?: boolean }
  ): Promise<ConnectorProgress> {
    const { data } = await apiClient.get<{ data: ConnectorProgress }>(
      `${BASE_URL}/${connectorId}/progress`,
      { params: { detail }, ...options }
    );
    return data.data;
  },

  /** Why a person can or cannot read a record. Org admins only. The caller words every failure. */
  async explainAccess(
    connectorId: string,
    userId: string,
    recordId: string
  ): Promise<AccessExplanation> {
    const { data } = await apiClient.get<AccessExplanation>(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/permissions/explain`,
      { params: { userId, recordId }, suppressErrorToast: true }
    );
    return data;
  },

  /** How far a removal has got; a 404 means the connector is gone, or the caller may not remove it. */
  async getDeletionStatus(connectorId: string): Promise<ConnectorDeletionStatus> {
    const { data } = await apiClient.get<ConnectorDeletionStatus>(`${BASE_URL}/${connectorId}/deletion`, {
      suppressErrorToast: true,
    });
    return data;
  },

  /** Admin only: how fresh a connector's permissions are. */
  async getPermissionStatus(connectorId: string): Promise<PermissionStatus> {
    const { data } = await apiClient.get<PermissionStatus>(
      `${BASE_URL}/${connectorId}/permissions/status`,
      { suppressErrorToast: true }
    );
    return data;
  },

  async setPermissionFilter(connectorId: string, mode: PermissionFilterMode): Promise<PermissionFilter> {
    const { data } = await apiClient.patch<PermissionFilter>(
      `${BASE_URL}/${connectorId}/permissions/filter`,
      { mode },
      { suppressErrorToast: true }
    );
    return data;
  },

  /** Code repositories the caller can read, with each one's code-graph status. */
  async getCodeGraphRepos(): Promise<CodeGraphRepo[]> {
    const { data } = await apiClient.get<{ repos?: CodeGraphRepo[] }>(
      '/api/v1/code-graph/repos',
      { suppressErrorToast: true }
    );
    return data.repos ?? [];
  },

  // ── Per-user access ──

  /** Team connectors in per-user mode, each with the caller's own connection. */
  async getMyUserAccessConnectors({ silent = false }: { silent?: boolean } = {}): Promise<UserAccessConnector[]> {
    const { data } = await apiClient.get<{ connectors?: UserAccessConnector[] }>(
      `${BASE_URL}/user-access/mine`,
      // A server without per-user access answers 404; the section just stays hidden.
      { suppressErrorToast: silent ? true : (e) => e.statusCode === 404 }
    );
    return data.connectors ?? [];
  },

  /** Connect the caller's own source account. The caller shows every failure itself. */
  async connectUserAccess(connectorId: string, token: string): Promise<UserAccessConnection | null> {
    const { data } = await apiClient.post<{ connection: UserAccessConnection | null }>(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/user-access`,
      { token },
      { suppressErrorToast: true }
    );
    return data.connection;
  },

  /** The source's sign-in URL for the caller; it returns to the connector OAuth callback page. */
  async startUserAccessSignIn(connectorId: string): Promise<string> {
    const { data } = await apiClient.get<{ authorizationUrl: string }>(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/user-access/oauth/authorize`,
      { suppressErrorToast: true }
    );
    return data.authorizationUrl;
  },

  /** The caller's own connection to one per-user connector. */
  async getUserAccess(connectorId: string): Promise<UserAccessConnection | null> {
    const { data } = await apiClient.get<{ connection: UserAccessConnection | null }>(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/user-access`
    );
    return data.connection;
  },

  async disconnectUserAccess(connectorId: string): Promise<void> {
    await apiClient.delete(`${BASE_URL}/${encodeURIComponent(connectorId)}/user-access`);
  },

  /** Admin only. 404 when the connector is not in per-user mode. */
  async listUserAccessConnections(connectorId: string): Promise<UserAccessConnection[]> {
    const { data } = await apiClient.get<{ connections?: UserAccessConnection[] }>(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/user-access/users`,
      { suppressErrorToast: (e) => e.statusCode === 404 }
    );
    return data.connections ?? [];
  },

  /** Admin only: remove another person's connection. */
  async removeUserAccessConnection(connectorId: string, userId: string): Promise<void> {
    await apiClient.delete(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/user-access/users/${encodeURIComponent(userId)}`
    );
  },

  /**
   * Admin only: one page of everyone who could connect (not the caller), optionally only those whose
   * name or email contains `q`. 404 when not in per-user mode.
   */
  async getUserAccessRoster(
    connectorId: string,
    page: { q?: string; offset?: number; limit?: number } = {}
  ): Promise<UserAccessRoster> {
    const { data } = await apiClient.get<UserAccessRoster>(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/user-access/roster`,
      { params: page, suppressErrorToast: (e) => e.statusCode === 404 }
    );
    return data;
  },

  /** Admin only: notify and email people asking them to connect. */
  async inviteUserAccess(
    connectorId: string,
    target: { all: true } | { userIds: string[] }
  ): Promise<UserAccessInviteResult> {
    const { data } = await apiClient.post<UserAccessInviteResult>(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/user-access/invites`,
      target
    );
    return data;
  },

  /** The caller's own "don't remind me". */
  async setUserAccessReminders(connectorId: string, optedOut: boolean): Promise<boolean> {
    const { data } = await apiClient.post<{ optedOut: boolean }>(
      `${BASE_URL}/${encodeURIComponent(connectorId)}/user-access/reminders`,
      { optedOut }
    );
    return data.optedOut;
  },

  // Emailed connect links: no login, so the public client (no bearer, no refresh, no /login redirect).

  async getUserAccessLinkInfo(token: string): Promise<UserAccessLinkInfo> {
    const { data } = await publicAuthClient.post<UserAccessLinkInfo>(`${BASE_URL}/user-access/link/info`, { token });
    return data;
  },

  /** Where to sign in with the source. This browser keeps what lets it, and no other, finish. */
  async authorizeUserAccessLink(token: string): Promise<string> {
    const { data } = await publicAuthClient.post<{ authorizationUrl: string; browserKey: string }>(
      `${BASE_URL}/user-access/link/authorize`,
      { token }
    );
    keepLinkSignIn(data.authorizationUrl, data.browserKey);
    return data.authorizationUrl;
  },

  async optOutUserAccessLink(token: string): Promise<void> {
    await publicAuthClient.post(`${BASE_URL}/user-access/link/opt-out`, { token });
  },

  /** Finishes a sign-in started from an emailed link. Always 200; `success` says how it went. */
  async completeUserAccessLink(
    code: string,
    state: string
  ): Promise<{ success: boolean; connectorName?: string; error_message?: string }> {
    const { data } = await publicAuthClient.post<{ success: boolean; connectorName?: string; error_message?: string }>(
      `${BASE_URL}/user-access/link/complete`,
      { code, state, browserKey: takeLinkSignIn(state) }
    );
    return data;
  },
};
