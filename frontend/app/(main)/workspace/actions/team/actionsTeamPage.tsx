'use client';

import { useCallback, useEffect, useMemo, useState, Suspense } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { StoredSettingsBanner } from '@/app/components/stored-settings-banner';
import { claimStoredSettingsError, type StoredSettingsErrorKind } from '@/lib/api/stored-settings-error';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { Button, Dialog, Flex, IconButton } from '@radix-ui/themes';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { EnterpriseFeatureNotice } from '@/config';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui';
import { WorkspaceRightPanel } from '@/app/(main)/workspace/components/workspace-right-panel';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import {
  useFeatureFlagsStore,
  selectActionsEnabled,
  selectFeatureFlagsKnown,
  selectFeatureFlagsLoaded,
} from '@/lib/store/feature-flags-store';
import { primaryHttpDocumentationUrl } from '@/app/(main)/agents/agent-builder/components/toolset-agent-auth-helpers';
import {
  ToolsetsApi,
  MAX_TOOLSETS_LIST_LIMIT,
  type BuilderSidebarToolset,
  type RegistryToolsetRow,
} from '@/app/(main)/toolsets/api';
import { useWorkspaceToolsetListRefresh } from '../hooks/use-workspace-toolset-list-refresh';
import { useToolsetTypeInstanceList } from '../hooks/use-toolset-type-instance-list';
import { UserToolsetConfigDialog } from '@/app/(main)/agents/agent-builder/components/user-toolset-config-dialog';
import {
  ActionsCatalogLayout,
  ActionSetupPanel,
  ActionTypeDetailsLayout,
  AdminManageActionPanel,
  type ActionInstanceAuthTab,
} from '../components';
import {
  actionCatalogItemToRegistryRow,
  mergedMyToolsetsCatalogFromIncludeRegistry,
  type ActionCatalogItem,
} from '../types';
import type { ActionCardCta } from '../components/action-card';
import { isToolsetOAuthSuccessMessageType } from '@/app/(main)/toolsets/oauth/toolset-oauth-window-messages';
import { ReplaceTypePicker } from '../components/replace-type-picker';
import { useActionsStore } from '../store';
import { ApiActionsSection } from '@/app/(main)/workspace/api-toolsets/components';
import { API_ACTION_FILTERS } from '@/app/(main)/workspace/api-toolsets/toolset-form';

const TEAM_TABS = [
  { value: 'all', labelKey: 'workspace.actions.tabs.all' },
  { value: 'configured', labelKey: 'workspace.actions.tabs.configured' },
  { value: 'not_configured', labelKey: 'workspace.actions.tabs.notConfigured' },
];

function TeamActionsPageContent() {
  const { t } = useTranslation();
  const router = useRouter();
  const searchParams = useSearchParams();
  const addToast = useToastStore((s) => s.addToast);
  const isAdmin = useUserStore(selectIsAdmin);

  const toolsetTypeParam = searchParams.get('toolsetType');
  const instanceTabParam = searchParams.get('instanceTab');
  const instanceFilterTab = useMemo((): ActionInstanceAuthTab => {
    if (instanceTabParam === 'authenticated' || instanceTabParam === 'not_authenticated') {
      return instanceTabParam;
    }
    return 'all';
  }, [instanceTabParam]);

  const [activeTab, setActiveTab] = useState(() => {
    const tab = searchParams.get('tab');
    const valid = TEAM_TABS.map((x) => x.value);
    return tab && valid.includes(tab) ? tab : 'all';
  });

  /** Fallback for type detail when catalog was never loaded (e.g. deep link). */
  const [registryRows, setRegistryRows] = useState<RegistryToolsetRow[]>([]);
  const [catalogRows, setCatalogRows] = useState<BuilderSidebarToolset[]>([]);
  const [searchQuery, setSearchQuery] = useState('');
  const [debouncedCatalogSearch, setDebouncedCatalogSearch] = useState('');
  const [isLoading, setIsLoading] = useState(true);
  /** The org's stored actions cannot be read (SECRET_KEY): the catalog says so instead of "not configured". */
  const [catalogStoredSettingsError, setCatalogStoredSettingsError] = useState<StoredSettingsErrorKind | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  /** After "Replace stored settings": the admin picks the action to set up again (there is no card to open). */
  const [replacePickerOpen, setReplacePickerOpen] = useState(false);
  const [configureToolset, setConfigureToolset] = useState<BuilderSidebarToolset | null>(null);
  const [manageInstance, setManageInstance] = useState<BuilderSidebarToolset | null>(null);
  const { refreshKey, bumpRefreshKey, refreshToolsetLists } = useWorkspaceToolsetListRefresh();
  const openSetupPanel = useActionsStore((s) => s.openSetupPanel);

  /** Reset panel state when the page unmounts so stale `createFor` never leaks on re-navigate. */
  useEffect(() => () => { useActionsStore.getState().reset(); }, []);

  const handleNotify = useCallback(
    (msg: string) => addToast({ variant: 'success', title: msg }),
    [addToast]
  );

  const {
    instanceSearch,
    setInstanceSearch,
    typeListPage,
    setTypeListPage,
    typeListInstances,
    typeListStoredSettingsError,
    typeListPagination,
    typeListFilterCounts,
    typeListLoading,
    typeListRefreshing,
  } = useToolsetTypeInstanceList({
    toolsetTypeParam,
    instanceFilterTab,
    refreshKey,
    enabled: Boolean(isAdmin && toolsetTypeParam),
    scope: 'org',
  });

  useEffect(() => {
    if (!isAdmin) return;
    const oauthContextOpen = Boolean(
      toolsetTypeParam || configureToolset?.instanceId || manageInstance?.instanceId
    );
    if (!oauthContextOpen) return;
    const onMsg = (event: MessageEvent) => {
      if (typeof window === 'undefined' || event.origin !== window.location.origin) return;
      if (!isToolsetOAuthSuccessMessageType(event.data?.type)) return;
      refreshToolsetLists();
    };
    window.addEventListener('message', onMsg);
    return () => window.removeEventListener('message', onMsg);
  }, [
    configureToolset?.instanceId,
    isAdmin,
    manageInstance?.instanceId,
    refreshToolsetLists,
    toolsetTypeParam,
  ]);

  useEffect(() => {
    const tab = searchParams.get('tab');
    const valid = TEAM_TABS.map((x) => x.value);
    if (tab && valid.includes(tab)) setActiveTab(tab);
    else setActiveTab('all');
  }, [searchParams]);

  useEffect(() => {
    const id = window.setTimeout(() => setDebouncedCatalogSearch(searchQuery.trim()), 300);
    return () => window.clearTimeout(id);
  }, [searchQuery]);

  useEffect(() => {
    if (!toolsetTypeParam) return;
    setConfigureToolset((prev) => {
      if (!prev?.instanceId) return prev;
      const found = typeListInstances.find((i) => i.instanceId === prev.instanceId);
      if (!found) return prev;
      if (
        prev.isAuthenticated === found.isAuthenticated &&
        prev.displayName === found.displayName &&
        prev.instanceName === found.instanceName &&
        prev.authType === found.authType &&
        prev.oauthConfigId === found.oauthConfigId
      ) {
        return prev;
      }
      return { ...prev, ...found };
    });
  }, [toolsetTypeParam, typeListInstances]);

  const load = useCallback(async () => {
    setIsLoading(true);
    try {
      const { toolsets } = await ToolsetsApi.getAllMyToolsets({
        includeRegistry: true,
        limitPerPage: MAX_TOOLSETS_LIST_LIMIT,
        search: debouncedCatalogSearch || undefined,
        scope: 'org',
      });
      setCatalogRows(toolsets);
      setCatalogStoredSettingsError(null);
      setLoadFailed(false);
    } catch (error: unknown) {
      const kind = claimStoredSettingsError(error);
      setCatalogStoredSettingsError(kind);
      setLoadFailed(!kind);
      if (kind) setCatalogRows([]);
      else toastApiFailure(error, t('workspace.actions.loadError'));
    } finally {
      setIsLoading(false);
    }
  }, [addToast, debouncedCatalogSearch, t]);

  useEffect(() => {
    if (!isAdmin || toolsetTypeParam) return;
    void load();
  }, [isAdmin, toolsetTypeParam, load, refreshKey]);

  useEffect(() => {
    if (!isAdmin || !toolsetTypeParam) return;
    setIsLoading(false);
  }, [isAdmin, toolsetTypeParam]);

  useEffect(() => {
    if (!isAdmin || !toolsetTypeParam) return;
    const q = toolsetTypeParam.toLowerCase();
    let cancelled = false;
    void (async () => {
      try {
        const res = await ToolsetsApi.getRegistryToolsets({
          page: 1,
          limit: MAX_TOOLSETS_LIST_LIMIT,
          search: toolsetTypeParam,
          includeTools: false,
          includeToolCount: true,
          groupByCategory: false,
        });
        if (cancelled) return;
        const hit = res.toolsets.find((r) => r.name.toLowerCase() === q);
        setRegistryRows((prev) => {
          if (prev.some((r) => r.name.toLowerCase() === q)) return prev;
          if (hit) return [...prev, hit];
          return prev;
        });
      } catch {
        /* header may fall back to instance metadata */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [isAdmin, toolsetTypeParam]);

  const mergedTeamCatalog = useMemo(
    () => mergedMyToolsetsCatalogFromIncludeRegistry(catalogRows),
    [catalogRows]
  );

  const tabFilteredCatalog = useMemo(() => {
    switch (activeTab) {
      case 'configured':
        return mergedTeamCatalog.filter((c) => c.hasOrgInstance);
      case 'not_configured':
        return mergedTeamCatalog.filter((c) => !c.hasOrgInstance);
      default:
        return mergedTeamCatalog;
    }
  }, [activeTab, mergedTeamCatalog]);

  const tabCountsOverride = useMemo(
    () => ({
      all: mergedTeamCatalog.length,
      configured: mergedTeamCatalog.filter((c) => c.hasOrgInstance).length,
      not_configured: mergedTeamCatalog.filter((c) => !c.hasOrgInstance).length,
    }),
    [mergedTeamCatalog]
  );

  const typeRegistryRow = useMemo(() => {
    if (!toolsetTypeParam) return null;
    const q = toolsetTypeParam.toLowerCase();
    const fromMerged = mergedTeamCatalog.find((i) => i.toolsetType.toLowerCase() === q);
    if (fromMerged) return actionCatalogItemToRegistryRow(fromMerged);
    return registryRows.find((r) => r.name.toLowerCase() === q) ?? null;
  }, [mergedTeamCatalog, registryRows, toolsetTypeParam]);

  const handleInstanceTabChange = useCallback(
    (tab: ActionInstanceAuthTab) => {
      const params = new URLSearchParams(searchParams.toString());
      if (tab === 'all') params.delete('instanceTab');
      else params.set('instanceTab', tab);
      const q = params.toString();
      router.replace(q ? `/workspace/actions/team/?${q}` : '/workspace/actions/team/');
    },
    [router, searchParams]
  );

  const typeInstanceFilter = useMemo(() => {
    if (!toolsetTypeParam) return null;
    const counts = typeListFilterCounts ?? { all: 0, authenticated: 0, notAuthenticated: 0 };
    return {
      tab: instanceFilterTab,
      onTabChange: handleInstanceTabChange,
      counts: {
        all: counts.all,
        authenticated: counts.authenticated,
        notAuthenticated: counts.notAuthenticated,
      },
      search: instanceSearch,
      onSearchChange: setInstanceSearch,
      onRefresh: bumpRefreshKey,
      showInfoBanner: true,
    };
  }, [bumpRefreshKey, handleInstanceTabChange, instanceFilterTab, instanceSearch, toolsetTypeParam, typeListFilterCounts]);

  const typeDetailPagination = useMemo(() => {
    if (!typeListPagination || typeListPagination.totalPages <= 1) return null;
    return {
      page: typeListPagination.page,
      totalPages: typeListPagination.totalPages,
      hasNext: typeListPagination.hasNext,
      hasPrev: typeListPagination.hasPrev,
      onPageChange: (p: number) => setTypeListPage(p),
    };
  }, [typeListPagination]);

  const configurePanelDocUrl = useMemo(
    () => primaryHttpDocumentationUrl(configureToolset?.documentationLinks),
    [configureToolset?.documentationLinks]
  );

  const managePanelDocUrl = useMemo(
    () => primaryHttpDocumentationUrl(manageInstance?.documentationLinks),
    [manageInstance?.documentationLinks]
  );

  const handleTabChange = useCallback(
    (val: string) => {
      setActiveTab(val);
      const params = new URLSearchParams(searchParams.toString());
      params.delete('toolsetType');
      params.delete('instanceTab');
      if (val === 'all') params.delete('tab');
      else params.set('tab', val);
      const q = params.toString();
      router.replace(q ? `/workspace/actions/team/?${q}` : '/workspace/actions/team/');
    },
    [router, searchParams]
  );

  const resolveCta = useCallback(
    (_item: ActionCatalogItem): { cta: ActionCardCta; label: string } => ({
      cta: 'setup',
      label: t('workspace.actions.cta.setup'),
    }),
    [t]
  );

  const handleCta = useCallback((item: ActionCatalogItem) => {
    openSetupPanel(actionCatalogItemToRegistryRow(item));
  }, [openSetupPanel]);

  const handleCardClick = useCallback(
    (item: ActionCatalogItem) => {
      if (item.rowKind !== 'byToolsetType' || !item.hasOrgInstance) return;
      router.push(`/workspace/actions/team/?toolsetType=${encodeURIComponent(item.toolsetType)}`);
    },
    [router]
  );

  const handleBackFromType = useCallback(() => {
    const params = new URLSearchParams(searchParams.toString());
    params.delete('toolsetType');
    params.delete('instanceTab');
    const q = params.toString();
    router.replace(q ? `/workspace/actions/team/?${q}` : '/workspace/actions/team/');
  }, [router, searchParams]);

  const handleAddFromType = useCallback(() => {
    if (typeRegistryRow) openSetupPanel(typeRegistryRow);
  }, [typeRegistryRow, openSetupPanel]);

  // The instance list cannot be read: "Replace stored settings" opens the add form with every secret required.
  const handleReplaceFromType = useCallback(() => {
    if (typeRegistryRow) openSetupPanel(typeRegistryRow, { replaceUnreadable: true });
  }, [typeRegistryRow, openSetupPanel]);

  if (toolsetTypeParam) {
    return (
      <>
        <ActionTypeDetailsLayout
          scope="team"
          registryRow={typeRegistryRow}
          instances={typeListInstances}
          storedSettingsError={typeListStoredSettingsError}
          isLoading={typeListLoading}
          listRefreshing={typeListRefreshing}
          onBack={handleBackFromType}
          onAddInstance={handleAddFromType}
          onReplaceStoredSettings={handleReplaceFromType}
          onAuthenticateInstance={(inst) => {
            setManageInstance(null);
            setConfigureToolset(inst);
          }}
          onConfigureInstance={(inst) => {
            setManageInstance(null);
            setConfigureToolset(inst);
          }}
          onManageInstance={(inst) => {
            setConfigureToolset(null);
            setManageInstance(inst);
          }}
          instanceFilter={typeInstanceFilter}
          pagination={typeDetailPagination}
        />
        <TeamActionSetupPanelRoot onCreated={bumpRefreshKey} onNotify={handleNotify} />
        {configureToolset?.instanceId ? (
          <WorkspaceRightPanel
            open
            onOpenChange={(o) => {
              if (!o) setConfigureToolset(null);
            }}
            title={t('workspace.actions.configPanelTitle')}
            icon={
              <ConnectorIcon
                type={configureToolset.toolsetType || configureToolset.name}
                size={20}
              />
            }
            hideFooter
            headerActions={
              configurePanelDocUrl ? (
                <Flex align="center" gap="1">
                  <IconButton
                    type="button"
                    variant="ghost"
                    color="gray"
                    size="1"
                    aria-label={t('workspace.actions.documentation')}
                    style={{ cursor: 'pointer' }}
                    onClick={() =>
                      window.open(configurePanelDocUrl, '_blank', 'noopener,noreferrer')
                    }
                  >
                    <MaterialIcon name="open_in_new" size={16} color="var(--gray-11)" />
                  </IconButton>
                </Flex>
              ) : undefined
            }
          >
            <UserToolsetConfigDialog
              embedded
              toolset={configureToolset}
              instanceId={configureToolset.instanceId}
              onClose={() => setConfigureToolset(null)}
              onSuccess={refreshToolsetLists}
              onNotify={(msg) => addToast({ variant: 'success', title: msg })}
            />
          </WorkspaceRightPanel>
        ) : null}
        {manageInstance?.instanceId ? (
          <WorkspaceRightPanel
            open
            onOpenChange={(o) => {
              if (!o) setManageInstance(null);
            }}
            title={t('workspace.actions.manage.panelTitle')}
            icon={
              <ConnectorIcon
                type={manageInstance.toolsetType || manageInstance.name}
                size={20}
              />
            }
            hideFooter
            headerActions={
              managePanelDocUrl ? (
                <Flex align="center" gap="1">
                  <IconButton
                    type="button"
                    variant="ghost"
                    color="gray"
                    size="1"
                    aria-label={t('workspace.actions.documentation')}
                    style={{ cursor: 'pointer' }}
                    onClick={() =>
                      window.open(managePanelDocUrl, '_blank', 'noopener,noreferrer')
                    }
                  >
                    <MaterialIcon name="open_in_new" size={16} color="var(--gray-11)" />
                  </IconButton>
                </Flex>
              ) : undefined
            }
          >
            <AdminManageActionPanel
              instance={manageInstance}
              onClose={() => setManageInstance(null)}
              onSaved={refreshToolsetLists}
              onDeleted={bumpRefreshKey}
              onNotify={(msg) => addToast({ variant: 'success', title: msg })}
            />
          </WorkspaceRightPanel>
        ) : null}
      </>
    );
  }

  return (
    <>
      <ActionsCatalogLayout
        title={t('workspace.actions.title')}
        subtitle={t('workspace.actions.subtitle')}
        searchQuery={searchQuery}
        onSearchChange={setSearchQuery}
        tabs={TEAM_TABS.map((tab) => ({ value: tab.value, label: t(tab.labelKey) }))}
        activeTab={activeTab}
        onTabChange={handleTabChange}
        tabFilterMode="orgInstances"
        preFilteredCatalog
        tabCountsOverride={tabCountsOverride}
        trailingAction={
          <NavigateButton label={t('workspace.actions.trailingYourActions')} onClick={() => router.push('/workspace/actions/personal/')} />
        }
        leadingSection={
          <>
            <StoredSettingsBanner
              kind={catalogStoredSettingsError}
              onReplace={catalogStoredSettingsError === 'unreadable' ? () => setReplacePickerOpen(true) : undefined}
            />
            {catalogStoredSettingsError === 'unreadable' && replacePickerOpen ? (
              <ReplaceTypePicker onPick={(row) => openSetupPanel(row, { replaceUnreadable: true })} />
            ) : null}
            <ApiActionsSection
              manage
              searchQuery={searchQuery}
              // An API action exists once added, so it is never "not configured".
              filter={activeTab === 'not_configured' ? API_ACTION_FILTERS.none : API_ACTION_FILTERS.all}
            />
          </>
        }
        itemsHeading={t('workspace.actions.appsHeading')}
        footer={
          <EnterpriseFeatureNotice availableIn="enterprise"
            title={t('workspace.actions.enterprise.userActionsTitle')}
            description={t('workspace.actions.enterprise.userActionsDescription')}
          />
        }
        items={tabFilteredCatalog}
        resolveCta={resolveCta}
        onCta={handleCta}
        onCardClick={handleCardClick}
        isLoading={isLoading}
        onRetry={loadFailed ? () => void load() : undefined}
        loadingLabel={t('workspace.actions.loading')}
        // The note above already says why the list is empty.
        emptyLabel={catalogStoredSettingsError ? '' : t('workspace.actions.empty')}
      />
      <TeamActionSetupPanelRoot onCreated={bumpRefreshKey} onNotify={handleNotify} />
    </>
  );
}

/**
 * Isolated panel component that reads `createFor` from the actions Zustand store.
 * Because it subscribes to the store directly, clicking "Setup" on an action card
 * re-renders only this component — the catalog grid is never touched.
 * This mirrors how `ConnectorPanel` in connectors reads `isPanelOpen` from its own store.
 */
function TeamActionSetupPanelRoot({
  onCreated,
  onNotify,
}: {
  onCreated: () => void;
  onNotify: (msg: string) => void;
}) {
  const { t } = useTranslation();
  const createFor = useActionsStore((s) => s.createFor);
  const replaceUnreadable = useActionsStore((s) => s.replaceUnreadable);
  const postCreateNoticeOpen = useActionsStore((s) => s.postCreateNoticeOpen);
  const closeSetupPanel = useActionsStore((s) => s.closeSetupPanel);
  const setPostCreateNoticeOpen = useActionsStore((s) => s.setPostCreateNoticeOpen);

  return (
    <>
      <ActionSetupPanel
        open={Boolean(createFor)}
        registryRow={createFor}
        onOpenChange={(o) => {
          if (!o) closeSetupPanel();
        }}
        onCreated={onCreated}
        onCreatedUserAuthNotice={() => setPostCreateNoticeOpen(true)}
        onNotify={onNotify}
        replaceUnreadable={replaceUnreadable}
      />
      <Dialog.Root open={postCreateNoticeOpen} onOpenChange={setPostCreateNoticeOpen}>
        <Dialog.Content style={{ maxWidth: 440 }}>
          <Dialog.Title>{t('workspace.actions.postCreateAuth.title')}</Dialog.Title>
          <Dialog.Description size="2" mb="3">
            {t('workspace.actions.postCreateAuth.body')}
          </Dialog.Description>
          <Flex justify="end">
            <Button color="jade" onClick={() => setPostCreateNoticeOpen(false)}>
              {t('workspace.actions.postCreateAuth.gotIt')}
            </Button>
          </Flex>
        </Dialog.Content>
      </Dialog.Root>
    </>
  );
}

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

function TeamActionsAccessGate() {
  const router = useRouter();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const actionsEnabled = useFeatureFlagsStore(selectActionsEnabled);
  const flagsLoaded = useFeatureFlagsStore(selectFeatureFlagsLoaded);
  // A failed read's stand-in never redirects: only an answer that says it is off (UIADOPT1-FU-1).
  const flagsKnown = useFeatureFlagsStore(selectFeatureFlagsKnown);

  useEffect(() => {
    if (!isProfileInitialized) return;
    if (isAdmin !== true) {
      router.replace('/workspace/actions/personal/');
      return;
    }
    if (flagsKnown && !actionsEnabled) {
      router.replace('/workspace/general');
    }
  }, [isProfileInitialized, isAdmin, flagsKnown, actionsEnabled, router]);

  if (!isProfileInitialized || isAdmin !== true || (flagsLoaded && !actionsEnabled)) {
    return null;
  }

  return <TeamActionsPageContent />;
}

export default function TeamActionsPage() {
  return (
    <ServiceGate services={['connector']}>
      <Suspense>
        <TeamActionsAccessGate />
      </Suspense>
    </ServiceGate>
  );
}
