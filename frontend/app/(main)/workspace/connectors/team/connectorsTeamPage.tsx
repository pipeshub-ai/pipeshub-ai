'use client';

import { useEffect, useLayoutEffect, useCallback, useMemo, useRef, useState, Suspense } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Button } from '@radix-ui/themes';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import { useFeatureFlagsStore, selectCustomSourcesEnabled, selectFeatureFlagsKnown, selectFeatureFlagsLoaded, selectVectorStoreRebuildEnabled } from '@/lib/store/feature-flags-store';
import { useToastStore } from '@/lib/store/toast-store';
import { getUserFacingErrorMessage } from '@/lib/api/api-error';
import { describeFailure, isUntoldFailure } from '@/lib/api/error-description';
import { toastApiFailure } from '@/lib/api/error-toast';
import { CONNECTOR_LISTS_ITEM, refreshListsThenInstances, toastItemFailures } from '../utils/failure-messages';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { EnterpriseFeatureNotice } from '@/config';
import useSWR from 'swr';
import { SWR_NS, SWR_POLICY, writeSwrKey } from '@/lib/api/swr-cache';
import { useConnectorsStore } from '../store';
import { ConnectorsApi } from '../api';
import { ACTIVE_TEAM_CONNECTORS_KEY, fetchActiveTeamConnectors } from '../cache-keys';
import { loadInstanceConfigs } from '../utils/load-instance-configs';
import { fetchFilteredConnectorLists } from '../utils/fetch-filtered-connector-lists';
import {
  startConnectorSync,
  toggleConnectorSyncOff,
  toggleConnectorSyncOn,
} from '../utils/connector-sync-actions';
import { CONNECTOR_INSTANCE_STATUS } from '../constants';
import { localFsDesktopToast } from '../utils/local-fs-helpers';
import { runSyncToggleWithFeedback } from '../utils/sync-toggle-feedback';
import { filterConnectorsForScope } from '../utils/filter-connectors-by-scope';
import {
  instanceNameOf,
  refreshAllConnectorInstances,
  refreshConnectorInstanceDetails,
} from '../utils/refresh-instance-details';
import {
  ConnectorCatalogLayout,
  ConnectorPanel,
  ConnectorDetailsLayout,
  InstanceManagementPanel,
  ConfigSuccessDialog,
} from '../components';
import { AdminAccessRequiredDialog } from '../components/admin-access-required-dialog';
import { DemoDataRemovalNotice } from '../demo-data/components';
import type { AdminAccessDialogPhase } from '../components/admin-access-required-dialog';
import { shouldPromptAdminAccess } from '../utils/admin-access-helpers';
import { getTeamVisibilityWarning } from '../utils/team-visibility-warning';
import { TeamVisibilityWarningDialog } from '../components/team-visibility-warning-dialog';
import { TEAM_CONNECTOR_VISIBILITY_WARNINGS } from '@/config';
import { getConnectorDocumentationUrl } from '../utils/connector-metadata';
import { normalizeConnectorTypeKey, useResolvedConnectorTypeParam } from '../utils/resolve-connector-type-param';
import type { Connector, ConnectorInstance, TeamFilterTab } from '../types';
import { CreateSourceDialog, CustomSourcePage, CUSTOM_SOURCE_TYPE, customSourceHref } from '../components/custom-source';
import { showCustomSources } from '../components/custom-source/catalog';

// ========================================
// Page
// ========================================

function TeamConnectorsAccessGate() {
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);

  useEffect(() => {
    if (!isProfileInitialized) return;
    if (isAdmin !== true) {
      router.replace('/workspace/connectors/personal/');
    }
  }, [isProfileInitialized, isAdmin, router]);

  if (!isProfileInitialized || isAdmin !== true) {
    return null;
  }

  return <TeamConnectorsPageContent />;
}

function TeamConnectorsPageContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const addToast = useToastStore((s) => s.addToast);
  const isAdmin = useUserStore(selectIsAdmin);
  const { t } = useTranslation();
  const vectorStoreRebuildEnabled = useFeatureFlagsStore(selectVectorStoreRebuildEnabled);

  const teamTabs = [
    { value: 'all', label: t('workspace.actions.tabs.all') },
    { value: 'configured', label: t('workspace.actions.tabs.configured') },
    { value: 'not_configured', label: t('workspace.actions.tabs.notConfigured') },
  ];

  const {
    registryConnectors,
    activeConnectors,
    searchQuery,
    teamFilterTab,
    instances,
    connectorTypeInfo,
    showConfigSuccessDialog,
    newlyConfiguredConnectorId,
    instanceConfigs,
    setRegistryConnectors,
    setActiveConnectors,
    setSearchQuery,
    setTeamFilterTab,
    setError,
    openPanel,
    setInstances,
    setConnectorTypeInfo,
    clearInstanceData,
    openInstancePanel,
    setInstancePanelTab,
    setShowConfigSuccessDialog,
    setNewlyConfiguredConnectorId,
    catalogRefreshToken,
    setSelectedScope,
  } = useConnectorsStore();

  const [adminAccessDialogOpen, setAdminAccessDialogOpen] = useState(false);
  const [adminAccessDialogPhase, setAdminAccessDialogPhase] =
    useState<AdminAccessDialogPhase>('question');
  const [pendingSetupConnector, setPendingSetupConnector] = useState<Connector | null>(null);
  const [pendingSetupConnectorId, setPendingSetupConnectorId] = useState<string | undefined>(
    undefined
  );
  const { connectorType, showConnectorTypePage } = useResolvedConnectorTypeParam(
    searchParams,
    registryConnectors,
    activeConnectors,
    '/workspace/connectors/team/',
  );
  const [isRefreshingAllInstances, setIsRefreshingAllInstances] = useState(false);

  // Custom sources have their own screens, and none at all while the Labs switch is off.
  const customSourcesOn = useFeatureFlagsStore(selectCustomSourcesEnabled);
  const flagsLoaded = useFeatureFlagsStore(selectFeatureFlagsLoaded);
  const flagsKnown = useFeatureFlagsStore(selectFeatureFlagsKnown);
  const asksForCustomSources =
    normalizeConnectorTypeKey(searchParams.get('connectorType') ?? '') === normalizeConnectorTypeKey(CUSTOM_SOURCE_TYPE);
  const [creatingSource, setCreatingSource] = useState(false);
  // Keep catalog scope in store aligned with this route (panel + API use `selectedScope`).
  useLayoutEffect(() => {
    setSelectedScope('team');
  }, [setSelectedScope]);

  // ── URL → Store: sync tab from query param ───────────────────
  useEffect(() => {
    const tab = searchParams.get('tab') as TeamFilterTab | null;
    const validTabs: TeamFilterTab[] = ['all', 'configured', 'not_configured'];
    if (tab && validTabs.includes(tab)) {
      setTeamFilterTab(tab);
    } else {
      setTeamFilterTab('all');
    }
  }, [searchParams, setTeamFilterTab]);

  // ── Fetch connector list data ───────────────────────────────
  // The active list is shared with the demo check (one request per minute); the registry is read here.
  const {
    data: teamList,
    error: teamListError,
    isLoading: isTeamListLoading,
    mutate: rereadTeamList,
  } = useSWR(ACTIVE_TEAM_CONNECTORS_KEY, fetchActiveTeamConnectors, SWR_POLICY.list60s);

  // The personal page writes the same store field, so the team list is applied on every mount too.
  useEffect(() => {
    if (teamList) setActiveConnectors(filterConnectorsForScope(teamList.connectors ?? [], 'team'), 'team');
  }, [teamList, setActiveConnectors]);

  const [isRegistryLoading, setIsRegistryLoading] = useState(true);
  const [registryFailed, setRegistryFailed] = useState(false);
  const isLoading = isRegistryLoading || isTeamListLoading;

  const fetchRegistry = useCallback(async () => {
    setIsRegistryLoading(true);
    setRegistryFailed(false);
    setError(null);
    try {
      const res = await ConnectorsApi.getRegistryConnectors('team');
      setRegistryConnectors(filterConnectorsForScope(res.connectors, 'team'));
    } catch {
      setRegistryFailed(true);
    } finally {
      setIsRegistryLoading(false);
    }
  }, [setRegistryConnectors, setError]);

  useEffect(() => {
    void fetchRegistry();
  }, [fetchRegistry, catalogRefreshToken]);

  // Without the list of set-up connectors every card would offer "Set up" again, so the page says it could not load.
  const activeListMissing = Boolean(teamListError) && !teamList;
  const bothListsFailed = registryFailed && Boolean(teamListError);
  useEffect(() => {
    if (!bothListsFailed) return;
    const title = t('workspace.connectors.toasts.loadError');
    setError(getUserFacingErrorMessage(teamListError, title));
    // The active list is read quietly, so its reason goes under the title here.
    toastApiFailure(teamListError, title);
    // Only a new failure raises the toast, not each new error object SWR gives for the same one.
  }, [bothListsFailed, setError, t]);

  /** Stable across upserts that only change fields on existing instances (same ids → same string). */
  const instanceDetailKeys = useMemo(() => {
    if (!connectorType) return '';
    return activeConnectors
      .filter((c) => c.type === connectorType && c._key)
      .map((c) => c._key as string)
      .sort()
      .join('|');
  }, [activeConnectors, connectorType]);

  // Read from the team list itself: the store may still hold the personal page's list for a render.
  // An instance deleted here can stay in the server's list for a while; the store already hides it.
  const deletedInstanceIds = useConnectorsStore((s) => s.deletedInstanceIds);
  const teamInstanceKeys = useMemo(() => {
    if (!connectorType || !teamList) return '';
    const deleted = new Set(deletedInstanceIds);
    return filterConnectorsForScope(teamList.connectors ?? [], 'team')
      .filter((c) => c.type === connectorType && c._key && !deleted.has(c._key))
      .map((c) => c._key as string)
      .sort()
      .join('|');
  }, [teamList, connectorType, deletedInstanceIds]);

  // ── Instance type page: keep list + header in sync (no loading) ──
  useEffect(() => {
    if (!connectorType) return;

    const registryInfo = registryConnectors.find((c) => c.type === connectorType) ?? null;
    const activeInfo = activeConnectors.find((c) => c.type === connectorType) ?? null;
    setConnectorTypeInfo(registryInfo ?? activeInfo);

    const typeInstances = activeConnectors.filter(
      (c) => c.type === connectorType
    ) as ConnectorInstance[];

    setInstances(typeInstances);
  }, [
    connectorType,
    activeConnectors,
    registryConnectors,
    setConnectorTypeInfo,
    setInstances,
  ]);

  // ── Instance configs: read for this set of instances at most once a minute; writes invalidate ──
  const { isLoading: isLoadingConfigs } = useSWR(
    connectorType && teamInstanceKeys ? ([SWR_NS.connectorConfigs, teamInstanceKeys] as const) : null,
    ([, ids]) => loadInstanceConfigs(ids.split('|')),
    SWR_POLICY.list60s,
  );

  const refreshConnectorRowQuiet = useCallback(
    async (connectorId: string) => refreshConnectorInstanceDetails(connectorId),
    []
  );

  const handleRefreshInstanceDetails = useCallback(
    async (connectorId: string) => refreshConnectorInstanceDetails(connectorId),
    []
  );

  /** Re-sync catalog lists without toggling page `isLoading` (e.g. after sync toggle). */
  const refreshConnectorsListsQuiet = useCallback(async () => {
    const { registry, active, activeResponse, failure } = await fetchFilteredConnectorLists('team');
    if (registry) setRegistryConnectors(registry);
    if (active) setActiveConnectors(active, 'team');
    // The page re-applies the cached list on mount, so the cache must hold this newer answer.
    if (activeResponse) writeSwrKey(ACTIVE_TEAM_CONNECTORS_KEY, activeResponse);
    if (failure !== undefined) throw failure;
  }, [setRegistryConnectors, setActiveConnectors]);

  const handleRefreshAllInstances = useCallback(async () => {
    const instanceIds = instanceDetailKeys.split('|').filter(Boolean);
    if (instanceIds.length === 0 || isRefreshingAllInstances) return;

    setIsRefreshingAllInstances(true);
    try {
      // The instances refresh even when a list did not load; a failure of both names both.
      await refreshListsThenInstances(refreshConnectorsListsQuiet, () =>
        refreshAllConnectorInstances(instanceIds, refreshConnectorInstanceDetails)
      );
    } catch (error) {
      toastItemFailures(error, t('workspace.connectors.toasts.refreshInstancesError'), (id) =>
        id === CONNECTOR_LISTS_ITEM ? t('workspace.connectors.toasts.connectorListsName') : instanceNameOf(id)
      );
    } finally {
      setIsRefreshingAllInstances(false);
    }
  }, [
    instanceDetailKeys,
    isRefreshingAllInstances,
    refreshConnectorsListsQuiet,
    addToast,
    t,
  ]);

  const proceedWithSetup = useCallback(
    (connector: Connector, connectorId?: string) => {
      openPanel(connector, connectorId, 'team');
    },
    [openPanel]
  );

  const [visibilityWarningConnector, setVisibilityWarningConnector] = useState<Connector | null>(null);

  const requestSetupOrPromptAdminAccess = useCallback(
    (connector: Connector, connectorId?: string, visibilityAcknowledged = false) => {
      const isCreateMode = connectorId === undefined;

      if (connector.type === CUSTOM_SOURCE_TYPE) {
        // A switch this page could not read: the sources page says so and offers "Try again".
        if (isCreateMode && customSourcesOn) setCreatingSource(true);
        else router.push(customSourceHref(connectorId));
        return;
      }

      if (
        isCreateMode &&
        !visibilityAcknowledged &&
        getTeamVisibilityWarning(connector, TEAM_CONNECTOR_VISIBILITY_WARNINGS)
      ) {
        setVisibilityWarningConnector(connector);
        return;
      }

      if (shouldPromptAdminAccess(connector, isCreateMode)) {
        setPendingSetupConnector(connector);
        setPendingSetupConnectorId(connectorId);
        setAdminAccessDialogPhase('question');
        setAdminAccessDialogOpen(true);
        return;
      }

      proceedWithSetup(connector, connectorId);
    },
    [proceedWithSetup, router, customSourcesOn]
  );

  const handleVisibilityWarningContinue = useCallback(() => {
    const connector = visibilityWarningConnector;
    setVisibilityWarningConnector(null);
    if (connector) requestSetupOrPromptAdminAccess(connector, undefined, true);
  }, [visibilityWarningConnector, requestSetupOrPromptAdminAccess]);

  const visibilityWarningDialog = (
    <TeamVisibilityWarningDialog
      open={visibilityWarningConnector !== null}
      onOpenChange={(open) => {
        if (!open) setVisibilityWarningConnector(null);
      }}
      connector={visibilityWarningConnector}
      hasPersonal={
        getTeamVisibilityWarning(visibilityWarningConnector, TEAM_CONNECTOR_VISIBILITY_WARNINGS)?.hasPersonal ?? false
      }
      onContinue={handleVisibilityWarningContinue}
    />
  );

  const handleAdminAccessConfirm = useCallback(() => {
    if (!pendingSetupConnector) return;
    setAdminAccessDialogOpen(false);
    setAdminAccessDialogPhase('question');
    proceedWithSetup(pendingSetupConnector, pendingSetupConnectorId);
    setPendingSetupConnector(null);
    setPendingSetupConnectorId(undefined);
  }, [pendingSetupConnector, pendingSetupConnectorId, proceedWithSetup]);

  // ── Handlers (list view) ───────────────────────────────────
  const handleSetup = useCallback(
    (connector: Connector) => {
      const connectorId = connector._key;
      requestSetupOrPromptAdminAccess(connector, connectorId);
    },
    [requestSetupOrPromptAdminAccess]
  );

  /** "+" on catalog cards must create a new instance, not edit whichever instance supplied `_key`. */
  const handleAddInstanceFromCatalog = useCallback(
    (connector: Connector) => {
      const registry = registryConnectors.find((c) => c.type === connector.type);
      const base = registry ?? connector;
      const { _key: _omitInstanceKey, ...template } = base;
      requestSetupOrPromptAdminAccess(template, undefined);
    },
    [registryConnectors, requestSetupOrPromptAdminAccess]
  );

  const handleCardClick = useCallback(
    (connector: Connector) => {
      // Navigate to the connector type page
      router.push(
        `/workspace/connectors/team/?connectorType=${encodeURIComponent(connector.type)}`
      );
    },
    [router]
  );

  const handleNavigateToPersonal = useCallback(() => {
    router.push('/workspace/connectors/personal/');
  }, [router]);

  const handleTabChange = useCallback(
    (val: string) => {
      const params = new URLSearchParams(searchParams.toString());
      if (val === 'all') {
        params.delete('tab');
      } else {
        params.set('tab', val);
      }
      const query = params.toString();
      router.replace(
        query
          ? `/workspace/connectors/team/?${query}`
          : '/workspace/connectors/team/'
      );
    },
    [router, searchParams]
  );

  // ── Handlers (type page view) ──────────────────────────────
  // However the page is left, a start still under way must not open its dialog on another connector's page.
  const openTypeKey = normalizeConnectorTypeKey(searchParams.get('connectorType') ?? '');
  useEffect(() => {
    if (!openTypeKey) return;
    return () => {
      setShowConfigSuccessDialog(false);
      setNewlyConfiguredConnectorId(null);
    };
  }, [openTypeKey, setShowConfigSuccessDialog, setNewlyConfiguredConnectorId]);

  const handleBackToList = useCallback(() => {
    setConnectorTypeInfo(null);
    clearInstanceData();
    // No catalog refresh: leaving is not a write, and every write on the type page refreshes it already.
    router.push('/workspace/connectors/team/');
  }, [router, setConnectorTypeInfo, clearInstanceData]);

  const handleAddInstance = useCallback(() => {
    if (!connectorTypeInfo) return;
    const registry = registryConnectors.find((c) => c.type === connectorTypeInfo.type);
    const base = registry ?? connectorTypeInfo;
    const { _key: _omitInstanceKey, ...template } = base;
    requestSetupOrPromptAdminAccess(template, undefined);
  }, [connectorTypeInfo, registryConnectors, requestSetupOrPromptAdminAccess]);

  const handleOpenDocs = useCallback(() => {
    const docUrl = getConnectorDocumentationUrl(connectorTypeInfo);
    if (docUrl) {
      window.open(docUrl, '_blank', 'noopener,noreferrer');
    }
  }, [connectorTypeInfo]);

  const handleManageInstance = useCallback(
    (instance: ConnectorInstance) => {
      openInstancePanel(instance);
    },
    [openInstancePanel]
  );

  // A notice's link to one connector's settings (`settingsFor`): open them once that connector has loaded.
  const settingsFor = searchParams.get('settingsFor');
  const openedSettingsFor = useRef<string | null>(null);
  const rereadFor = useRef<string | null>(null);
  useEffect(() => {
    if (!settingsFor) {
      openedSettingsFor.current = null;
      rereadFor.current = null;
      return;
    }
    // The cached list can be older than the connector the notice names: read it again, once.
    if (teamList && rereadFor.current !== settingsFor && !teamList.connectors?.some((c) => c._key === settingsFor)) {
      rereadFor.current = settingsFor;
      void rereadTeamList();
    }
    const instance = instances.find((i) => i._key === settingsFor);
    if (!instance || openedSettingsFor.current === settingsFor) return;
    openedSettingsFor.current = settingsFor;
    openInstancePanel(instance);
    setInstancePanelTab('settings');
    const params = new URLSearchParams(searchParams.toString());
    params.delete('settingsFor');
    router.replace(`/workspace/connectors/team/?${params.toString()}`);
  }, [settingsFor, instances, teamList, rereadTeamList, openInstancePanel, setInstancePanelTab, searchParams, router]);

  // That read is quiet and is not repeated, so a failure is told here, with a way to try again.
  useEffect(() => {
    if (!settingsFor || !teamList || !teamListError || isUntoldFailure(teamListError)) return;
    addToast({
      variant: 'error',
      title: t('workspace.connectors.toasts.loadError'),
      description: describeFailure(teamListError, t('errorToast.somethingWentWrongDescription')),
      action: { label: t('action.tryAgain'), onClick: () => void rereadTeamList() },
    });
  }, [settingsFor, teamList, teamListError, rereadTeamList, addToast, t]);

  const handleToggleSyncActive = useCallback(
    async (instance: ConnectorInstance) => {
      if (!instance._key || instance.status === CONNECTOR_INSTANCE_STATUS.DELETING) return;
      const connectorId = instance._key;
      const result = await runSyncToggleWithFeedback({
        connectorId,
        connectorName: instance.name?.trim() || instance.type,
        sourceName: instance.type,
        direction: instance.isActive ? 'off' : 'on',
        t,
        action: async () => {
          const outcome = instance.isActive
            ? await toggleConnectorSyncOff(connectorId, instance.type)
            : await toggleConnectorSyncOn(connectorId, instance.type);
          if (outcome.kind === 'requires-desktop') {
            addToast(localFsDesktopToast(outcome));
            return 'handled';
          }
          // The switch flips with the success toast, not after it.
          await refreshConnectorRowQuiet(connectorId);
          return 'done';
        },
      });
      if (result === 'failed') {
        // A failed toggle may still have been committed server-side; show what's really there.
        await refreshConnectorRowQuiet(connectorId).catch(() => {});
        return;
      }
      if (result !== 'done') return;
      try {
        await refreshConnectorsListsQuiet();
      } catch (error) {
        toastApiFailure(error, t('workspace.connectors.toasts.refreshInstancesError'));
      }
    },
    [addToast, refreshConnectorRowQuiet, refreshConnectorsListsQuiet, t]
  );

  const handleInstanceChevron = useCallback(
    (instance: ConnectorInstance) => {
      openInstancePanel(instance);
    },
    [openInstancePanel]
  );

  // ── Success dialog handlers ─────────────────────────────────
  const isStartingSyncFromDialog = useConnectorsStore((s) =>
    newlyConfiguredConnectorId ? s.syncTogglePending[newlyConfiguredConnectorId] === 'on' : false
  );

  // Why the dialog's last start failed, kept with the connector it was for.
  const [startSyncError, setStartSyncError] = useState<{ id: string; message: string } | null>(null);

  // The dialog stays open (and closable) while the sync starts; the card shows it either way.
  const handleStartSyncingFromDialog = useCallback(async () => {
    const instanceId = newlyConfiguredConnectorId;
    if (!instanceId) return;
    setStartSyncError(null);
    const typeName = connectorTypeInfo?.name ?? '';
    const instance = instances.find((i) => i._key === instanceId);

    const result = await runSyncToggleWithFeedback({
      connectorId: instanceId,
      connectorName: instance?.name?.trim() || typeName,
      sourceName: typeName,
      direction: 'on',
      t,
      successToast: {
        title: t('workspace.connectors.toasts.syncStarted', { name: typeName }),
        description: t('workspace.connectors.toasts.syncStartedLongDescription'),
      },
      failureTitle: t('workspace.connectors.toasts.syncError'),
      // A dismissed attempt that fails later must not replace the open dialog's reason.
      onFailure: (message) => {
        if (useConnectorsStore.getState().newlyConfiguredConnectorId === instanceId) {
          setStartSyncError({ id: instanceId, message });
        }
      },
      action: async () => {
        const outcome = await startConnectorSync({ _key: instanceId, type: connectorTypeInfo?.type });
        if (outcome?.kind === 'requires-desktop') {
          addToast(localFsDesktopToast(outcome));
          await refreshConnectorRowQuiet(instanceId);
          return 'handled';
        }
        await refreshConnectorRowQuiet(instanceId);
        return 'done';
      },
    });
    const store = useConnectorsStore.getState();
    if ((result === 'failed' || result === 'skipped') && store.autoStartingId === instanceId) {
      // Not started: from here on it is an ordinary dialog, open until the person answers it.
      store.setAutoStartingId(null);
    }
    if (result === 'failed') {
      // Stay open so the person can try again from the button they pressed.
      await refreshConnectorRowQuiet(instanceId).catch(() => {});
      return;
    }
    if (result === 'skipped') return;

    if (useConnectorsStore.getState().newlyConfiguredConnectorId === instanceId) {
      setShowConfigSuccessDialog(false);
      setNewlyConfiguredConnectorId(null);
    }
  }, [
    newlyConfiguredConnectorId,
    connectorTypeInfo,
    instances,
    addToast,
    refreshConnectorRowQuiet,
    setShowConfigSuccessDialog,
    setNewlyConfiguredConnectorId,
    t,
  ]);

  const handleDoLater = useCallback(() => {
    setShowConfigSuccessDialog(false);
    setNewlyConfiguredConnectorId(null);
    setStartSyncError(null);
  }, [setShowConfigSuccessDialog, setNewlyConfiguredConnectorId]);

  // ── Render ─────────────────────────────────────────────────
  if (asksForCustomSources) {
    // Off: only what exists is shown, and the page sends the admin away when nothing does.
    return flagsLoaded ? <CustomSourcePage enabled={customSourcesOn} switchKnown={flagsKnown} /> : null;
  }

  // If connectorType query param is present, show the connector type page
  if (showConnectorTypePage && !activeListMissing) {
    return (
      <>
        <ConnectorDetailsLayout
          connector={connectorTypeInfo}
          scopeLabel={t('workspace.sidebar.nav.connectors')}
          instances={instances}
          instanceConfigs={instanceConfigs}
          isLoading={isLoadingConfigs}
          onBack={handleBackToList}
          onAddInstance={handleAddInstance}
          onOpenDocs={handleOpenDocs}
          onManageInstance={handleManageInstance}
          onToggleSyncActive={handleToggleSyncActive}
          onInstanceChevron={handleInstanceChevron}
          onRefreshAll={handleRefreshAllInstances}
          isRefreshingAll={isRefreshingAllInstances}
          onRefreshInstance={(instance) =>
            instance._key
              ? handleRefreshInstanceDetails(instance._key)
              : Promise.resolve()
          }
        />
        <ConnectorPanel />
        <InstanceManagementPanel />
        <ConfigSuccessDialog
          open={showConfigSuccessDialog}
          connectorName={connectorTypeInfo?.name ?? ''}
          onStartSyncing={handleStartSyncingFromDialog}
          onDoLater={handleDoLater}
          isStarting={isStartingSyncFromDialog}
          error={startSyncError?.id === newlyConfiguredConnectorId ? startSyncError.message : undefined}
        />
        <AdminAccessRequiredDialog
          open={adminAccessDialogOpen}
          onOpenChange={setAdminAccessDialogOpen}
          connector={pendingSetupConnector}
          phase={adminAccessDialogPhase}
          onPhaseChange={setAdminAccessDialogPhase}
          onConfirmAdmin={handleAdminAccessConfirm}
        />
        {visibilityWarningDialog}
      </>
    );
  }

  return (
    <>
      <ConnectorCatalogLayout
        title={t('workspace.sidebar.nav.connectors')}
        subtitle={t('workspace.connectors.subtitle')}
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        tabs={teamTabs}
        activeTab={teamFilterTab}
        onTabChange={handleTabChange}
        trailingAction={
          <NavigateButton
            label={t('workspace.sidebar.nav.yourConnectors')}
            onClick={handleNavigateToPersonal}
          />
        }
        banner={<DemoDataRemovalNotice isAdmin={isAdmin} />}
        registryConnectors={activeListMissing ? [] : showCustomSources(registryConnectors, t)}
        activeConnectors={activeListMissing ? [] : showCustomSources(activeConnectors, t)}
        noAddFor={customSourcesOn ? undefined : CUSTOM_SOURCE_TYPE}
        onSetup={handleSetup}
        onAddInstance={handleAddInstanceFromCatalog}
        onCardClick={handleCardClick}
        isLoading={isLoading}
        onRetry={
          registryFailed || teamListError
            ? () => {
                void fetchRegistry();
                void rereadTeamList();
              }
            : undefined
        }
        footer={
          isLoading ? null : (
            <EnterpriseFeatureNotice availableIn="enterprise"
              title={t('workspace.connectors.enterprise.userOAuthAppsTitle')}
              description={t('workspace.connectors.enterprise.userOAuthAppsDescription')}
            />
          )
        }
      />
      <ConnectorPanel />
      <AdminAccessRequiredDialog
        open={adminAccessDialogOpen}
        onOpenChange={setAdminAccessDialogOpen}
        connector={pendingSetupConnector}
        phase={adminAccessDialogPhase}
        onPhaseChange={setAdminAccessDialogPhase}
        onConfirmAdmin={handleAdminAccessConfirm}
      />
      {visibilityWarningDialog}
      <CreateSourceDialog
        open={creatingSource}
        onOpenChange={setCreatingSource}
        onCreated={(id) => router.push(customSourceHref(id))}
      />
    </>
  );
}

// ========================================
// Sub-component: trailing nav button
// ========================================

function NavigateButton({ label, onClick }: { label: string; onClick: () => void }) {
  const isMobile = useIsMobile();
  // Phones get a light text link; wider screens keep the soft button.
  return (
    <Button
      size="2"
      variant={isMobile ? 'ghost' : 'soft'}
      color="gray"
      className="touch-hit"
      onClick={onClick}
      style={{ cursor: 'pointer' }}
    >
      {label}
      <MaterialIcon name="arrow_forward" size={16} color="var(--gray-11)" />
    </Button>
  );
}

export default function TeamConnectorsPage() {
  return (
    <ServiceGate services={['connector']}>
      <Suspense>
        <TeamConnectorsAccessGate />
      </Suspense>
    </ServiceGate>
  );
}


