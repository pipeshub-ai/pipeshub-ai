import { create } from 'zustand';
import { resetStoreOnSessionEnd } from '@/lib/api/session-cache';
import { immer } from 'zustand/middleware/immer';
import { devtools } from 'zustand/middleware';
import { revalidateSwrNamespace, SWR_NS } from '@/lib/api/swr-cache';
import type {
  Connector,
  ConnectorScope,
  TeamFilterTab,
  PersonalFilterTab,
  ConnectorConfig,
  ConnectorSchemaResponse,
  PanelFormData,
  PanelTab,
  PanelView,
  SyncStrategy,
  AuthCardState,
  ConnectionCheckState,
  ConnectorInstance,
  InstancePanelTab,
  ConnectorStatsResponse,
  LocalSyncStatus,
} from './types';
import { CONNECTOR_INSTANCE_STATUS } from './constants';
import { filterConnectorsForScope } from './utils/filter-connectors-by-scope';
import { mergeConfigWithSchema, initializeFormData } from './utils/config-merge';
import { evaluateConditionalDisplay } from './utils/conditional-display';
import { authSchemaForInstance } from './utils/auth-schema-for-instance';
import {
  isNoneAuthType,
  isOAuthType,
  isConnectorConfigAuthenticated,
} from './utils/auth-helpers';

export type SyncToggleDirection = 'on' | 'off';

/** Rows from `GET` OAuth registrations list; shared by OAuthAppSelector and panel validation. */
export type ConnectorOAuthAppListRow = {
  _id: string;
  oauthInstanceName?: string;
  oauth_instance_name?: string;
  config?: Record<string, unknown>;
  appGroup?: string;
  /** The caller's own OAuth app, which only they can see and use. */
  personal?: boolean;
};

type OAuthAppsListPhase = 'idle' | 'loading' | 'ready';

// ========================================
// Store shape
// ========================================

interface ConnectorsState {
  // ── Data ──────────────────────────────────────────────────────
  /** Connectors from the registry endpoint (all available). */
  registryConnectors: Connector[];
  /** Connectors from the active/configured endpoint. */
  activeConnectors: Connector[];

  // ── UI ────────────────────────────────────────────────────────
  searchQuery: string;
  teamFilterTab: TeamFilterTab;
  personalFilterTab: PersonalFilterTab;
  error: string | null;

  // ── Panel state ───────────────────────────────────────────────
  isPanelOpen: boolean;
  panelConnector: Connector | null;
  panelConnectorId: string | null;
  panelActiveTab: PanelTab;
  panelView: PanelView;
  /** Bumped after OAuth completes so Authorize tab remounts with fresh config. */
  oauthAuthorizeUiEpoch: number;

  // ── Schema + Config ───────────────────────────────────────────
  connectorSchema: ConnectorSchemaResponse['schema'] | null;
  connectorConfig: ConnectorConfig | null;
  isLoadingSchema: boolean;
  isLoadingConfig: boolean;
  schemaError: string | null;

  // ── Form state ────────────────────────────────────────────────
  formData: PanelFormData;
  formErrors: Record<string, string>;
  conditionalDisplay: Record<string, boolean>;

  // ── Auth state ────────────────────────────────────────────────
  selectedAuthType: string;
  authState: AuthCardState | 'authenticating';
  isAuthTypeImmutable: boolean;
  disableCredentialEditWhenLinked: boolean;

  // ── Create mode ───────────────────────────────────────────────
  instanceName: string;
  instanceNameError: string | null;
  selectedScope: 'personal' | 'team';

  // ── Records selection ─────────────────────────────────────────
  selectedRecords: string[];
  availableRecords: { id: string; name: string }[];
  isLoadingRecords: boolean;

  // ── Save state ────────────────────────────────────────────────
  isSavingAuth: boolean;
  isSavingConfig: boolean;
  saveError: string | null;
  connectionCheck: ConnectionCheckState;

  // ── Instance page state ───────────────────────────────────────
  /** Connector type instances list */
  instances: ConnectorInstance[];
  /** Per-instance config data keyed by connector _key */
  instanceConfigs: Record<string, ConnectorConfig>;
  /** Per-instance stats data keyed by connector _key */
  instanceStats: Record<string, ConnectorStatsResponse['data']>;
  /** Per-instance local sync watcher runtime status keyed by connector _key */
  localSyncStatuses: Record<string, LocalSyncStatus>;
  /**
   * Connectors whose sync is being turned on or off and the server has not answered yet.
   * Turning sync on can take seconds (the connector connects to its source first), and the
   * request may start from the card's switch or the setup dialog; the card reads this either way.
   */
  syncTogglePending: Record<string, SyncToggleDirection>;
  /** Currently selected instance for management panel */
  selectedInstance: ConnectorInstance | null;
  /** Is management panel open */
  isInstancePanelOpen: boolean;
  /** Active tab in management panel */
  instancePanelTab: InstancePanelTab;
  /** The connector type info for the type page header */
  connectorTypeInfo: Connector | null;
  /** Show configuration success dialog */
  showConfigSuccessDialog: boolean;
  /** The connector a save switched off, which the success dialog is turning back on by itself. */
  autoStartingId: string | null;
  /** Newly created connector ID (for success dialog) */
  newlyConfiguredConnectorId: string | null;
  /** That connector's type: its dialog shows on that type's page only. */
  newlyConfiguredConnectorType: string | null;
  /** Bumped after connector list should refetch (create/save/delete). */
  catalogRefreshToken: number;
  /** IDs of instances we've optimistically removed; filtered out of list updates until the backend stops returning them. */
  deletedInstanceIds: string[];
  /** IDs whose removal the server accepted: a list read before it still says otherwise, so they stay DELETING. */
  removingInstanceIds: string[];

  /** OAuth registration list for the open panel (OAuth auth type); avoids duplicate list fetches. */
  oauthAppsList: ConnectorOAuthAppListRow[];
  oauthAppsListPhase: OAuthAppsListPhase;
  oauthAppsListFetchError: string | null;
  /** Connector type the current list / in-flight fetch applies to. */
  oauthAppsListConnectorType: string;
  /**
   * Post-hydration snapshot of OAUTH credential fields (`oauthConfigId` excluded) for edit-mode
   * dirty detection. `key` is `${panelConnectorId}:${linkedOAuthRegistrationId}`.
   */
  oauthCredentialBaseline: { key: string; values: Record<string, unknown> } | null;
  /**
   * Incremented when schema/config reloads or the panel resets so the Authenticate tab
   * re-runs OAuth credential hydration and captures a fresh baseline.
   */
  oauthCredentialBaselineTick: number;
  /** OAuth registration whose stored secrets the admin asked to see; '' when none. */
  revealedOAuthAppId: string;

  // ── Actions ───────────────────────────────────────────────────
  setRegistryConnectors: (connectors: Connector[]) => void;
  /** `scope`: the catalog this list is for; a held removal of that scope the list omits is kept. */
  setActiveConnectors: (connectors: Connector[], scope?: ConnectorScope) => void;
  setSearchQuery: (query: string) => void;
  setTeamFilterTab: (tab: TeamFilterTab) => void;
  setPersonalFilterTab: (tab: PersonalFilterTab) => void;
  setError: (error: string | null) => void;

  // Panel actions
  openPanel: (connector: Connector, connectorId?: string, scope?: ConnectorScope) => void;
  bumpCatalogRefresh: () => void;
  bumpOAuthAuthorizeUiEpoch: () => void;
  /**
   * After GET /config proves OAuth (or not), mirror `isAuthenticated` onto the open panel row
   * and matching catalog/instance rows so Authorize/Configure gates update before list refetch.
   */
  syncConnectorInstanceAuthFlags: (instanceId: string, authenticated: boolean) => void;
  closePanel: () => void;
  setPanelActiveTab: (tab: PanelTab) => void;
  setPanelView: (view: PanelView) => void;
  setSchemaAndConfig: (
    schema: ConnectorSchemaResponse['schema'],
    config?: ConnectorConfig
  ) => void;
  setAuthFormValue: (name: string, value: unknown) => void;
  setSyncFormValue: (key: string, value: unknown) => void;
  setFilterFormValue: (
    section: 'sync' | 'indexing',
    name: string,
    value: unknown
  ) => void;
  setSelectedAuthType: (authType: string) => void;
  setAuthState: (state: AuthCardState | 'authenticating') => void;
  setInstanceName: (name: string) => void;
  setInstanceNameError: (error: string | null) => void;
  setDisableCredentialEditWhenLinked: (disable: boolean) => void;
  setSelectedScope: (scope: 'personal' | 'team') => void;
  setSelectedRecords: (records: string[]) => void;
  setAvailableRecords: (records: { id: string; name: string }[]) => void;
  setIsLoadingSchema: (loading: boolean) => void;
  setIsLoadingConfig: (loading: boolean) => void;
  setSchemaError: (error: string | null) => void;
  setIsSavingAuth: (saving: boolean) => void;
  setIsSavingConfig: (saving: boolean) => void;
  setSaveError: (error: string | null) => void;
  setConnectionCheck: (check: ConnectionCheckState) => void;
  /** Set or clear individual form error keys. Pass `null` to remove a key. */
  mergeFormErrors: (patch: Record<string, string | null | undefined>) => void;
  clearOAuthAppsListState: () => void;
  beginOAuthAppsListFetch: (connectorType: string) => void;
  finishOAuthAppsListFetch: (
    connectorType: string,
    result: { ok: true; apps: ConnectorOAuthAppListRow[] } | { ok: false; error: string }
  ) => void;
  /** When a list fetch is cancelled (effect cleanup), avoid leaving the store stuck in `loading`. */
  cancelOAuthAppsListFetchIfPending: (connectorType: string) => void;
  setOAuthCredentialBaseline: (
    baseline: { key: string; values: Record<string, unknown> } | null
  ) => void;
  setRevealedOAuthAppId: (id: string) => void;
  setIsLoadingRecords: (loading: boolean) => void;
  setSyncStrategy: (strategy: SyncStrategy) => void;
  setSyncInterval: (minutes: number) => void;
  reset: () => void;

  // Instance page actions
  setInstances: (instances: ConnectorInstance[]) => void;
  setInstanceConfig: (connectorId: string, config: ConnectorConfig) => void;
  setInstanceStats: (connectorId: string, stats: ConnectorStatsResponse['data']) => void;

  /** Merge one connector into active list + instance list + selected instance (no full refetch). */
  upsertConnectorInstance: (updated: Connector) => void;
  /** Drop cached config/stats for one instance (e.g. after delete starts). */
  removeConnectorInstanceCaches: (connectorId: string) => void;
  /** Remove an instance from active list + instance list + clear selection/panel. */
  removeConnectorInstance: (connectorId: string) => void;
  /** The server accepted its removal (or the removal ended with `status`, when given): DELETING until then. */
  setInstanceRemoving: (connectorId: string, removing: boolean, status?: string | null) => void;
  setLocalSyncStatus: (connectorId: string, status: LocalSyncStatus) => void;
  clearLocalSyncStatus: (connectorId: string) => void;
  setSyncTogglePending: (connectorId: string, direction: SyncToggleDirection) => void;
  clearSyncTogglePending: (connectorId: string) => void;
  clearInstanceData: () => void;
  setSelectedInstance: (instance: ConnectorInstance | null) => void;
  openInstancePanel: (instance: ConnectorInstance) => void;
  closeInstancePanel: () => void;
  setInstancePanelTab: (tab: InstancePanelTab) => void;
  setConnectorTypeInfo: (connector: Connector | null) => void;
  setShowConfigSuccessDialog: (show: boolean) => void;
  setAutoStartingId: (id: string | null) => void;
  setNewlyConfiguredConnectorId: (id: string | null, type?: string) => void;
  /** Update the name of a connector instance in all relevant store slices. */
  renameConnectorInstance: (connectorId: string, newName: string) => void;
}

// ========================================
// Default form data
// ========================================

const idleConnectionCheck: ConnectionCheckState = { status: 'idle', message: null };

const defaultFormData: PanelFormData = {
  auth: {},
  sync: {
    selectedStrategy: 'MANUAL',
    scheduledConfig: { intervalMinutes: 60, timezone: 'UTC' },
    customValues: {},
  },
  filters: {
    sync: {},
    indexing: {},
  },
};

// ========================================
// Initial state
// ========================================

const initialState = {
  // Data
  registryConnectors: [] as Connector[],
  activeConnectors: [] as Connector[],

  // UI
  searchQuery: '',
  teamFilterTab: 'all' as TeamFilterTab,
  personalFilterTab: 'all' as PersonalFilterTab,
  error: null as string | null,

  // Panel
  isPanelOpen: false,
  panelConnector: null as Connector | null,
  panelConnectorId: null as string | null,
  panelActiveTab: 'authenticate' as PanelTab,
  panelView: 'tabs' as PanelView,
  oauthAuthorizeUiEpoch: 0,

  // Schema + Config
  connectorSchema: null as ConnectorSchemaResponse['schema'] | null,
  connectorConfig: null as ConnectorConfig | null,
  isLoadingSchema: false,
  isLoadingConfig: false,
  schemaError: null as string | null,

  // Form
  formData: { ...defaultFormData },
  formErrors: {} as Record<string, string>,
  conditionalDisplay: {} as Record<string, boolean>,

  // Auth
  selectedAuthType: '',
  authState: 'empty' as AuthCardState | 'authenticating',
  isAuthTypeImmutable: false,
  disableCredentialEditWhenLinked: false,

  // Create mode
  instanceName: '',
  instanceNameError: null as string | null,
  selectedScope: 'team' as 'personal' | 'team',

  // Records
  selectedRecords: [] as string[],
  availableRecords: [] as { id: string; name: string }[],
  isLoadingRecords: false,

  // Save
  isSavingAuth: false,
  isSavingConfig: false,
  saveError: null as string | null,
  connectionCheck: { ...idleConnectionCheck },

  // Instance page
  instances: [] as ConnectorInstance[],
  instanceConfigs: {} as Record<string, ConnectorConfig>,
  instanceStats: {} as Record<string, ConnectorStatsResponse['data']>,
  localSyncStatuses: {} as Record<string, LocalSyncStatus>,
  syncTogglePending: {} as Record<string, SyncToggleDirection>,
  selectedInstance: null as ConnectorInstance | null,
  isInstancePanelOpen: false,
  instancePanelTab: 'overview' as InstancePanelTab,
  connectorTypeInfo: null as Connector | null,
  showConfigSuccessDialog: false,
  autoStartingId: null as string | null,
  newlyConfiguredConnectorId: null as string | null,
  newlyConfiguredConnectorType: null as string | null,
  catalogRefreshToken: 0,
  deletedInstanceIds: [] as string[],
  removingInstanceIds: [] as string[],

  oauthAppsList: [] as ConnectorOAuthAppListRow[],
  oauthAppsListPhase: 'idle' as OAuthAppsListPhase,
  oauthAppsListFetchError: null as string | null,
  oauthAppsListConnectorType: '',
  oauthCredentialBaseline: null as { key: string; values: Record<string, unknown> } | null,
  oauthCredentialBaselineTick: 0,
  revealedOAuthAppId: '',
};

// Panel-specific fields to reset when closing
const panelResetState = {
  isPanelOpen: false,
  panelConnector: null as Connector | null,
  panelConnectorId: null as string | null,
  panelActiveTab: 'authenticate' as PanelTab,
  panelView: 'tabs' as PanelView,
  oauthAuthorizeUiEpoch: 0,
  connectorSchema: null as ConnectorSchemaResponse['schema'] | null,
  connectorConfig: null as ConnectorConfig | null,
  isLoadingSchema: false,
  isLoadingConfig: false,
  schemaError: null as string | null,
  formData: { ...defaultFormData },
  formErrors: {} as Record<string, string>,
  conditionalDisplay: {} as Record<string, boolean>,
  selectedAuthType: '',
  authState: 'empty' as AuthCardState | 'authenticating',
  isAuthTypeImmutable: false,
  instanceName: '',
  instanceNameError: null as string | null,
  /** Intentionally omitted: closing the panel must not reset catalog scope (personal vs team). */
  selectedRecords: [] as string[],
  availableRecords: [] as { id: string; name: string }[],
  isLoadingRecords: false,
  isSavingAuth: false,
  isSavingConfig: false,
  saveError: null as string | null,
  connectionCheck: { ...idleConnectionCheck },

  oauthAppsList: [] as ConnectorOAuthAppListRow[],
  oauthAppsListPhase: 'idle' as OAuthAppsListPhase,
  oauthAppsListFetchError: null as string | null,
  oauthAppsListConnectorType: '',
  oauthCredentialBaseline: null as { key: string; values: Record<string, unknown> } | null,
  revealedOAuthAppId: '',
};

// ========================================
// Store
// ========================================

export const useConnectorsStore = create<ConnectorsState>()(
  devtools(
    immer((set, _get) => ({
      ...initialState,

      // ── Existing actions ──

      setRegistryConnectors: (connectors) =>
        set((s) => {
          const blocked = new Set(s.deletedInstanceIds);
          s.registryConnectors = blocked.size
            ? connectors.filter((c) => !c._key || !blocked.has(c._key))
            : connectors;
        }),

      setActiveConnectors: (connectors, scope) =>
        set((s) => {
          const blocked = new Set(s.deletedInstanceIds);
          const removing = new Set(s.removingInstanceIds);
          const kept = blocked.size ? connectors.filter((c) => !c._key || !blocked.has(c._key)) : connectors;
          if (!removing.size) {
            s.activeConnectors = kept;
            return;
          }
          // A held row of this catalog the list no longer has stays until its card's own poll sees the removal end.
          const listed = new Set(kept.map((c) => c._key));
          const unlisted = scope
            ? filterConnectorsForScope(
                s.activeConnectors.filter((c) => c._key && removing.has(c._key) && !listed.has(c._key)),
                scope,
              )
            : [];
          s.activeConnectors = [
            ...kept.map((c) => (c._key && removing.has(c._key) ? { ...c, status: CONNECTOR_INSTANCE_STATUS.DELETING } : c)),
            ...unlisted.map((c) => ({ ...c, status: CONNECTOR_INSTANCE_STATUS.DELETING })),
          ];
        }),

      setSearchQuery: (query) =>
        set((s) => {
          s.searchQuery = query;
        }),

      setTeamFilterTab: (tab) =>
        set((s) => {
          s.teamFilterTab = tab;
        }),

      setPersonalFilterTab: (tab) =>
        set((s) => {
          s.personalFilterTab = tab;
        }),

      setError: (error) =>
        set((s) => {
          s.error = error;
        }),

      // ── Panel actions ──

      openPanel: (connector, connectorId, scope) =>
        set((s) => {
          s.oauthAppsList = [];
          s.oauthAppsListPhase = 'idle';
          s.oauthAppsListFetchError = null;
          s.oauthAppsListConnectorType = '';

          s.isPanelOpen = true;
          s.panelConnector = connector;
          s.panelConnectorId = connectorId ?? null;
          if (scope) {
            s.selectedScope = scope;
          }
          // Open tab: authenticated → Configure; OAuth pending consent → Authorize; else → Authenticate.
          const listAuthType = connector.authType ?? '';
          const rowAuthenticated = isConnectorConfigAuthenticated(connector);
          // Legacy guard: Gmail/Drive Workspace team connectors were migrated from OAUTH→CUSTOM.
          // Old DB rows still carry authType:"OAUTH" but the schema no longer supports it, so
          // opening on the Authorize tab would show an unusable OAuth consent button.
          const LEGACY_WORKSPACE_TEAM_TYPES = ['Gmail Workspace', 'Drive Workspace'];
          const isLegacyWorkspaceOAuth =
            LEGACY_WORKSPACE_TEAM_TYPES.includes(connector.type ?? '') &&
            scope === 'team' &&
            isOAuthType(listAuthType);
          if (
            connectorId &&
            (rowAuthenticated ||
              (isNoneAuthType(listAuthType) && connector.isConfigured === true))
          ) {
            s.panelActiveTab = 'configure';
          } else if (connectorId && isOAuthType(listAuthType) && !rowAuthenticated && !isLegacyWorkspaceOAuth) {
            s.panelActiveTab = 'authorize';
          } else {
            s.panelActiveTab = 'authenticate';
          }
          s.panelView = 'tabs';
          s.isAuthTypeImmutable = !!connectorId;
          s.connectionCheck = { ...idleConnectionCheck };

          // Existing instance: drop cached schema/config immediately so we never use another
          // instance's `isAuthenticated` before GET /config returns (fixes wrong Authorize tab).
          if (connectorId) {
            s.selectedAuthType = connector.authType ?? '';
            s.connectorSchema = null;
            s.connectorConfig = null;
            s.isLoadingSchema = true;
            s.isLoadingConfig = true;
          }

          // New instance: clear any previous panel schema/config/form so we never
          // flash or save against another instance's state.
          if (!connectorId) {
            s.connectorSchema = null;
            s.connectorConfig = null;
            s.isLoadingSchema = false;
            s.isLoadingConfig = false;
            s.schemaError = null;
            s.formData = { ...defaultFormData };
            s.formErrors = {};
            s.conditionalDisplay = {};
            s.selectedAuthType = '';
            s.authState = 'empty';
            // Default instance label to catalog row display name.
            s.instanceName = (connector.name ?? '').trim();
            s.instanceNameError = null;
            s.selectedRecords = [];
            s.availableRecords = [];
            s.isLoadingRecords = false;
            s.isSavingAuth = false;
            s.isSavingConfig = false;
            s.saveError = null;
            s.oauthCredentialBaseline = null;
            s.oauthCredentialBaselineTick += 1;
          }
        }),

      bumpCatalogRefresh: () => {
        set((s) => {
          s.catalogRefreshToken += 1;
        });
        revalidateSwrNamespace(SWR_NS.teamConnectorLists);
        revalidateSwrNamespace(SWR_NS.connectorConfigs);
      },

      bumpOAuthAuthorizeUiEpoch: () =>
        set((s) => {
          s.oauthAuthorizeUiEpoch += 1;
        }),

      syncConnectorInstanceAuthFlags: (instanceId, authenticated) =>
        set((s) => {
          if (!instanceId) return;
          if (s.panelConnectorId === instanceId && s.panelConnector) {
            s.panelConnector.isAuthenticated = authenticated;
          }
          const acIdx = s.activeConnectors.findIndex((c) => c._key === instanceId);
          if (acIdx >= 0) {
            s.activeConnectors[acIdx].isAuthenticated = authenticated;
          }
          const inIdx = s.instances.findIndex((i) => i._key === instanceId);
          if (inIdx >= 0) {
            s.instances[inIdx].isAuthenticated = authenticated;
          }
          if (s.selectedInstance?._key === instanceId) {
            s.selectedInstance.isAuthenticated = authenticated;
          }
        }),

      closePanel: () =>
        set((s) => {
          Object.assign(s, panelResetState);
          s.oauthCredentialBaselineTick += 1;
        }),

      setPanelActiveTab: (tab) =>
        set((s) => {
          s.panelActiveTab = tab;
        }),

      setPanelView: (view) =>
        set((s) => {
          s.panelView = view;
        }),

      setSchemaAndConfig: (schema, config) =>
        set((s) => {
          s.oauthCredentialBaseline = null;
          s.revealedOAuthAppId = '';
          s.oauthCredentialBaselineTick += 1;
          s.connectorSchema = schema;
          s.connectorConfig = config ?? null;

          const merged = mergeConfigWithSchema(config ?? null, schema);
          const configAuthType = config?.authType || '';
          const supportedTypes = schema.auth?.supportedAuthTypes ?? [];
          // Stored authType may be from a migration (e.g. OAUTH→CUSTOM). If the schema no
          // longer lists it, fall through to the schema default.
          const schemaSupportsStored =
            !configAuthType || supportedTypes.includes(configAuthType);
          const authType =
            (schemaSupportsStored ? configAuthType : '') ||
            supportedTypes[0] ||
            '';

          s.selectedAuthType = authType;
          const formData = initializeFormData(merged, authType);
          // The schedule offered at first setup is not for a connector that already syncs without a saved strategy:
          // it runs by hand, as its Settings say, and saving another change must not start a schedule.
          if (
            config &&
            !config.config?.sync?.selectedStrategy &&
            s.panelConnector?.lastSyncFinishedAtTimestamp &&
            schema.sync?.supportedStrategies?.includes('MANUAL')
          ) {
            formData.sync.selectedStrategy = 'MANUAL';
          }
          s.formData = formData;
          // Which fields this instance shows and requires depends on what it has saved; decided
          // once here, so the form's rendering and validation read a plain schema.
          if (schema.auth) {
            s.connectorSchema = {
              ...schema,
              auth: authSchemaForInstance(schema.auth, config ? formData.auth : null) ?? schema.auth,
            };
          }

          // Evaluate conditional display for auth
          const conditionalDisplay = evaluateConditionalDisplay(
            schema.auth?.conditionalDisplay,
            formData.auth
          );
          s.conditionalDisplay = conditionalDisplay;

          // Set auth state based on existing config
          if (isConnectorConfigAuthenticated(config)) {
            s.authState = 'success';
          } else if (isNoneAuthType(authType)) {
            s.authState = 'success';
          } else {
            s.authState = 'empty';
          }

          // If the panel was waiting on OAuth consent but auth type is no longer OAuth
          // (schema migration), reset to Authenticate tab so the fields are visible.
          if (s.panelActiveTab === 'authorize' && !isOAuthType(authType)) {
            s.panelActiveTab = 'authenticate';
          }
        }),

      setAuthFormValue: (name, value) =>
        set((s) => {
          if (value === undefined) {
            delete s.formData.auth[name];
          } else {
            s.formData.auth[name] = value;
          }
          // Clear error for this field
          delete s.formErrors[name];
          // Re-evaluate conditional display
          const schema = s.connectorSchema;
          if (schema?.auth?.conditionalDisplay) {
            const newDisplay = evaluateConditionalDisplay(
              schema.auth.conditionalDisplay,
              s.formData.auth
            );
            s.conditionalDisplay = newDisplay;
          }
        }),

      setSyncFormValue: (key, value) =>
        set((s) => {
          s.formData.sync.customValues[key] = value;
          delete s.formErrors[key];
        }),

      setFilterFormValue: (section, name, value) =>
        set((s) => {
          if (value === undefined) {
            delete s.formData.filters[section][name];
          } else {
            s.formData.filters[section][name] = value;
          }
        }),

      setSelectedAuthType: (authType) =>
        set((s) => {
          if (s.isAuthTypeImmutable) return;
          s.selectedAuthType = authType;
          s.connectionCheck = { ...idleConnectionCheck };

          // Re-initialize auth form data for this auth type
          const schema = s.connectorSchema;
          if (schema) {
            const merged = mergeConfigWithSchema(null, schema);
            const formData = initializeFormData(merged, authType);
            s.formData.auth = formData.auth;

            // Re-evaluate conditional display
            if (schema.auth?.conditionalDisplay) {
              s.conditionalDisplay = evaluateConditionalDisplay(
                schema.auth.conditionalDisplay,
                formData.auth
              );
            }
          }
        }),

      setAuthState: (state) =>
        set((s) => {
          s.authState = state;
        }),

      setInstanceName: (name) =>
        set((s) => {
          s.instanceName = name;
          s.instanceNameError = null;
        }),

      setInstanceNameError: (error) =>
        set((s) => {
          s.instanceNameError = error;
        }),

      setDisableCredentialEditWhenLinked: (disable) =>
        set((s) => {
          s.disableCredentialEditWhenLinked = disable;
        }),

      setSelectedScope: (scope) =>
        set((s) => {
          s.selectedScope = scope;
        }),

      setSelectedRecords: (records) =>
        set((s) => {
          s.selectedRecords = records;
        }),

      setAvailableRecords: (records) =>
        set((s) => {
          s.availableRecords = records;
        }),

      setIsLoadingSchema: (loading) =>
        set((s) => {
          s.isLoadingSchema = loading;
        }),

      setIsLoadingConfig: (loading) =>
        set((s) => {
          s.isLoadingConfig = loading;
        }),

      setSchemaError: (error) =>
        set((s) => {
          s.schemaError = error;
        }),

      setIsSavingAuth: (saving) =>
        set((s) => {
          s.isSavingAuth = saving;
        }),

      setIsSavingConfig: (saving) =>
        set((s) => {
          s.isSavingConfig = saving;
        }),

      setSaveError: (error) =>
        set((s) => {
          s.saveError = error;
        }),

      setConnectionCheck: (check) =>
        set((s) => {
          s.connectionCheck = check;
        }),

      mergeFormErrors: (patch) =>
        set((s) => {
          for (const [k, v] of Object.entries(patch)) {
            if (v === null || v === undefined || v === '') {
              delete s.formErrors[k];
            } else {
              s.formErrors[k] = v;
            }
          }
        }),

      clearOAuthAppsListState: () =>
        set((s) => {
          s.oauthAppsList = [];
          s.oauthAppsListPhase = 'idle';
          s.oauthAppsListFetchError = null;
          s.oauthAppsListConnectorType = '';
        }),

      beginOAuthAppsListFetch: (connectorType) =>
        set((s) => {
          s.oauthAppsListPhase = 'loading';
          s.oauthAppsListFetchError = null;
          s.oauthAppsList = [];
          s.oauthAppsListConnectorType = connectorType;
        }),

      finishOAuthAppsListFetch: (connectorType, result) =>
        set((s) => {
          if (s.oauthAppsListConnectorType !== connectorType || s.oauthAppsListPhase !== 'loading') {
            return;
          }
          s.oauthAppsListPhase = 'ready';
          if (result.ok === true) {
            s.oauthAppsList = result.apps;
            s.oauthAppsListFetchError = null;
          } else if (result.ok === false) {
            s.oauthAppsList = [];
            s.oauthAppsListFetchError = result.error;
          }
        }),

      cancelOAuthAppsListFetchIfPending: (connectorType) =>
        set((s) => {
          if (s.oauthAppsListConnectorType !== connectorType || s.oauthAppsListPhase !== 'loading') {
            return;
          }
          s.oauthAppsList = [];
          s.oauthAppsListPhase = 'idle';
          s.oauthAppsListFetchError = null;
          s.oauthAppsListConnectorType = '';
        }),

      setOAuthCredentialBaseline: (baseline) =>
        set((s) => {
          s.oauthCredentialBaseline = baseline;
        }),

      setRevealedOAuthAppId: (id) =>
        set((s) => {
          s.revealedOAuthAppId = id;
        }),

      setIsLoadingRecords: (loading) =>
        set((s) => {
          s.isLoadingRecords = loading;
        }),

      setSyncStrategy: (strategy) =>
        set((s) => {
          s.formData.sync.selectedStrategy = strategy;
        }),

      setSyncInterval: (minutes) =>
        set((s) => {
          s.formData.sync.scheduledConfig.intervalMinutes = minutes;
        }),

      // ── Instance page actions ──

      setInstances: (instances) =>
        set((s) => {
          s.instances = instances;
          const sid = s.selectedInstance?._key;
          if (sid) {
            const updated = instances.find((i) => i._key === sid);
            if (updated) s.selectedInstance = updated;
          }
        }),

      setInstanceConfig: (connectorId, config) =>
        set((s) => {
          s.instanceConfigs[connectorId] = config;
        }),

      setInstanceStats: (connectorId, stats) =>
        set((s) => {
          s.instanceStats[connectorId] = stats;
        }),

      upsertConnectorInstance: (updatedRow) =>
        set((s) => {
          const id = updatedRow._key;
          if (!id) return;
          // A row read before an accepted removal must not undo DELETING (see setInstanceRemoving).
          const updated = s.removingInstanceIds.includes(id)
            ? { ...updatedRow, status: CONNECTOR_INSTANCE_STATUS.DELETING }
            : updatedRow;

          const mergeRow = <T extends Connector>(row: T): T => ({ ...row, ...updated } as T);

          const acIdx = s.activeConnectors.findIndex((c) => c._key === id);
          if (acIdx >= 0) {
            s.activeConnectors[acIdx] = mergeRow(s.activeConnectors[acIdx]);
          } else {
            s.activeConnectors.push({ ...updated });
          }

          const inIdx = s.instances.findIndex((c) => c._key === id);
          if (inIdx >= 0) {
            s.instances[inIdx] = mergeRow(s.instances[inIdx] as ConnectorInstance);
          }

          if (s.selectedInstance?._key === id) {
            s.selectedInstance = mergeRow(s.selectedInstance as ConnectorInstance);
          }
        }),

      removeConnectorInstanceCaches: (connectorId) =>
        set((s) => {
          if (!connectorId) return;
          delete s.instanceConfigs[connectorId];
          delete s.instanceStats[connectorId];
          delete s.syncTogglePending[connectorId];
        }),

      setInstanceRemoving: (connectorId, removing, status) => {
        set((s) => {
          s.removingInstanceIds = s.removingInstanceIds.filter((id) => id !== connectorId);
          if (removing) s.removingInstanceIds.push(connectorId);
        });
        _get().upsertConnectorInstance({
          _key: connectorId,
          status: removing ? CONNECTOR_INSTANCE_STATUS.DELETING : (status ?? null),
        } as Connector);
      },

      removeConnectorInstance: (connectorId) =>
        set((s) => {
          if (!connectorId) return;
          s.removingInstanceIds = s.removingInstanceIds.filter((id) => id !== connectorId);
          s.activeConnectors = s.activeConnectors.filter((c) => c._key !== connectorId);
          s.instances = s.instances.filter((i) => i._key !== connectorId);
          s.registryConnectors = s.registryConnectors.filter((c) => c._key !== connectorId);
          delete s.instanceConfigs[connectorId];
          delete s.instanceStats[connectorId];
          delete s.localSyncStatuses[connectorId];
          delete s.syncTogglePending[connectorId];
          if (!s.deletedInstanceIds.includes(connectorId)) {
            s.deletedInstanceIds.push(connectorId);
          }
          if (s.selectedInstance?._key === connectorId) {
            s.selectedInstance = null;
            s.isInstancePanelOpen = false;
            s.instancePanelTab = 'overview';
          }
        }),

      setLocalSyncStatus: (connectorId, status) =>
        set((s) => {
          s.localSyncStatuses[connectorId] = status;
        }),

      clearLocalSyncStatus: (connectorId) =>
        set((s) => {
          delete s.localSyncStatuses[connectorId];
        }),

      setSyncTogglePending: (connectorId, direction) =>
        set((s) => {
          s.syncTogglePending[connectorId] = direction;
        }),

      clearSyncTogglePending: (connectorId) =>
        set((s) => {
          delete s.syncTogglePending[connectorId];
        }),

      // Configs stay, keyed by instance: reopening a type page within the SWR window shows them with no request.
      clearInstanceData: () =>
        set((s) => {
          s.instances = [];
          s.instanceStats = {};
          s.localSyncStatuses = {};
        }),

      setSelectedInstance: (instance) =>
        set((s) => {
          s.selectedInstance = instance;
        }),

      openInstancePanel: (instance) =>
        set((s) => {
          s.selectedInstance = instance;
          s.isInstancePanelOpen = true;
          s.instancePanelTab = 'overview';
        }),

      closeInstancePanel: () =>
        set((s) => {
          s.isInstancePanelOpen = false;
          s.selectedInstance = null;
          s.instancePanelTab = 'overview';
        }),

      setInstancePanelTab: (tab) =>
        set((s) => {
          s.instancePanelTab = tab;
        }),

      setConnectorTypeInfo: (connector) =>
        set((s) => {
          s.connectorTypeInfo = connector;
        }),

      setShowConfigSuccessDialog: (show) =>
        set((s) => {
          s.showConfigSuccessDialog = show;
          if (!show) s.autoStartingId = null;
        }),

      setAutoStartingId: (id) =>
        set((s) => {
          s.autoStartingId = id;
        }),

      setNewlyConfiguredConnectorId: (id, type) =>
        set((s) => {
          s.newlyConfiguredConnectorId = id;
          s.newlyConfiguredConnectorType = type ?? null;
        }),

      renameConnectorInstance: (connectorId, newName) =>
        set((s) => {
          if (!connectorId || !newName?.trim()) return;
          const acIdx = s.activeConnectors.findIndex((c) => c._key === connectorId);
          if (acIdx >= 0) {
            s.activeConnectors[acIdx].name = newName;
          }
          const inIdx = s.instances.findIndex((i) => i._key === connectorId);
          if (inIdx >= 0) {
            s.instances[inIdx].name = newName;
          }
          if (s.selectedInstance?._key === connectorId) {
            s.selectedInstance.name = newName;
          }
          if (s.panelConnector?._key === connectorId) {
            s.panelConnector.name = newName;
          }
        }),

      reset: () => set(() => ({ ...initialState })),
    })),
    { name: 'connectors-store' }
  )
);

resetStoreOnSessionEnd(useConnectorsStore);
