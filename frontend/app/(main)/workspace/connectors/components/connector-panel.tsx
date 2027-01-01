'use client';

import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { useLingeringValue } from '@/lib/hooks/use-lingering-value';
import { Flex, Tabs, Box, Button, Text } from '@radix-ui/themes';
import React, { useEffect, useCallback, useRef, useState } from 'react';
import { ConnectorIcon, MaterialIcon } from '@/app/components/ui';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import {
  claimStoredSettingsError,
  storedSettingsMessageKey,
  type StoredSettingsErrorKind,
} from '@/lib/api/stored-settings-error';
import { StoredSettingsBanner, StoredSettingsReplacingNote } from '@/app/components/stored-settings-banner';
import {
  WorkspaceRightPanel,
  useWorkspaceRightPanelBodyRefresh,
  useWorkspaceDrawerNestedModalHost,
} from '@/app/(main)/workspace/components/workspace-right-panel';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { DisableFirstDialog } from './disable-first-dialog';
import { AuthenticateTab } from './authenticate-tab';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';
import { AuthorizeTab } from './authorize-tab';
import { ConfigureTab } from './configure-tab';
import { SelectRecordsPage } from './select-records-page';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { useToastStore } from '@/lib/store/toast-store';
import { useConnectorsStore } from '../store';
import { AuthenticateSkeleton, AuthorizeSkeleton, ConfigureSkeleton } from './setup-form-skeletons';
import { ConnectorsApi } from '../api';
import {
  isNoneAuthType,
  isOAuthType,
  isConnectorConfigAuthenticated,
  isConnectorInstanceAuthenticatedForUi,
  resolveOAuthFieldVisibility,
} from '../utils/auth-helpers';
import { trimAuthPayloadForApi, trimConnectorConfig, stripLinkedOAuthAppCredentials } from '../utils/trim-config';
import { withServerReason } from '../utils/failure-messages';
import { collectSyncCustomFieldErrors, syncCustomFieldErrorMessage } from '../utils/sync-custom-fields-validation';
import { connectorTypeKey, localizeSyncField } from '../utils/localize-sync-field';
import {
  visibleAuthSchemaFields,
  collectAuthFieldErrors,
} from './authenticate-tab/auth-step-validation';
import { useConnectorOAuthPopup } from './authenticate-tab/use-connector-oauth-popup';
import { useCanEditLinkedOAuthApp, useCanEnterOAuthClient } from './authenticate-tab/use-can-enter-oauth-client';
import {
  collectSyncFilterErrors,
  hasAnySyncFiltersSelected,
  isManualIndexingEnabled,
} from '../utils/sync-filter-save-guards';
import type { PanelTab } from '../types';
import { getConnectorDocumentationUrl } from '../utils/connector-metadata';
import { isLocalFsConfigReadOnly } from '../utils/local-fs-helpers';
import { browserOAuthBaseUrl } from '@/lib/api/frontend-public-url';

let connectionCheckSeq = 0;

/** Someone who may not enter an OAuth client (a member on a team connector) must pick an OAuth app before save. */
function oauthAppSelectionError(
  selectedAuthType: string,
  oauthConfigId: unknown,
  isProfileInitialized: boolean,
  mayEnterOAuthClient: boolean | null
): string | null {
  if (selectedAuthType !== 'OAUTH' || !isProfileInitialized || mayEnterOAuthClient !== false) {
    return null;
  }
  if (
    oauthConfigId === undefined ||
    oauthConfigId === null ||
    (typeof oauthConfigId === 'string' && oauthConfigId.trim() === '')
  ) {
    return 'Please select an OAuth app.';
  }
  return null;
}

/** Scroll the connector panel body to the first invalid sync custom field (matches auth step UX). */
function scrollToFirstSyncCustomFieldError(
  syncCustomFields: { name: string }[],
  syncFieldErrors: Record<string, string>
) {
  const name = syncCustomFields.find((f) => syncFieldErrors[f.name])?.name;
  if (!name) return;
  requestAnimationFrame(() => {
    document
      .querySelector(`[data-ph-field="${name}"]`)
      ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  });
}

// ========================================
// Component
// ========================================

export function ConnectorPanel() {
  const router = useRouter();
  const { t } = useTranslation();
  const isAdmin = useUserStore(selectIsAdmin);
  const mayEnterOAuthClient = useCanEnterOAuthClient();
  const mayEditLinkedOAuthApp = useCanEditLinkedOAuthApp();
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const addToast = useToastStore((s) => s.addToast);
  // Stored connector settings that cannot be read (SECRET_KEY) or were changed by someone else. Saving over an
  // unreadable value is disabled; the banner says why.
  const [storedSettingsError, setStoredSettingsError] = useState<StoredSettingsErrorKind | null>(null);
  // Set by the banner's "Replace stored settings": the form opens empty (as for a new connector), every secret field
  // is required, and the auth save is sent as an explicit replacement.
  const [replacing, setReplacing] = useState(false);
  const storedSettingsMessage = useCallback(
    (err: unknown): string | null => {
      const kind = claimStoredSettingsError(err);
      if (!kind) return null;
      setStoredSettingsError(kind);
      return t(storedSettingsMessageKey(kind));
    },
    [t],
  );
  const {
    isPanelOpen,
    panelConnector,
    panelConnectorId,
    panelActiveTab,
    panelView,
    connectorSchema,
    connectorConfig,
    isLoadingSchema,
    isLoadingConfig,
    isSavingAuth,
    isSavingConfig,
    authState,
    selectedAuthType,
    instanceName,
    instanceNameError,
    formData,
    conditionalDisplay,
    registryConnectors,
    closePanel,
    setPanelActiveTab,
    setSchemaAndConfig,
    setIsLoadingSchema,
    setSelectedAuthType,
    setIsLoadingConfig,
    setSchemaError,
    setInstanceName,
    setInstanceNameError,
    mergeFormErrors,
    setIsSavingAuth,
    setIsSavingConfig,
    setSaveError,
    setAuthState,
    setShowConfigSuccessDialog,
    setAutoStartingId,
    setNewlyConfiguredConnectorId,
    bumpCatalogRefresh,
    oauthAuthorizeUiEpoch,
    selectedScope,
    connectionCheck,
    setConnectionCheck,
  } = useConnectorsStore();

  const openInstancePanel = useConnectorsStore((s) => s.openInstancePanel);

  const [syncSaveConfirmOpen, setSyncSaveConfirmOpen] = useState(false);
  const [syncSaveConfirmKind, setSyncSaveConfirmKind] = useState<'manual' | 'wide_sync' | null>(null);
  const [disableFirstConfigSaveOpen, setDisableFirstConfigSaveOpen] = useState(false);
  /** The connector this panel switched off so that its settings can be saved; they turn it back on. */
  const switchedOffRef = useRef<string | null>(null);
  useEffect(() => {
    if (!isPanelOpen) switchedOffRef.current = null;
  }, [isPanelOpen]);
  /**
   * Credentials that passed the check, kept while the admin confirms disabling the connector they
   * were entered for. The panel stays mounted when it closes, so they name that connector.
   */
  const [authAwaitingDisable, setAuthAwaitingDisable] = useState<{
    connectorId: string;
    auth: Record<string, unknown>;
  } | null>(null);
  // Stays a moment after it clears, so the dialog closes with its animation.
  const { value: shownAuthAwaitingDisable, open: authAwaitingDisableOpen } = useLingeringValue(authAwaitingDisable);
  /** Counts edit-mode auth saves, so only the latest one clears the saving state. */
  const authSaveGenRef = useRef(0);
  /**
   * Counts panel sessions: closing, opening or switching connector starts a new one, so a save
   * from a closed session can't touch a reopened panel for the same connector. A store
   * subscription runs as the store changes, before any save can finish after it.
   */
  const panelSessionRef = useRef(0);
  useEffect(
    () =>
      useConnectorsStore.subscribe((state, prev) => {
        if (state.isPanelOpen !== prev.isPanelOpen || state.panelConnectorId !== prev.panelConnectorId) {
          panelSessionRef.current += 1;
        }
      }),
    []
  );
  useEffect(() => {
    if (authAwaitingDisable && (!isPanelOpen || authAwaitingDisable.connectorId !== panelConnectorId)) {
      setAuthAwaitingDisable(null);
    }
  }, [isPanelOpen, panelConnectorId, authAwaitingDisable]);

  const connectorPanelNestedModalHost = useWorkspaceDrawerNestedModalHost(isPanelOpen);

  const isCreateMode = !panelConnectorId;
  const isLoading = isLoadingSchema || isLoadingConfig;
  const connectorName = panelConnector?.name ?? '';
  const connectorType = panelConnector?.type ?? '';
  const storedListAuthType = panelConnectorId ? (panelConnector?.authType ?? '') : '';
  const schemaTypes = connectorSchema?.auth?.supportedAuthTypes ?? [];
  // Once the schema is loaded, only treat the stored authType as authoritative if the
  // schema still supports it. This prevents the Authorize tab from persisting on
  // connectors whose auth type was migrated (e.g. OAUTH → CUSTOM).
  const resolvedListAuthForOAuth =
    storedListAuthType &&
    (!connectorSchema || schemaTypes.length === 0 || schemaTypes.includes(storedListAuthType))
      ? storedListAuthType
      : '';
  /** Prefer list row `authType` when editing an instance so tabs stay correct before config fetch. */
  const authTypeForOAuthUi =
    resolvedListAuthForOAuth ||
    selectedAuthType ||
    connectorConfig?.authType ||
    panelConnector?.authType ||
    '';
  const showAuthorizeTab = Boolean(panelConnectorId && isOAuthType(authTypeForOAuthUi));
  // Prefer schema-resolved selectedAuthType over the stored connectorConfig?.authType so that
  // connectors migrated from OAUTH→CUSTOM (old DB rows carry "OAUTH") still unlock the
  // Configure tab once CUSTOM credentials have been saved.
  const authTypeForConfigureGate =
    selectedAuthType || connectorConfig?.authType || panelConnector?.authType || '';
  /**
   * OAuth gate: inferred auth from GET `/config` (incl. nested tokens), explicit `false` on
   * config over stale list rows, else list-row while config omits a top-level flag.
   */
  const instanceAuthenticated = isConnectorInstanceAuthenticatedForUi(
    panelConnectorId,
    panelConnector,
    connectorConfig
  );
  const configureTabEnabled =
    Boolean(connectorConfig) &&
    (isNoneAuthType(authTypeForConfigureGate) ||
      !isOAuthType(authTypeForConfigureGate) ||
      instanceAuthenticated);
  const configReadOnly = isLocalFsConfigReadOnly(connectorType);
  // Use registry connector's display name so the panel always shows the type name
  // (e.g. "Pipeshub docs") rather than an instance name when creating a new connector.
  const connectorTypeName = registryConnectors.find((c) => c.type === connectorType)?.name ?? connectorName;

  const prevPanelTabRef = useRef<PanelTab | null>(null);
  // Only the latest refresh may apply its data or end the loading state.
  const refreshSeqRef = useRef(0);
  /** Bumped when the panel open-fetch effect re-runs or the drawer closes so stale requests cannot flip loaders. */
  const panelOpenFetchGen = useRef(0);

  // ── Fetch schema + config on panel open ──────────────────────
  useEffect(() => {
    if (!isPanelOpen || !connectorType) {
      panelOpenFetchGen.current += 1;
      return;
    }

    const gen = ++panelOpenFetchGen.current;
    setStoredSettingsError(null);
    setReplacing(false);
    const instanceKey = panelConnectorId ?? '';

    const fetchData = async () => {
      setIsLoadingSchema(true);
      setSchemaError(null);
      if (!isCreateMode) {
        setIsLoadingConfig(true);
      }
      try {
        if (isCreateMode) {
          const schemaRes = await ConnectorsApi.getConnectorSchema(connectorType);
          if (gen !== panelOpenFetchGen.current) return;
          const s = useConnectorsStore.getState();
          if (s.panelConnector?.type !== connectorType || (s.panelConnectorId ?? '') !== instanceKey) {
            return;
          }
          setSchemaAndConfig(schemaRes.schema);
        } else {
          const [schemaRes, configRes] = await Promise.all([
            ConnectorsApi.getConnectorSchema(connectorType),
            ConnectorsApi.getConnectorConfig(panelConnectorId!),
          ]);
          if (gen !== panelOpenFetchGen.current) return;
          const s = useConnectorsStore.getState();
          if (
            s.panelConnector?.type !== connectorType ||
            s.panelConnectorId !== panelConnectorId
          ) {
            return;
          }
          setSchemaAndConfig(schemaRes.schema, configRes);
        }
      } catch (err: unknown) {
        if (gen !== panelOpenFetchGen.current) return;
        const s = useConnectorsStore.getState();
        if (s.panelConnector?.type !== connectorType || (s.panelConnectorId ?? '') !== instanceKey) {
          return;
        }
        const kind = claimStoredSettingsError(err);
        if (kind) setStoredSettingsError(kind);
        const message = getUserFacingErrorMessage(err, 'We couldn\'t load this connector\'s settings. Please try again in a moment.');
        setSchemaError(message);
      } finally {
        if (gen === panelOpenFetchGen.current) {
          setIsLoadingSchema(false);
          setIsLoadingConfig(false);
        }
      }
    };

    void fetchData();
  }, [isPanelOpen, connectorType, isCreateMode, panelConnectorId, setSchemaAndConfig, setSchemaError, setIsLoadingSchema, setIsLoadingConfig]);

  // If auth type changes away from OAuth, leave the Authorize tab value so Radix Tabs does not break.
  useEffect(() => {
    if (panelActiveTab === 'authorize' && !showAuthorizeTab) {
      setPanelActiveTab('authenticate');
    }
  }, [panelActiveTab, showAuthorizeTab, setPanelActiveTab]);

  /**
   * Do not stay on Configure when the instance is not authenticated (e.g. stale tab or API catch-up).
   * `instanceAuthenticated` uses {@link isConnectorInstanceAuthenticatedForUi}: config-based inference and
   * explicit `isAuthenticated:false` win over the catalog row so we do not bounce incorrectly during GET /config lag;
   * see ordering documented on that helper before changing deps or tab logic here.
   */
  useEffect(() => {
    if (!isPanelOpen || isLoading) return;
    if (panelActiveTab !== 'configure' || configureTabEnabled) return;
    // After `openPanel`, config is cleared until GET /config completes — do not use stale/absent config to switch tabs.
    if (panelConnectorId && !connectorConfig) return;
    if (showAuthorizeTab && !instanceAuthenticated) {
      setPanelActiveTab('authorize');
    } else {
      setPanelActiveTab('authenticate');
    }
  }, [
    isPanelOpen,
    isLoading,
    panelActiveTab,
    configureTabEnabled,
    showAuthorizeTab,
    instanceAuthenticated,
    panelConnectorId,
    connectorConfig,
    setPanelActiveTab,
  ]);

  /** Reload schema + config so the Authenticate tab shows saved credentials after navigating back. */
  const refreshPanelFromServer = useCallback(async () => {
    const id = useConnectorsStore.getState().panelConnectorId;
    const type = useConnectorsStore.getState().panelConnector?.type;
    if (!id || !type) return;
    const seq = ++refreshSeqRef.current;
    try {
      setIsLoadingConfig(true);
      const [schemaRes, configRes] = await Promise.all([
        ConnectorsApi.getConnectorSchema(type),
        ConnectorsApi.getConnectorConfig(id),
      ]);
      if (seq !== refreshSeqRef.current) return;
      const s = useConnectorsStore.getState();
      if (s.panelConnectorId !== id || s.panelConnector?.type !== type) return;
      setSchemaAndConfig(schemaRes.schema, configRes);
    } catch {
      // leave existing form; user can retry
    } finally {
      const s = useConnectorsStore.getState();
      if (seq === refreshSeqRef.current && s.panelConnectorId === id && s.panelConnector?.type === type) {
        setIsLoadingConfig(false);
      }
    }
  }, [setSchemaAndConfig, setIsLoadingConfig]);

  /**
   * Belt-and-suspenders re-fetch used after OAuth completion. Skips `setIsLoadingConfig` so
   * the panel body doesn't flash the full-panel loader — `checkAuthStatus` already committed the
   * authenticated config; this just ensures the Authenticate tab form data is also up-to-date.
   */
  const refreshPanelSilent = useCallback(async () => {
    const id = useConnectorsStore.getState().panelConnectorId;
    const type = useConnectorsStore.getState().panelConnector?.type;
    if (!id || !type) return;
    try {
      const [schemaRes, configRes] = await Promise.all([
        ConnectorsApi.getConnectorSchema(type),
        ConnectorsApi.getConnectorConfig(id),
      ]);
      const s = useConnectorsStore.getState();
      if (s.panelConnectorId !== id || s.panelConnector?.type !== type) return;
      setSchemaAndConfig(schemaRes.schema, configRes);
    } catch {
      // non-fatal — checkAuthStatus already committed the panel state
    }
  }, [setSchemaAndConfig]);

  const { requestRefresh: requestDrawerBodyRefresh, refreshNonce: drawerBodyRefreshNonce } =
    useWorkspaceRightPanelBodyRefresh();
  const { startOAuthPopup, isAuthenticating: isOAuthPopupBusy } = useConnectorOAuthPopup({
    onDrawerBodyRefresh: requestDrawerBodyRefresh,
    onAfterConnectorOAuthHydrate: refreshPanelSilent,
  });

  /**
   * Refetch config whenever the active tab changes (user click or programmatic), not only
   * via Radix `onValueChange` (programmatic `setPanelActiveTab` often skips that callback).
   */
  useEffect(() => {
    if (!isPanelOpen || !panelConnectorId) {
      prevPanelTabRef.current = null;
      return;
    }
    const prev = prevPanelTabRef.current;
    prevPanelTabRef.current = panelActiveTab;
    if (
      prev !== null &&
      prev !== panelActiveTab &&
      (panelActiveTab === 'authenticate' ||
        panelActiveTab === 'authorize' ||
        panelActiveTab === 'configure')
    ) {
      void refreshPanelFromServer();
    }
  }, [isPanelOpen, panelConnectorId, panelActiveTab, refreshPanelFromServer]);

  // ── Save handlers ────────────────────────────────────────────

  const resolveAuthenticateOrReturn = useCallback((): boolean => {
    if (!connectorSchema) {
      setSaveError(t('workspace.connectors.loadingConfig'));
      return false;
    }
    const disableCredEdit = useConnectorsStore.getState().disableCredentialEditWhenLinked;
    const { linkedOAuthAppId: oauthConfigIdStr, oauthFieldVisibility } = resolveOAuthFieldVisibility(
      formData.auth,
      connectorConfig,
      isCreateMode,
      { mayEditLinkedOAuthApp, mayEnterOAuthClient },
      disableCredEdit
    );

    const vFields = visibleAuthSchemaFields(
      connectorSchema.auth,
      selectedAuthType,
      conditionalDisplay,
      selectedAuthType === 'OAUTH' ? oauthFieldVisibility : null
    );
    const clearPatch: Record<string, null> = { oauthConfigId: null };
    if (selectedAuthType === 'OAUTH') {
      clearPatch.oauthInstanceName = null;
    }
    for (const f of vFields) {
      clearPatch[f.name] = null;
    }
    mergeFormErrors(clearPatch);
    setInstanceNameError(null);
    setSaveError(null);

    const oauthErrEarly = oauthAppSelectionError(
      selectedAuthType,
      oauthConfigIdStr,
      isProfileInitialized,
      mayEnterOAuthClient
    );
    if (oauthErrEarly) {
      mergeFormErrors({ oauthConfigId: oauthErrEarly });
      requestAnimationFrame(() => {
        document
          .querySelector('[data-ph-oauth-app-select]')
          ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      });
      return false;
    }

    if (selectedAuthType === 'OAUTH' && mayEnterOAuthClient === true && !oauthConfigIdStr) {
      const oauthAppName = (formData.auth.oauthInstanceName as string | undefined)?.trim();
      if (!oauthAppName) {
        mergeFormErrors({
          oauthInstanceName: t('workspace.connectors.authTab.oauthAppNameRequired'),
        });
        requestAnimationFrame(() => {
          document
            .querySelector('[data-ph-oauth-app-name]')
            ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        });
        return false;
      }
    }

    if (isCreateMode && !instanceName.trim()) {
      setInstanceNameError(t('workspace.actions.errors.instanceNameRequired'));
      requestAnimationFrame(() => {
        document
          .querySelector('[data-ph-connector-instance-name]')
          ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      });
      return false;
    }

    const fieldErrs = collectAuthFieldErrors(
      vFields,
      formData.auth,
      (f) => t('workspace.actions.validation.fieldRequired', { field: f.displayName }),
      (f) => t('workspace.actions.validation.fieldMustBeTrue', { field: f.displayName }),
      (f, error) => t(`workspace.actions.validation.${error}`, { field: f.displayName })
    );
    if (replacing) {
      // The old secret values cannot be read, so each required one has to be entered again. Optional secrets stay
      // optional: the server requires exactly the registry schema's required secret fields.
      for (const f of vFields) {
        const value = formData.auth[f.name];
        if (f.isSecret && f.required && !fieldErrs[f.name] && !(typeof value === 'string' && value.trim() !== '')) {
          fieldErrs[f.name] = t('storedSettings.replaceRequired');
        }
      }
    }
    if (Object.keys(fieldErrs).length > 0) {
      mergeFormErrors(fieldErrs);
      const first = Object.keys(fieldErrs)[0];
      requestAnimationFrame(() => {
        document
          .querySelector(`[data-ph-field="${first}"]`)
          ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      });
      return false;
    }

    return true;
  }, [
    connectorSchema,
    selectedAuthType,
    conditionalDisplay,
    formData.auth,
    connectorConfig,
    isProfileInitialized,
    isAdmin,
    mayEditLinkedOAuthApp,
    mayEnterOAuthClient,
    isCreateMode,
    instanceName,
    replacing,
    mergeFormErrors,
    setInstanceNameError,
    setSaveError,
    t,
  ]);

  /** Try the credentials before saving them; on failure the reason is shown on the Authenticate tab. */
  const passesConnectionCheck = useCallback(
    async (auth: Record<string, unknown>): Promise<boolean> => {
      const id = ++connectionCheckSeq;
      const isStale = () => useConnectorsStore.getState().connectionCheck.id !== id;
      setConnectionCheck({ status: 'checking', message: null, id });
      let message: string;
      try {
        const result = await ConnectorsApi.testConnection(connectorType, {
          auth,
          ...(selectedAuthType ? { authType: selectedAuthType } : {}),
          ...(panelConnectorId ? { connectorId: panelConnectorId } : {}),
        });
        if (isStale()) return false;
        if (result.success) {
          setConnectionCheck({ status: 'idle', message: null });
          return true;
        }
        message = result.message;
      } catch (err: unknown) {
        if (isStale()) return false;
        message = getUserFacingErrorMessage(
          err,
          t('workspace.connectors.authTab.connectionCheck.requestFailed')
        );
      }
      setConnectionCheck({ status: 'failed', message });
      requestAnimationFrame(() => {
        document
          .querySelector('[data-ph-connection-check-error]')
          ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
      });
      return false;
    },
    [connectorType, panelConnectorId, selectedAuthType, setConnectionCheck, t]
  );

  /** Edit mode: PUT /config/auth, then reload so the Configure tab reflects the saved credentials. */
  const saveEditedAuth = useCallback(async (editId: string, finalAuth: Record<string, unknown>) => {
    // The loading, error and tab state is the panel's, shared by every connector it shows: a save
    // that finishes after the panel moved on to another connector leaves that state alone.
    const editType = connectorType;
    const session = panelSessionRef.current;
    const isStillOpen = () => {
      const s = useConnectorsStore.getState();
      return (
        panelSessionRef.current === session &&
        s.panelConnectorId === editId &&
        s.panelConnector?.type === editType
      );
    };
    const saveGen = ++authSaveGenRef.current;
    setIsSavingAuth(true);
    try {
      setSaveError(null);

      await ConnectorsApi.saveAuthConfig(editId, {
        auth: {
          ...finalAuth,
          connectorScope: selectedScope,
        },
        baseUrl: browserOAuthBaseUrl(),
        ...(replacing ? { replaceUnreadable: true } : {}),
      });

      if (replacing) {
        setReplacing(false);
        setStoredSettingsError(null);
      }
      if (!isStillOpen()) {
        return;
      }
      let configRes: Awaited<ReturnType<typeof ConnectorsApi.getConnectorConfig>> | null = null;
      try {
        setIsLoadingConfig(true);
        const [schemaRes, fetched] = await Promise.all([
          ConnectorsApi.getConnectorSchema(connectorType),
          ConnectorsApi.getConnectorConfig(editId),
        ]);
        configRes = fetched;
        if (isStillOpen()) {
          setSchemaAndConfig(schemaRes.schema, configRes);
        }
      } catch {
        // Non-fatal — user can reopen panel
      } finally {
        if (isStillOpen()) {
          setIsLoadingConfig(false);
        }
      }

      if (!isStillOpen()) {
        return;
      }
      if (isOAuthType(selectedAuthType)) {
        setPanelActiveTab(
          isConnectorConfigAuthenticated(configRes) ? 'configure' : 'authorize'
        );
      } else {
        setPanelActiveTab('configure');
      }
    } catch (err: unknown) {
      if (isStillOpen()) {
        setSaveError(storedSettingsMessage(err) ?? getUserFacingErrorMessage(err, t('workspace.connectors.toasts.authSaveError')));
      }
    } finally {
      if (authSaveGenRef.current === saveGen) {
        setIsSavingAuth(false);
      }
    }
  }, [
    connectorType,
    selectedScope,
    selectedAuthType,
    setSchemaAndConfig,
    setIsLoadingConfig,
    setPanelActiveTab,
    setIsSavingAuth,
    setSaveError,
    replacing,
    t,
  ]);

  const handleSaveAuth = useCallback(async () => {
    if (!resolveAuthenticateOrReturn()) {
      return;
    }

    const trimmedAuth = trimAuthPayloadForApi(formData.auth);
    const finalAuth = useConnectorsStore.getState().disableCredentialEditWhenLinked
      ? stripLinkedOAuthAppCredentials(trimmedAuth)
      : trimmedAuth;

    if (connectorSchema?.supportsConnectionCheck && !(await passesConnectionCheck(finalAuth))) {
      return;
    }

    // The server refuses new credentials on an enabled connector: offer to disable it here, so
    // the admin keeps what they entered instead of leaving the panel to disable it.
    if (!isCreateMode && useConnectorsStore.getState().panelConnector?.isActive) {
      setAuthAwaitingDisable({ connectorId: panelConnectorId!, auth: finalAuth });
      return;
    }
    setIsSavingAuth(true);

    if (isCreateMode) {
      // Create mode: POST /connectors
      try {
        setSaveError(null);

        const result = (await ConnectorsApi.createConnectorInstance({
          connectorType,
          instanceName: instanceName.trim(),
          scope: selectedScope,
          authType: selectedAuthType,
          config: {
            auth: {
              ...finalAuth,
              connectorScope: selectedScope,
            },
          },
          baseUrl: browserOAuthBaseUrl(),
          ...(replacing ? { replaceUnreadable: true } : {}),
        })) as {
          connector?: { connectorId?: string };
          _key?: string;
          connectorId?: string;
        };

        if (replacing) {
          setReplacing(false);
          setStoredSettingsError(null);
        }
        const newConnectorId =
          result?.connector?.connectorId ?? result?._key ?? result?.connectorId;
        if (!newConnectorId) {
          setSaveError(t('workspace.connectors.errors.missingCreatedId'));
          return;
        }

        addToast({
          variant: 'success',
          title: t('workspace.connectors.toasts.createSuccess', {
            name: instanceName.trim(),
          }),
          duration: 3000,
        });

        useConnectorsStore.setState({
          panelConnectorId: newConnectorId,
          isAuthTypeImmutable: true,
        });

        // Load merged schema + saved config so the Configure tab enables and filters/sync hydrate.
        try {
          setIsLoadingConfig(true);
          const [schemaRes, configRes] = await Promise.all([
            ConnectorsApi.getConnectorSchema(connectorType),
            ConnectorsApi.getConnectorConfig(newConnectorId),
          ]);
          setSchemaAndConfig(schemaRes.schema, configRes);
        } catch (error) {
          setSaveError(withServerReason(t('workspace.connectors.errors.createdConfigUnavailable'), error));
        } finally {
          setIsLoadingConfig(false);
        }

        if (isNoneAuthType(selectedAuthType)) {
          setAuthState('success');
        }

        bumpCatalogRefresh();
        if (isOAuthType(selectedAuthType) && !isNoneAuthType(selectedAuthType)) {
          setPanelActiveTab('authorize');
        } else {
          setPanelActiveTab('configure');
        }
      } catch (err: unknown) {
        const message = storedSettingsMessage(err) ?? getUserFacingErrorMessage(err, t('workspace.connectors.toasts.createError'));
        setSaveError(message);
      } finally {
        setIsSavingAuth(false);
      }
    } else {
      await saveEditedAuth(panelConnectorId!, finalAuth);
    }
  }, [
    isCreateMode,
    saveEditedAuth,
    selectedScope,
    resolveAuthenticateOrReturn,
    connectorSchema,
    passesConnectionCheck,
    instanceName,
    connectorType,
    selectedAuthType,
    formData.auth,
    panelConnectorId,
    bumpCatalogRefresh,
    setSchemaAndConfig,
    setIsLoadingConfig,
    setAuthState,
    setPanelActiveTab,
    setIsSavingAuth,
    setSaveError,
    addToast,
    t,
    selectedScope,
    replacing,
  ]);

  const performSaveConfig = useCallback(async () => {
    // Backstop for the confirm dialogs, which can reach here without the footer button.
    if (configReadOnly) return;

    const currentConnectorId =
      panelConnectorId || useConnectorsStore.getState().panelConnectorId;

    if (!currentConnectorId) {
      setSaveError(t('workspace.connectors.errors.authenticateFirst'));
      return;
    }

    setSaveError(null);

    const syncCustomFields = connectorSchema?.sync?.customFields ?? [];
    const trimmedCustomValues = trimConnectorConfig(
      formData.sync.customValues
    ) as Record<string, unknown>;
    const typeKey = connectorTypeKey(connectorType);
    const syncFieldErrors = collectSyncCustomFieldErrors(
      syncCustomFields.map((field) => localizeSyncField(field, typeKey, t)),
      trimmedCustomValues,
      (field, error) => syncCustomFieldErrorMessage(t, field, error)
    );

    const syncErrorPatch: Record<string, string | null | undefined> = {};
    for (const f of syncCustomFields) {
      syncErrorPatch[f.name] = syncFieldErrors[f.name] ?? '';
    }
    mergeFormErrors(syncErrorPatch);

    if (Object.keys(syncFieldErrors).length > 0) {
      scrollToFirstSyncCustomFieldError(syncCustomFields, syncFieldErrors);
      return;
    }

    // Read before the save: closing the panel meanwhile clears it.
    const wasOn = switchedOffRef.current === currentConnectorId;

    try {
      setIsSavingConfig(true);
      const syncPayload: {
        selectedStrategy: string;
        customValues: Record<string, unknown>;
        scheduledConfig?: Record<string, unknown>;
        [key: string]: unknown;
      } = {
        selectedStrategy: formData.sync.selectedStrategy,
        customValues: trimmedCustomValues,
        // Spread custom values at the top level (required by backend for validation)
        ...trimmedCustomValues,
      };

      if (formData.sync.selectedStrategy === 'SCHEDULED') {
        syncPayload.scheduledConfig = {
          intervalMinutes: formData.sync.scheduledConfig.intervalMinutes ?? 60,
          ...(formData.sync.scheduledConfig.timezone
            ? { timezone: formData.sync.scheduledConfig.timezone }
            : {}),
          ...(formData.sync.scheduledConfig.startDateTime
            ? { startDateTime: formData.sync.scheduledConfig.startDateTime }
            : {}),
        };
      }

      await ConnectorsApi.saveFiltersSyncConfig(currentConnectorId, {
        sync: syncPayload,
        filters: {
          sync: { values: formData.filters.sync },
          indexing: { values: formData.filters.indexing },
        },
        baseUrl: browserOAuthBaseUrl(),
      });

      // After successful save, navigate to the connector type page
      // and show the success dialog
      const savedConnectorType = connectorType;
      const scope = useConnectorsStore.getState().selectedScope;

      // Close the configuration panel
      closePanel();

      // Navigate to connector type page with connectorType query param
      // and trigger the success dialog
      if (savedConnectorType) {
        setNewlyConfiguredConnectorId(currentConnectorId, savedConnectorType);
        setAutoStartingId(wasOn ? currentConnectorId : null);
        setShowConfigSuccessDialog(true);
        bumpCatalogRefresh();
        router.push(
          `/workspace/connectors/${scope}/?connectorType=${encodeURIComponent(savedConnectorType)}`
        );
      }
    } catch (err: unknown) {
      const message =
        storedSettingsMessage(err) ??
        (typeof err === 'object' && err !== null && 'message' in err
          ? String((err as { message: unknown }).message)
          : t('workspace.connectors.toasts.configSaveError'));
      // No toast here: the axios interceptor already raises one carrying this same
      // message (lib/api/error-toast.ts). This only drives the inline panel alert.
      setSaveError(message);
    } finally {
      setIsSavingConfig(false);
    }
  }, [
    panelConnectorId,
    formData,
    connectorSchema,
    configReadOnly,
    mergeFormErrors,
    closePanel,
    connectorType,
    router,
    setShowConfigSuccessDialog,
    setAutoStartingId,
    setNewlyConfiguredConnectorId,
    bumpCatalogRefresh,
    setSaveError,
    setIsSavingConfig,
    t,
  ]);

  const handleSaveConfig = useCallback(() => {
    if (configReadOnly) return;

    const currentConnectorId =
      panelConnectorId || useConnectorsStore.getState().panelConnectorId;

    if (!currentConnectorId) {
      setSaveError(t('workspace.connectors.errors.authenticateFirst'));
      return;
    }

    setSaveError(null);

    const syncCustomFields = connectorSchema?.sync?.customFields ?? [];
    const trimmedCustomValues = trimConnectorConfig(
      formData.sync.customValues
    ) as Record<string, unknown>;
    const typeKey = connectorTypeKey(connectorType);
    const syncFieldErrors = collectSyncCustomFieldErrors(
      syncCustomFields.map((field) => localizeSyncField(field, typeKey, t)),
      trimmedCustomValues,
      (field, error) => syncCustomFieldErrorMessage(t, field, error)
    );

    const syncErrorPatch: Record<string, string | null | undefined> = {};
    for (const f of syncCustomFields) {
      syncErrorPatch[f.name] = syncFieldErrors[f.name] ?? '';
    }
    mergeFormErrors(syncErrorPatch);

    if (Object.keys(syncFieldErrors).length > 0) {
      scrollToFirstSyncCustomFieldError(syncCustomFields, syncFieldErrors);
      return;
    }

    const syncFields = connectorSchema?.filters?.sync?.schema?.fields;
    const firstSyncFilterError = Object.values(
      collectSyncFilterErrors(syncFields, formData.filters.sync)
    )[0];
    if (firstSyncFilterError) {
      setSaveError(firstSyncFilterError);
      addToast({ variant: 'error', title: firstSyncFilterError, duration: 4500 });
      return;
    }

    const manualOn = isManualIndexingEnabled(formData.filters.indexing);
    const hasSync = hasAnySyncFiltersSelected(syncFields, formData.filters.sync);

    setSyncSaveConfirmKind(manualOn ? 'manual' : hasSync ? null : 'wide_sync');

    // Active-connector check comes first: disable, save and turn it back on in one step. Its dialog
    // carries the sync-settings warning.
    if (panelConnector?.isActive) {
      setDisableFirstConfigSaveOpen(true);
      return;
    }

    // For already-disabled connectors, warn about risky sync settings.
    if (manualOn || !hasSync) {
      setSyncSaveConfirmOpen(true);
      return;
    }

    void performSaveConfig();
  }, [
    panelConnectorId,
    panelConnector,
    connectorSchema,
    configReadOnly,
    formData.sync.customValues,
    formData.filters.sync,
    formData.filters.indexing,
    mergeFormErrors,
    performSaveConfig,
    setSaveError,
    addToast,
    connectorType,
    t,
  ]);

  const syncSaveWarning =
    syncSaveConfirmKind === 'manual'
      ? t('workspace.connectors.syncSaveConfirm.manualMessage')
      : syncSaveConfirmKind === 'wide_sync'
        ? t('workspace.connectors.syncSaveConfirm.wideSyncMessage')
        : undefined;

  const handleConfirmSyncSave = useCallback(() => {
    setSyncSaveConfirmOpen(false);
    // The active-connector check runs before the sync-confirm dialog opens,
    // so the connector is guaranteed to be inactive by the time we reach here.
    void performSaveConfig();
  }, [performSaveConfig]);

  const isAuthReady =
    authState === 'success' || isNoneAuthType(selectedAuthType);

  const handleBackFromConfigure = useCallback(async () => {
    await refreshPanelFromServer();
    if (showAuthorizeTab) {
      setPanelActiveTab('authorize');
    } else {
      setPanelActiveTab('authenticate');
    }
  }, [refreshPanelFromServer, showAuthorizeTab, setPanelActiveTab]);

  const handleBackFromAuthorize = useCallback(async () => {
    await refreshPanelFromServer();
    setPanelActiveTab('authenticate');
  }, [refreshPanelFromServer, setPanelActiveTab]);

  // When the panel was opened via "Manage Configuration" from the InstanceManagementPanel,
  // panelConnectorId matches an entry in `instances`. Use that to wire up the back button.
  // The selector is scoped to only the one matching instance so that unrelated instance
  // updates (e.g. background status polling) do not cause ConnectorPanel to re-render.
  const sourceInstance = useConnectorsStore((s) =>
    s.panelConnectorId
      ? (s.instances.find((i) => i._key === s.panelConnectorId) ?? null)
      : null
  );

  const handleBackToInstance = useCallback(() => {
    if (!sourceInstance) return;
    closePanel();
    openInstancePanel(sourceInstance);
  }, [sourceInstance, closePanel, openInstancePanel]);

  const footerConfig = getFooterConfig({
    panelView,
    panelActiveTab,
    isAuthReady,
    hasConnectorId: !!panelConnectorId,
    authTypeForConfigureGate,
    instanceAuthenticated,
    isSavingAuth,
    isCheckingConnection: connectionCheck.status === 'checking',
    isSavingConfig,
    isLoadingSchema,
    isLoadingConfig,
    configReadOnly,
    instanceNameMissing: isCreateMode && !instanceName.trim(),
    onNext: handleSaveAuth,
    onSave: handleSaveConfig,
    labels: {
      instanceNameRequired: t('workspace.actions.errors.instanceNameRequired'),
      next: t('common.next'),
      createConnector: t('workspace.connectors.createConnector'),
      testingConnection: t('workspace.connectors.authTab.connectionCheck.testing'),
      saving: t('action.saving'),
      cancel: t('action.cancel'),
      loadingConfig: t('workspace.connectors.loadingConfig'),
      saveConfig: t('workspace.connectors.saveConfig'),
      completeAuthForSave: t('workspace.connectors.tooltips.authFirst'),
      continueToConfigure: t('workspace.connectors.continueToConfiguration'),
      oauthInProgress: t('workspace.connectors.oauthSigningIn'),
      authBeforeConfigure: t('workspace.connectors.authRequiredBeforeConfig'),
      backToAuth: t('workspace.connectors.backToCredentials'),
      backFromConfigure: t('workspace.connectors.backFromConfigure'),
      configReadOnly: t('workspace.connectors.configTab.localFsDesktopOnlySaveTooltip'),
    },
    onContinueFromAuthorize: async () => {
      await refreshPanelFromServer();
      setPanelActiveTab('configure');
    },
    onBackFromConfigure: handleBackFromConfigure,
    onBackFromAuthorize: handleBackFromAuthorize,
    isOAuthPopupBusy,
  });

  // ── Header ───────────────────────────────────────────────────

  const documentationUrl = getConnectorDocumentationUrl(
    panelConnector,
    connectorSchema != null ? (connectorSchema.documentationLinks ?? []) : undefined
  );

  const headerActions = documentationUrl ? (
    <Button
      variant="outline"
      color="gray"
      size="1"
      aria-label={t('workspace.actions.documentation')}
      onClick={() => {
        window.open(documentationUrl, '_blank', 'noopener,noreferrer');
      }}
      style={{ cursor: 'pointer', gap: 'var(--space-1)' }}
    >
      <MaterialIcon name="open_in_new" size={14} color="var(--gray-11)" />
      <Text size="1">{t('workspace.actions.documentation')}</Text>
    </Button>
  ) : null;

  /** The banner's "Replace stored settings": load the form without the unreadable config, as for a new connector. */
  const startReplacing = useCallback(async () => {
    const instance = useConnectorsStore.getState().panelConnector;
    setIsLoadingSchema(true);
    try {
      const schemaRes = await ConnectorsApi.getConnectorSchema(connectorType);
      setSchemaAndConfig(schemaRes.schema);
      // The auth type of an existing connector cannot change: the empty form is for the one it has.
      if (instance?.authType) setSelectedAuthType(instance.authType);
      setSchemaError(null);
      setSaveError(null);
      setReplacing(true);
    } catch (err: unknown) {
      setSaveError(getUserFacingErrorMessage(err, t('workspace.connectors.toasts.authSaveError')));
    } finally {
      setIsLoadingSchema(false);
    }
  }, [connectorType, setSchemaAndConfig, setSelectedAuthType, setSchemaError, setSaveError, setIsLoadingSchema, t]);

  /** Create mode: the form is already empty; the next create is sent as an explicit replacement of the type's
   *  unreadable stored OAuth apps, with every secret field required. */
  const startReplacingOnCreate = useCallback(() => {
    setSaveError(null);
    setReplacing(true);
  }, [setSaveError]);

  // ── Render panel icon as img (connector icon) ────────────────

  const panelIcon = panelConnector ? (
    <ConnectorIcon type={panelConnector.type} size={16} />
  ) : undefined;

  return (
    <>
    <WorkspaceRightPanel
      open={isPanelOpen}
      onOpenChange={(open) => {
        if (!open) closePanel();
      }}
      title={t('workspace.connectors.configPanelTitle', { name: connectorTypeName })}
      icon={panelIcon}
      onBack={sourceInstance ? handleBackToInstance : undefined}
      headerActions={headerActions}
      hideFooter={panelView === 'select-records'}
      primaryLabel={footerConfig.primaryLabel}
      primaryIconEnd={footerConfig.primaryIconEnd}
      primaryDisabled={footerConfig.primaryDisabled || (storedSettingsError === 'unreadable' && !replacing)}
      primaryLoading={footerConfig.primaryLoading}
      primaryTooltip={footerConfig.primaryTooltip}
      onPrimaryClick={footerConfig.onPrimary}
      secondaryLabel={footerConfig.secondaryLabel}
      secondaryIcon={footerConfig.secondaryIcon}
      onSecondaryClick={footerConfig.onSecondary}
    >
      {panelView === 'select-records' && !isLoading ? (
        <SelectRecordsPage />
      ) : (
        <Flex direction="column" style={{ height: '100%' }}>
          <StoredSettingsBanner
            kind={replacing ? null : storedSettingsError}
            onReplace={isAdmin ? (isCreateMode ? startReplacingOnCreate : startReplacing) : undefined}
          />
          {replacing && <StoredSettingsReplacingNote />}
          {/* ── Tab bar ── */}
          <Tabs.Root
            value={panelActiveTab}
            onValueChange={(v) => {
              const tab = v as PanelTab;
              if (tab === 'configure' && !configureTabEnabled) return;
              setPanelActiveTab(tab);
            }}
          >
            <AnimatedTabsList
              style={{
                borderBottom: '1px solid var(--gray-a6)',
                // Stays in view while the panel body scrolls. The body has padding, so reach up over it
                // (margin) and give it back inside the bar (padding). Solid, so rows scrolling under it do not show through.
                justifyContent: 'center',
                position: 'sticky',
                top: 'calc(-1 * var(--space-4))',
                zIndex: 5,
                // Same on the sides, so the bar spans the panel edge to edge
                margin: 'calc(-1 * var(--space-4)) calc(-1 * var(--space-4)) 0',
                padding: 'var(--space-4) var(--space-4) 0',
                background: 'var(--olive-2)',
              }}
            >
              <Tabs.Trigger value="authenticate">
                {t('workspace.connectors.tabs.authenticate')}
              </Tabs.Trigger>
              {showAuthorizeTab ? (
                <Tabs.Trigger value="authorize">{t('workspace.connectors.tabs.authorize')}</Tabs.Trigger>
              ) : null}
              <Tabs.Trigger
                value="configure"
                disabled={!configureTabEnabled}
                style={!configureTabEnabled ? { opacity: 0.5, cursor: 'not-allowed' } : undefined}
              >
                {t('workspace.connectors.tabs.configureRecords')}
              </Tabs.Trigger>
            </AnimatedTabsList>

            {/* Loading replaces only the body, so the tab bar (and its sliding underline) stays mounted */}
            {isLoading ? (
              <Box style={{ paddingTop: 16 }}>
                {panelActiveTab === 'configure' ? (
                  <ConfigureSkeleton label={t('workspace.connectors.loadingConfig')} />
                ) : panelActiveTab === 'authorize' ? (
                  <AuthorizeSkeleton label={t('workspace.connectors.loadingConfig')} />
                ) : (
                  <AuthenticateSkeleton
                    label={t('workspace.connectors.loadingConfig')}
                    creating={!panelConnectorId}
                    authType={
                      selectedAuthType || panelConnector?.authType || panelConnector?.supportedAuthTypes?.[0] || ''
                    }
                    authMethods={panelConnector?.supportedAuthTypes?.length ?? 0}
                    docLinks={panelConnector?.documentationLinks?.length ?? 0}
                  />
                )}
              </Box>
            ) : (
            <Box style={{ paddingTop: 16 }}>
              <Tabs.Content value="authenticate">
                <AuthenticateTab />
              </Tabs.Content>
              {showAuthorizeTab ? (
                <Tabs.Content value="authorize">
                  <AuthorizeTab
                    key={`authorize-${panelConnectorId ?? 'new'}-${oauthAuthorizeUiEpoch}-${instanceAuthenticated ? '1' : '0'}-${drawerBodyRefreshNonce}`}
                    startOAuthPopup={startOAuthPopup}
                    isAuthenticating={isOAuthPopupBusy}
                  />
                </Tabs.Content>
              ) : null}
              <Tabs.Content value="configure">
                <ConfigureTab readOnly={configReadOnly} />
              </Tabs.Content>
            </Box>
            )}
          </Tabs.Root>
        </Flex>
      )}
    </WorkspaceRightPanel>
    <ConfirmationDialog
      open={syncSaveConfirmOpen}
      onOpenChange={setSyncSaveConfirmOpen}
      container={connectorPanelNestedModalHost}
      title={t('workspace.connectors.syncSaveConfirm.title')}
      message={syncSaveWarning ?? ''}
      confirmLabel={t('workspace.connectors.syncSaveConfirm.confirm')}
      cancelLabel={t('workspace.connectors.syncSaveConfirm.cancel')}
      confirmVariant="primary"
      onConfirm={handleConfirmSyncSave}
    />
    {panelConnectorId && (
      <DisableFirstDialog
        open={disableFirstConfigSaveOpen}
        onOpenChange={setDisableFirstConfigSaveOpen}
        connectorId={panelConnectorId}
        connectorName={connectorName || connectorTypeName}
        actionLabel={t('workspace.connectors.disableFirstDialog.actions.saveConfig')}
        disabledNoticeSource={connectorType}
        forConfigSave
        recordsWhenOff={panelConnector?.recordsWhenOff}
        restarts
        warning={syncSaveWarning}
        onSwitchedOff={() => {
          switchedOffRef.current = panelConnectorId;
        }}
        onProceed={performSaveConfig}
        container={connectorPanelNestedModalHost}
      />
    )}
    {shownAuthAwaitingDisable && shownAuthAwaitingDisable.connectorId === panelConnectorId && (
      <DisableFirstDialog
        open={authAwaitingDisableOpen}
        onOpenChange={(open) => {
          if (!open) setAuthAwaitingDisable(null);
        }}
        connectorId={shownAuthAwaitingDisable.connectorId}
        connectorName={connectorName || connectorTypeName}
        actionLabel={t('workspace.connectors.disableFirstDialog.actions.saveAuth')}
        disabledNoticeSource={connectorType}
        forConfigSave
        recordsWhenOff={panelConnector?.recordsWhenOff}
        onSwitchedOff={() => {
          // Stays off until the Configure step is saved, which turns it back on.
          switchedOffRef.current = shownAuthAwaitingDisable.connectorId;
        }}
        onProceed={() => saveEditedAuth(shownAuthAwaitingDisable.connectorId, shownAuthAwaitingDisable.auth)}
        container={connectorPanelNestedModalHost}
      />
    )}
    </>
  );
}

// ========================================
// Sub-components
// ========================================


// ========================================
// Footer config helper
// ========================================

interface FooterConfig {
  primaryLabel: string;
  /** Material icon shown after the primary label, e.g. 'arrow_forward' for a Continue step. */
  primaryIconEnd?: string;
  primaryDisabled: boolean;
  primaryLoading: boolean;
  primaryTooltip?: string;
  onPrimary?: () => void;
  secondaryLabel: string;
  secondaryIcon?: string;
  onSecondary?: () => void;
}

function getFooterConfig({
  panelView,
  panelActiveTab,
  isAuthReady: _isAuthReady,
  hasConnectorId,
  authTypeForConfigureGate,
  instanceAuthenticated,
  isSavingAuth,
  isCheckingConnection,
  isSavingConfig,
  isLoadingSchema,
  isLoadingConfig,
  configReadOnly,
  instanceNameMissing,
  onNext,
  onSave,
  labels,
  onContinueFromAuthorize,
  onBackFromConfigure,
  onBackFromAuthorize,
  isOAuthPopupBusy,
}: {
  panelView: string;
  panelActiveTab: PanelTab;
  isAuthReady: boolean;
  hasConnectorId: boolean;
  authTypeForConfigureGate: string;
  instanceAuthenticated: boolean;
  isSavingAuth: boolean;
  isCheckingConnection: boolean;
  isSavingConfig: boolean;
  isLoadingSchema: boolean;
  isLoadingConfig: boolean;
  configReadOnly: boolean;
  /** Creating an instance without a name: Next waits for one. */
  instanceNameMissing: boolean;
  onNext: () => void;
  onSave: () => void;
  labels: {
    instanceNameRequired: string;
    next: string;
    createConnector: string;
    testingConnection: string;
    saving: string;
    cancel: string;
    loadingConfig: string;
    saveConfig: string;
    completeAuthForSave: string;
    continueToConfigure: string;
    oauthInProgress: string;
    authBeforeConfigure: string;
    backToAuth: string;
    backFromConfigure: string;
    configReadOnly: string;
  };
  onContinueFromAuthorize: () => void | Promise<void>;
  onBackFromConfigure: () => void | Promise<void>;
  onBackFromAuthorize: () => void | Promise<void>;
  isOAuthPopupBusy: boolean;
}): FooterConfig {
  if (panelView === 'select-records') {
    // Footer is hidden for select-records (handled inside that component)
    return {
      primaryLabel: '',
      primaryDisabled: true,
      primaryLoading: false,
      secondaryLabel: '',
    };
  }

  if (panelActiveTab === 'authenticate') {
    return {
      // A new connector is created on this step, so say so; an existing one just moves on
      primaryLabel: isCheckingConnection ? labels.testingConnection : hasConnectorId ? labels.next : labels.createConnector,
      /**
       * The required name gates this button like every other create form. The other
       * credential fields are checked on click, since which of them apply
       * depends on the connector's schema.
       */
      primaryDisabled: isSavingAuth || isCheckingConnection || instanceNameMissing,
      primaryLoading: isSavingAuth || isCheckingConnection,
      primaryTooltip: isSavingAuth
        ? labels.saving
        : instanceNameMissing
          ? labels.instanceNameRequired
          : undefined,
      onPrimary: onNext,
      secondaryLabel: labels.cancel,
    };
  }

  if (panelActiveTab === 'authorize') {
    return {
      primaryLabel: labels.continueToConfigure,
      primaryIconEnd: 'arrow_forward',
      primaryDisabled: !instanceAuthenticated || isOAuthPopupBusy,
      primaryLoading: isOAuthPopupBusy,
      primaryTooltip: isOAuthPopupBusy
        ? labels.oauthInProgress
        : !instanceAuthenticated
          ? labels.authBeforeConfigure
          : undefined,
      onPrimary: onContinueFromAuthorize,
      secondaryLabel: labels.backToAuth,
      secondaryIcon: 'arrow_back',
      onSecondary: () => {
        void onBackFromAuthorize();
      },
    };
  }

  // configure tab
  const configureSaveAllowed =
    hasConnectorId &&
    (instanceAuthenticated ||
      isNoneAuthType(authTypeForConfigureGate) ||
      !isOAuthType(authTypeForConfigureGate));

  const configTooltip = configReadOnly
    ? labels.configReadOnly
    : !hasConnectorId
    ? labels.completeAuthForSave
    : !configureSaveAllowed
    ? labels.authBeforeConfigure
    : isLoadingSchema || isLoadingConfig
    ? labels.loadingConfig
    : undefined;

  return {
    primaryLabel: labels.saveConfig,
    primaryDisabled:
      configReadOnly || !configureSaveAllowed || isSavingConfig || isLoadingSchema || isLoadingConfig,
    primaryLoading: isSavingConfig,
    primaryTooltip: configTooltip,
    onPrimary: onSave,
    secondaryLabel: labels.backFromConfigure,
    secondaryIcon: 'arrow_back',
    onSecondary: () => {
      void onBackFromConfigure();
    },
  };
}
