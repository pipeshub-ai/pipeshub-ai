'use client';

import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';
import React, { useState, useCallback, useEffect } from 'react';
import { usePathname } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { AlertDialog, Flex, Text, Tabs, Button, DropdownMenu } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui';
import {
  WorkspaceRightPanel,
  WORKSPACE_DRAWER_POPPER_Z_INDEX,
  useWorkspaceDrawerNestedModalHost,
} from '@/app/(main)/workspace/components/workspace-right-panel';
import { useToastStore } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { usePollWhile } from '@/lib/hooks/use-poll-while';
import { useConnectorsStore } from '../../store';
import { ConnectorsApi } from '../../api';
import { CONNECTOR_INSTANCE_STATUS } from '../../constants';
import { fetchInstanceStats } from '../../utils/fetch-instance-stats';
import { removeElectronLocalSync } from '../../utils/electron-local-sync';
import type { ConnectorScope, InstancePanelTab } from '../../types';
import { OverviewTab } from './overview-tab';
import { SettingsTab } from './settings-tab';
import { DisableFirstDialog } from '../disable-first-dialog';
import { removalStarted } from '../instance-card/deletion-progress';
import { PermissionLockIcon, useUserPermission } from '@/config';

// ========================================
// InstanceManagementPanel
// ========================================

export function InstanceManagementPanel() {
  const pathname = usePathname();
  const { t } = useTranslation();
  const addToast = useToastStore((s) => s.addToast);
  const canDeleteConnector = useUserPermission('deleteConnector');
  const canConfigureConnector = useUserPermission('configureConnector');
  const {
    isInstancePanelOpen,
    selectedInstance,
    instancePanelTab,
    instanceConfigs,
    instanceStats,
    localSyncStatuses,
    instances,
    closeInstancePanel,
    setInstancePanelTab,
    openPanel,
    openInstancePanel,
    setInstanceRemoving,
  } = useConnectorsStore();

  const [statsLoading, setStatsLoading] = useState(false);
  const [triggerHovered, setTriggerHovered] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [pendingDeleteId, setPendingDeleteId] = useState<string | null>(null);
  const [disableFirstDeleteOpen, setDisableFirstDeleteOpen] = useState(false);

  const nestedModalHost = useWorkspaceDrawerNestedModalHost(isInstancePanelOpen);

  const handleManageConfiguration = useCallback(() => {
    if (!selectedInstance) return;
    const scope: ConnectorScope = pathname.includes('/connectors/personal')
      ? 'personal'
      : 'team';
    // Open the connector configuration panel (reuse the setup panel)
    closeInstancePanel();
    openPanel(selectedInstance, selectedInstance._key, scope);
  }, [selectedInstance, closeInstancePanel, openPanel, pathname]);

  const openRemoveDialog = useCallback(() => {
    if (!canDeleteConnector) return;
    if (!selectedInstance?._key) return;
    if (selectedInstance.status === CONNECTOR_INSTANCE_STATUS.DELETING) {
      addToast({
        variant: 'info',
        title: t('workspace.connectors.removeInstanceDialog.alreadyRemovingTitle'),
        description: t('workspace.connectors.removeInstanceDialog.alreadyRemovingDescription'),
      });
      return;
    }
    setPendingDeleteId(selectedInstance._key);
    if (selectedInstance.isActive) {
      // Connector is enabled — ask the user to disable first, then delete.
      setDisableFirstDeleteOpen(true);
      return;
    }
    setDeleteOpen(true);
  }, [selectedInstance, addToast, t, canDeleteConnector]);

  const removeConnectorDisabled =
    selectedInstance?.status === CONNECTOR_INSTANCE_STATUS.DELETING;

  const removeConnectorDisabledTooltip = selectedInstance?.status === CONNECTOR_INSTANCE_STATUS.DELETING
      ? t('workspace.connectors.removeInstanceDialog.alreadyRemovingDescription')
      : undefined;

  const confirmRemoveConnector = useCallback(async () => {
    const id = pendingDeleteId;
    if (!id || deleteBusy) return;
    setDeleteBusy(true);
    try {
      await ConnectorsApi.deleteConnectorInstance(id);
      const target = instances.find((i) => i._key === id) ?? selectedInstance;
      const name = target?.name?.trim() || target?.type || '';
      setDeleteOpen(false);
      setPendingDeleteId(null);
      closeInstancePanel();
      // The card stays, marked DELETING, and follows the removal until the connector is gone.
      removalStarted.mark(id);
      setInstanceRemoving(id, true);
      addToast({
        variant: 'success',
        title: t('workspace.connectors.removeInstanceDialog.startedTitle', { name }),
        description: t('workspace.connectors.removeInstanceDialog.startedDescription'),
      });
      // Purge the desktop's journal for this connector too. Unmounting alone
      // leaves its meta on disk, and the next launch remounts a watcher that
      // holds the sync root against any new connector on the same folder.
      // Best-effort: the backend delete (and local store update above) already
      // succeeded, so a failure here must not surface as a deletion error or
      // undo the removal.
      void removeElectronLocalSync(id).catch((error) => {
        console.warn('[local-sync] failed to purge journal for removed connector:', error);
      });
    } catch (error: unknown) {
      const fallback = t('workspace.connectors.removeInstanceDialog.errorDescription', {
        defaultValue:
          'Please try again; if it keeps happening, contact your workspace admin.',
      });
      // A quiet call: the server's reason and reference go under the title.
      toastApiFailure(error, t('workspace.connectors.removeInstanceDialog.errorTitle'), fallback);
    } finally {
      setDeleteBusy(false);
    }
  }, [
    pendingDeleteId,
    deleteBusy,
    instances,
    selectedInstance,
    setInstanceRemoving,
    addToast,
    closeInstancePanel,
    t,
  ]);

  const instanceId = selectedInstance?._key;

  useEffect(() => {
    if (!isInstancePanelOpen || !instanceId) {
      setStatsLoading(false);
      return;
    }

    let cancelled = false;
    setStatsLoading(true);
    void fetchInstanceStats(instanceId, { force: true })
      .catch((error: unknown) => {
        if (!cancelled) toastApiFailure(error, t('workspace.connectors.overview.refreshStatsError'));
      })
      .finally(() => {
        if (!cancelled) {
          setStatsLoading(false);
        }
      });

    return () => {
      cancelled = true;
    };
  }, [isInstancePanelOpen, instanceId, addToast, t]);

  // Indexing goes on after the sync has ended, so the counts are read until nothing is waiting.
  const counts = instanceId ? instanceStats[instanceId]?.stats : undefined;
  const inFlight = [counts?.indexingStatus, counts?.extractionStatus, counts?.entitiesStatus].some(
    (c) => (c?.QUEUED ?? 0) + (c?.IN_PROGRESS ?? 0) > 0
  );
  usePollWhile(isInstancePanelOpen && inFlight, async () => {
    if (instanceId) await fetchInstanceStats(instanceId, { force: true, suppressErrorToast: true });
  });

  if (!selectedInstance) return null;
  const instanceConfig = instanceId ? instanceConfigs[instanceId] : undefined;
  const instanceStat = instanceId ? instanceStats[instanceId] : undefined;
  const localSyncStatus = instanceId ? localSyncStatuses[instanceId] : undefined;

  const lastSyncedLabel = selectedInstance.lastSynced
    ? `Synced ${selectedInstance.lastSynced}`
    : undefined;

  const connectorIcon = (
    <Flex
      align="center"
      justify="center"
      style={{ width: 20, height: 20, flexShrink: 0 }}
    >
      <ConnectorIcon type={selectedInstance.type} size={16} />
    </Flex>
  );

  const headerActions = lastSyncedLabel ? (
    <Flex align="center" gap="1">
      <MaterialIcon name="sync" size={14} color="var(--gray-11)" />
      <Text size="1" style={{ color: 'var(--gray-11)' }}>
        {lastSyncedLabel}
      </Text>
    </Flex>
  ) : undefined;

  // When there are multiple instances of this connector type, render an
  // instance-switcher dropdown instead of a plain title string.
  const instancePendingDelete =
    pendingDeleteId == null
      ? selectedInstance
      : pendingDeleteId === selectedInstance._key
        ? selectedInstance
        : (instances.find((i) => i._key === pendingDeleteId) ?? selectedInstance);

  const manageConfigDisabled =
    selectedInstance.status === CONNECTOR_INSTANCE_STATUS.DELETING || !canConfigureConnector;

  const titleNode =
    instances.length > 1 ? (
      <DropdownMenu.Root>
        <DropdownMenu.Trigger>
          <button
            onMouseEnter={() => setTriggerHovered(true)}
            onMouseLeave={() => setTriggerHovered(false)}
            style={{
              appearance: 'none',
              border: 'none',
              background: triggerHovered ? 'var(--slate-a3)' : 'transparent',
              cursor: 'pointer',
              display: 'flex',
              alignItems: 'center',
              gap: 4,
              padding: '2px 6px 2px 4px',
              borderRadius: 'var(--radius-2)',
              transition: 'background 0.15s',
            }}
          >
            <Text size="3" weight="medium" style={{ color: 'var(--slate-12)' }}>
              {selectedInstance.name}
            </Text>
            <MaterialIcon name="expand_more" size={16} color="var(--slate-11)" />
          </button>
        </DropdownMenu.Trigger>
        <DropdownMenu.Content
          sideOffset={4}
          style={{ zIndex: WORKSPACE_DRAWER_POPPER_Z_INDEX }}
        >
          {instances.map((inst) => (
            <DropdownMenu.Item
              key={inst._key}
              onSelect={() => {
                if (inst._key !== selectedInstance._key) {
                  openInstancePanel(inst);
                }
              }}
              style={{
                fontWeight: inst._key === selectedInstance._key ? 500 : 400,
              }}
            >
              {inst.name}
            </DropdownMenu.Item>
          ))}
        </DropdownMenu.Content>
      </DropdownMenu.Root>
    ) : undefined;

  return (
    <>
    <WorkspaceRightPanel
      open={isInstancePanelOpen}
      onOpenChange={(open) => {
        if (!open) closeInstancePanel();
      }}
      title={selectedInstance.name}
      titleNode={titleNode}
      icon={connectorIcon}
      headerActions={headerActions}
      hideFooter
    >
      <Tabs.Root
        value={instancePanelTab}
        onValueChange={(v) => setInstancePanelTab(v as InstancePanelTab)}
      >
          <Flex
            align="center"
            justify="between"
            gap="3"
            wrap="wrap"
            style={{
              width: '100%',
              borderBottom: '1px solid var(--gray-a6)',
              marginBottom: 16,
            }}
          >
            <AnimatedTabsList
              size="2"
              style={{
                flex: 1,
                minWidth: 0,
                borderBottom: 'none',
                marginBottom: 0,
                boxShadow: 'none',
              }}
            >
              <Tabs.Trigger value="overview">
                {t('workspace.connectors.instancePanel.overview')}
              </Tabs.Trigger>
              <Tabs.Trigger value="settings">
                {t('workspace.connectors.instancePanel.settings')}
              </Tabs.Trigger>
            </AnimatedTabsList>
            <Button
              type="button"
              variant="outline"
              color="gray"
              size="1"
              disabled={manageConfigDisabled}
              aria-label={t('workspace.connectors.instancePanel.manageConfig')}
              onClick={handleManageConfiguration}
              style={{
                flexShrink: 0,
                cursor: manageConfigDisabled ? 'not-allowed' : 'pointer',
                gap: 'var(--space-1)',
              }}
            >
              <MaterialIcon name="settings" size={14} color="var(--gray-11)" />
              <Text size="1">{t('workspace.connectors.instancePanel.manageConfig')}</Text>
              {!canConfigureConnector && <PermissionLockIcon />}
            </Button>
          </Flex>

          <Tabs.Content value="overview">
            <OverviewTab
              instance={selectedInstance}
              stats={instanceStat}
              statsLoading={statsLoading}
              connectorConfig={instanceConfig}
              localSyncStatus={localSyncStatus}
              nestedModalHost={nestedModalHost}
            />
          </Tabs.Content>
          <Tabs.Content value="settings">
            <SettingsTab
              instance={selectedInstance}
              config={instanceConfig}
              onRequestRemoveConnector={
                selectedInstance._key ? openRemoveDialog : undefined
              }
              removeDisabled={removeConnectorDisabled}
              removeDisabledTooltip={removeConnectorDisabledTooltip}
              removePermissionLocked={!canDeleteConnector}
            />
          </Tabs.Content>
        </Tabs.Root>
    </WorkspaceRightPanel>

      {nestedModalHost ? (
        <>
          {/* Disable-first dialog — shown when the connector is active */}
          <DisableFirstDialog
            open={disableFirstDeleteOpen}
            onOpenChange={(open) => {
              if (deleteBusy) return;
              setDisableFirstDeleteOpen(open);
              // Do NOT clear pendingDeleteId here: onProceed (confirmRemoveConnector)
              // still needs it after onOpenChange(false) is called inside handleProceed.
              // confirmRemoveConnector clears it on success; openRemoveDialog overwrites
              // it on the next invocation, so a stale value is harmless.
            }}
            connectorId={pendingDeleteId ?? selectedInstance._key ?? ''}
            connectorName={instancePendingDelete.name}
            removes
            onProceed={confirmRemoveConnector}
            container={nestedModalHost}
          />

          {/* Regular delete confirmation — shown when the connector is already disabled */}
          <AlertDialog.Root
            open={deleteOpen}
            onOpenChange={(open) => {
              if (!open && deleteBusy) return;
              setDeleteOpen(open);
              if (!open) setPendingDeleteId(null);
            }}
          >
            <AlertDialog.Content container={nestedModalHost} style={{ maxWidth: 440 }}>
              <AlertDialog.Title>
                {t('workspace.connectors.removeInstanceDialog.title')}
              </AlertDialog.Title>
              <AlertDialog.Description size="2">
                {t('workspace.connectors.removeInstanceDialog.description', {
                  name: `"${instancePendingDelete.name}"`,
                })}
              </AlertDialog.Description>
              <Flex gap="3" justify="end" mt="4">
                <AlertDialog.Cancel>
                  <Button variant="outline" color="gray" disabled={deleteBusy}>
                    {t('workspace.connectors.removeInstanceDialog.cancel')}
                  </Button>
                </AlertDialog.Cancel>
                <Button color="red" loading={deleteBusy} onClick={() => void confirmRemoveConnector()}>
                  {t('workspace.connectors.removeInstanceDialog.confirm')}
                </Button>
              </Flex>
            </AlertDialog.Content>
          </AlertDialog.Root>
        </>
      ) : null}
    </>
  );
}
