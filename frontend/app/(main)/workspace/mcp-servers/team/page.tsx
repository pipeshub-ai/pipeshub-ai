'use client';

import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useRouter, useSearchParams } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Box, Button, Flex } from '@radix-ui/themes';
import { FootNote } from '@/app/components/ui/foot-note';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api';
import { ServiceGate } from '@/app/components/ui/service-gate';
import { StoredSettingsBanner } from '@/app/components/stored-settings-banner';
import { claimStoredSettingsError, isStoreUnavailableError, type StoredSettingsErrorKind } from '@/lib/api/stored-settings-error';
import { useUserStore, selectIsAdmin, selectIsProfileInitialized } from '@/lib/store/user-store';
import {
  useFeatureFlagsStore,
  selectMcpEnabled,
  selectFeatureFlagsKnown,
  selectFeatureFlagsLoaded,
} from '@/lib/store/feature-flags-store';
import { EnterpriseFeatureNotice, isMcpInstanceReadOnly } from '@/config';
import { ConfirmationDialog, WorkspaceHeaderIconButton } from '../../components';
import { orgInstancesWithStatus, useMcpTeamStore } from './store';
import { McpServersApi } from '../api';
import { mcpOAuthFailureMessage, useMcpOAuthPopup } from '../hooks/use-mcp-oauth-popup';
import { McpAddServerButton, McpAuthDialog, McpServerPage, McpServersLayout } from '../components';
import type { McpMyServerEntry } from '../types';
import { isOfferedForNewServers } from '../catalog-replacement';
import { reloadMcpLogos } from '../logo-store';
import { McpInstanceConfigPanel } from './components';

const LIST_PATH = '/workspace/mcp-servers/team/';

function TeamMcpServersPageContent() {
  const { t } = useTranslation();
  const router = useRouter();
  const searchParams = useSearchParams();
  const isAdmin = useUserStore(selectIsAdmin);
  const isProfileInitialized = useUserStore(selectIsProfileInitialized);
  const mcpEnabled = useFeatureFlagsStore(selectMcpEnabled);
  const flagsLoaded = useFeatureFlagsStore(selectFeatureFlagsLoaded);
  // A failed read's stand-in never redirects: only an answer that says it is off (UIADOPT1-FU-1).
  const flagsKnown = useFeatureFlagsStore(selectFeatureFlagsKnown);
  const store = useMcpTeamStore();
  const [isDeleting, setIsDeleting] = useState(false);
  const [busyInstanceId, setBusyInstanceId] = useState<string | null>(null);
  const [authDialogInstance, setAuthDialogInstance] = useState<McpMyServerEntry | null>(null);
  // A server record that cannot be read (SECRET_KEY) makes the list answer 503: the page says so instead of showing
  // an empty catalog, and offers the one recovery, deleting the unreadable records (their ids cannot be reused).
  const [storedSettingsError, setStoredSettingsError] = useState<StoredSettingsErrorKind | null>(null);
  const [storeUnavailable, setStoreUnavailable] = useState(false);
  const [loadFailed, setLoadFailed] = useState(false);
  const [confirmDeleteUnreadable, setConfirmDeleteUnreadable] = useState(false);
  const [isDeletingUnreadable, setIsDeletingUnreadable] = useState(false);
  // The agents that had a deleted unreadable server attached: shown until dismissed, so the admin can reattach the
  // server once it is added again.
  const [agentsThatLostAServer, setAgentsThatLostAServer] = useState<{ id: string; name: string }[]>([]);

  const serverId = searchParams.get('serverId');
  const justAdded = searchParams.get('added') === '1';
  // A link to one server's admin section (the chat's "approve its tools"): `?serverId=<id>&tab=hub`.
  const focusAdminSection = searchParams.get('tab') === 'hub';
  // Links written before a server had its own page: `?instance=<id>` opens that page.
  const legacyInstance = searchParams.get('instance');
  const selectedServer = useMemo(
    () => (serverId ? store.instances.find((i) => i._id === serverId) ?? null : null),
    [serverId, store.instances]
  );

  // A link to one server's settings: `?serverId=<id>&tab=settings` opens them once, for someone who can edit it.
  const openSettings = searchParams.get('tab') === 'settings';
  const openedSettingsFor = useRef<string | null>(null);
  useEffect(() => {
    // Cleared once the link is left, so following it again reopens them; kept while it stays, so a save does not.
    if (!openSettings) {
      openedSettingsFor.current = null;
      return;
    }
    if (!selectedServer || openedSettingsFor.current === selectedServer._id) return;
    if (isMcpInstanceReadOnly(selectedServer)) return;
    openedSettingsFor.current = selectedServer._id;
    store.openEditInstance(selectedServer);
  }, [openSettings, selectedServer, store]);

  useEffect(() => {
    if (!legacyInstance || serverId) return;
    const tab = focusAdminSection ? '&tab=hub' : '';
    router.replace(`${LIST_PATH}?serverId=${encodeURIComponent(legacyInstance)}${tab}`);
  }, [legacyInstance, serverId, focusAdminSection, router]);

  useEffect(() => {
    if (isProfileInitialized && isAdmin === false) {
      router.replace('/workspace/mcp-servers/personal');
    }
  }, [isProfileInitialized, isAdmin, router]);

  useEffect(() => {
    if (flagsKnown && !mcpEnabled) {
      router.replace('/workspace/general');
    }
  }, [flagsKnown, mcpEnabled, router]);

  // Loads overlap (a refresh during a delete) and can answer out of order: only the latest applies.
  const loadRequestIdRef = useRef(0);
  /** Settles once the list shows; what each server answers follows, as one that hangs is waited for up to 15 s. */
  const loadData = useCallback(async () => {
    /** True for a failure that trying again may solve. */
    const showFailure = (error: unknown): boolean => {
      const kind = claimStoredSettingsError(error);
      setStoredSettingsError(kind);
      const outage = !kind && isStoreUnavailableError(error);
      setStoreUnavailable(outage);
      const retryable = !kind && !outage;
      if (retryable) toastApiFailure(error, t('workspace.mcpServers.toasts.loadError'));
      return retryable;
    };
    const requestId = ++loadRequestIdRef.current;
    const s = useMcpTeamStore.getState();
    s.setLoading(true);
    try {
      const reads = [
        McpServersApi.getCatalog({ limit: 200 }),
        McpServersApi.getMyMcpServers(false),
        McpServersApi.listInstances(),
      ] as const;
      // The note shows one stored-settings failure for all three reads, so none of them may also toast.
      for (const read of reads) read.catch(claimStoredSettingsError);
      const [catalogRes, myServersRes, allInstancesRes] = await Promise.all(reads);
      if (requestId !== loadRequestIdRef.current) return;
      s.setTemplates(catalogRes.templates);
      s.setCustomStdioAllowed(catalogRes.customStdioAllowed === true);
      // The admin's own personal servers live on their personal page, not in the org catalog.
      s.setInstances(orgInstancesWithStatus(allInstancesRes.instances, myServersRes.instances));
      setStoredSettingsError(null);
      setStoreUnavailable(false);
      setLoadFailed(false);
      // Only reading the tools shows that a server is down, blocked or asks for a new sign-in.
      void McpServersApi.getMyMcpServers(true).then(
        ({ instances }) => {
          if (requestId === loadRequestIdRef.current) s.setInstances(orgInstancesWithStatus(allInstancesRes.instances, instances));
        },
        (error: unknown) => {
          if (requestId === loadRequestIdRef.current) showFailure(error);
        }
      );
    } catch (error: unknown) {
      if (requestId === loadRequestIdRef.current) setLoadFailed(showFailure(error));
    } finally {
      if (requestId === loadRequestIdRef.current) s.setLoading(false);
    }
  }, [t]);

  useEffect(() => {
    if (!isProfileInitialized || isAdmin === false || !flagsLoaded || !mcpEnabled) return;
    void loadData();
    return () => {
      // What is still on its way belongs to a page that is gone.
      loadRequestIdRef.current += 1;
      useMcpTeamStore.getState().reset();
    };
  }, [isProfileInitialized, isAdmin, flagsLoaded, mcpEnabled, loadData]);

  const refresh = useCallback(() => {
    void loadData();
    void reloadMcpLogos();
  }, [loadData]);

  const openServer = useCallback(
    (instance: McpMyServerEntry) => router.push(`${LIST_PATH}?serverId=${encodeURIComponent(instance._id)}`),
    [router]
  );

  const handleConfirmDelete = useCallback(async () => {
    const target = store.deleteTarget;
    if (!target) return;
    setIsDeleting(true);
    try {
      await McpServersApi.deleteInstance(target._id);
      toast.success(t('workspace.mcpServers.toasts.deleted'));
      store.closeDeleteDialog();
      store.closeConfigPanel();
      if (serverId === target._id) router.push(LIST_PATH);
      void loadData();
    } catch (error) {
      toastApiFailure(error, t('workspace.mcpServers.toasts.deleteError'));
    } finally {
      setIsDeleting(false);
    }
  }, [store, loadData, t, serverId, router]);

  const handleDeleteUnreadable = useCallback(async () => {
    setIsDeletingUnreadable(true);
    try {
      const { deleted } = await McpServersApi.deleteUnreadableInstances();
      toast.success(t('storedSettings.deletedUnreadable', { count: deleted.length }));
      const agents = new Map<string, { id: string; name: string }>();
      for (const entry of deleted) for (const agent of entry.referencingAgents) agents.set(agent.id, agent);
      setAgentsThatLostAServer([...agents.values()]);
      setConfirmDeleteUnreadable(false);
      void loadData();
    } catch (error) {
      const kind = claimStoredSettingsError(error);
      if (kind) setStoredSettingsError(kind);
      toastApiFailure(error, t('workspace.mcpServers.toasts.deleteError'));
    } finally {
      setIsDeletingUnreadable(false);
    }
  }, [loadData, t]);

  // ── Auth: OAuth popup + api_token/headers dialog (mirrors the personal page) ──

  const { startOAuthPopup } = useMcpOAuthPopup({
    verifyAuthenticated: async () => {
      const res = await McpServersApi.getMyMcpServers(false);
      const target = res.instances.find((i) => i._id === busyInstanceId);
      return Boolean(target?.isAuthenticated);
    },
    onVerified: () => {
      setBusyInstanceId(null);
      void loadData();
      toast.success(t('workspace.mcpServers.toasts.authenticated'));
    },
    onFailed: (failure) => {
      setBusyInstanceId(null);
      toast.error(mcpOAuthFailureMessage(t, failure));
      // The stored tokens are untouched by a failed sign-in, but show the list as it is now.
      void loadData();
    },
  });

  // A first sign-in and a new one take the same path: a new sign-in replaces the stored tokens
  // only when it succeeds, so a blocked or cancelled popup leaves the working connection as it was.
  const handleAuthenticate = useCallback(
    (instance: McpMyServerEntry) => {
      if (instance.authMode === 'oauth') {
        setBusyInstanceId(instance._id);
        void startOAuthPopup(instance._id);
        return;
      }
      setAuthDialogInstance(instance);
    },
    [startOAuthPopup]
  );

  const handleDisconnect = useCallback(
    async (instance: McpMyServerEntry) => {
      setBusyInstanceId(instance._id);
      try {
        await McpServersApi.removeCredentials(instance._id);
        toast.success(t('workspace.mcpServers.toasts.disconnected'));
        await loadData();
      } catch (error) {
        toastApiFailure(error, t('workspace.mcpServers.toasts.disconnectError'));
      } finally {
        setBusyInstanceId(null);
      }
    },
    [loadData, t]
  );

  if (!isProfileInitialized || isAdmin === false || !flagsLoaded || !mcpEnabled) return null;

  const canEdit = (instance: McpMyServerEntry) => !isMcpInstanceReadOnly(instance);

  return (
    <>
      {selectedServer ? (
        <McpServerPage
          key={selectedServer._id}
          instance={selectedServer}
          templates={store.templates}
          isAdmin
          rulesEditable={false}
          isBusy={busyInstanceId === selectedServer._id}
          onBack={() => router.push(LIST_PATH)}
          onAuthenticate={() => handleAuthenticate(selectedServer)}
          onReauthenticate={() => handleAuthenticate(selectedServer)}
          onDisconnect={() => handleDisconnect(selectedServer)}
          onEdit={canEdit(selectedServer) ? () => store.openEditInstance(selectedServer) : undefined}
          justAdded={justAdded}
          onDismissAdded={() => router.replace(`${LIST_PATH}?serverId=${encodeURIComponent(selectedServer._id)}`)}
          onDelete={canEdit(selectedServer) ? () => store.openDeleteDialog(selectedServer) : undefined}
          focusAdminSection={focusAdminSection}
        />
      ) : (
        <McpServersLayout
          title={t('workspace.mcpServers.team.title')}
          subtitle={t('workspace.mcpServers.team.subtitle')}
          actions={
            <>
              <Button
                size="2"
                variant="soft"
                color="gray"
                className="touch-hit"
                onClick={() => router.push('/workspace/mcp-servers/personal/')}
                style={{ cursor: 'pointer' }}
              >
                {t('workspace.sidebar.nav.yourMcpServers')}
                <MaterialIcon name="arrow_forward" size={16} color="var(--gray-11)" />
              </Button>
              <McpAddServerButton onClick={store.openCreateCustom} />
              <WorkspaceHeaderIconButton icon="refresh" onClick={refresh} aria-label={t('action.refresh')} />
            </>
          }
          isLoading={store.isLoading}
          searchQuery={store.searchQuery}
          onSearchChange={store.setSearchQuery}
          instances={store.instances}
          templates={store.templates}
          catalog={store.templates.filter(isOfferedForNewServers)}
          catalogDescription={t('workspace.mcpServers.catalog.description')}
          emptyTitle={t('workspace.mcpServers.team.emptyTitle')}
          emptyDescription={t('workspace.mcpServers.team.emptyDescription')}
          isAdmin
          busyInstanceId={busyInstanceId}
          onOpen={openServer}
          onConnect={handleAuthenticate}
          onReconnect={handleAuthenticate}
          onEdit={(instance) => (canEdit(instance) ? store.openEditInstance(instance) : openServer(instance))}
          onAdd={store.openCreateFromTemplate}
          listUnavailable={storedSettingsError === 'unreadable' || storeUnavailable}
          onRetry={loadFailed ? refresh : undefined}
          notice={
            storedSettingsError || storeUnavailable || agentsThatLostAServer.length > 0 ? (
              <Flex direction="column" gap="3">
                <StoredSettingsBanner
                  kind={storedSettingsError}
                  onReplace={isAdmin ? () => setConfirmDeleteUnreadable(true) : undefined}
                  actionLabelKey="storedSettings.deleteUnreadable"
                  actionHintKey="storedSettings.deleteUnreadableHint"
                />
                {storeUnavailable && (
                  <Box role="alert" data-testid="mcp-store-unavailable">
                    <FootNote tone="caution">{t('workspace.mcpServers.unavailable')}</FootNote>
                  </Box>
                )}
                {agentsThatLostAServer.length > 0 && (
                  <Box role="status" data-testid="mcp-deleted-unreadable-agents">
                    <FootNote
                      tone="caution"
                      icon="warning"
                      action={
                        <Button size="1" variant="soft" color="gray" onClick={() => setAgentsThatLostAServer([])}>
                          {t('storedSettings.dismiss')}
                        </Button>
                      }
                    >
                      <Flex as="span" direction="column" gap="1">
                        <span>
                          {t('storedSettings.deletedUnreadableAgents', { count: agentsThatLostAServer.length })}
                        </span>
                        {agentsThatLostAServer.map((agent) => (
                          <span key={agent.id}>{agent.name || agent.id}</span>
                        ))}
                      </Flex>
                    </FootNote>
                  </Box>
                )}
              </Flex>
            ) : null
          }
          footer={
            <EnterpriseFeatureNotice availableIn="enterprise"
              title={t('workspace.mcpServers.enterprise.userServersTitle')}
              description={t('workspace.mcpServers.enterprise.userServersDescription')}
            />
          }
        />
      )}

      <McpInstanceConfigPanel
        state={store.configPanel}
        templates={store.templates}
        instances={store.instances}
        customStdioAllowed={store.customStdioAllowed}
        onOpenChange={(open) => {
          if (!open) store.closeConfigPanel();
        }}
        onSaved={({ id, created }) => {
          void loadData();
          // A new server opens on its own page, where its sign-in is the next step.
          if (created) router.push(`${LIST_PATH}?serverId=${encodeURIComponent(id)}&added=1`);
        }}
      />

      <McpAuthDialog
        instance={authDialogInstance}
        template={store.templates.find((tpl) => tpl.typeId === authDialogInstance?.typeId) ?? null}
        open={authDialogInstance !== null}
        onOpenChange={(open) => {
          if (!open) setAuthDialogInstance(null);
        }}
        onAuthenticated={() => void loadData()}
      />

      <ConfirmationDialog
        open={store.deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) store.closeDeleteDialog();
        }}
        title={t('workspace.mcpServers.deleteDialog.title')}
        message={t('workspace.mcpServers.deleteDialog.body', { name: store.deleteTarget?.name ?? '' })}
        confirmLabel={t('workspace.mcpServers.cta.delete')}
        confirmVariant="danger"
        isLoading={isDeleting}
        confirmLoadingLabel={t('action.deleting')}
        onConfirm={() => void handleConfirmDelete()}
      />

      <ConfirmationDialog
        open={confirmDeleteUnreadable}
        onOpenChange={setConfirmDeleteUnreadable}
        title={t('storedSettings.deleteUnreadable')}
        message={t('storedSettings.deleteUnreadableConfirm')}
        confirmLabel={t('workspace.mcpServers.cta.delete')}
        confirmVariant="danger"
        isLoading={isDeletingUnreadable}
        confirmLoadingLabel={t('action.deleting')}
        onConfirm={() => void handleDeleteUnreadable()}
      />
    </>
  );
}

export default function TeamMcpServersPage() {
  return (
    <ServiceGate services={['connector']}>
      <Suspense>
        <TeamMcpServersPageContent />
      </Suspense>
    </ServiceGate>
  );
}
