'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Text, IconButton, Avatar, Switch, Tooltip } from '@radix-ui/themes';
import { Spinner } from '@/app/components/ui/spinner';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui';
import { formatRelativeTime, shortUserName } from '@/lib/utils/formatters';
import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import {
  InfoRow,
  DotSeparator,
  ConnectButton,
  SyncButton,
  FullSyncButton,
  isSyncRunning,
} from './primitives';
import { InlineEditableName } from '../inline-editable-name';
import { ConnectorLicenseBadge } from '@/app/components/license-notices/connector-license-badge';
import { DeletionProgress } from './deletion-progress';
import {
  InstanceRemovingBadge,
  InstanceActionNeededBadge,
  InstanceLimitedBadge,
  InstanceSyncOperationIndicator,
  InstanceSetupStatusRow,
} from './instance-status-badges';
import { ConnectorProgressLine } from '../connector-progress-line';
import { useConnectorProgress } from '../../utils/use-connector-progress';
import { deriveSyncStatusState, getSyncStrategyLabel, getSyncIntervalLabel, lastSyncedAt } from './utils';
import { CONNECTOR_INSTANCE_STATUS } from '../../constants';
import { usePollInstanceWhileSyncing } from '../../utils/use-poll-instance-while-syncing';
import { useConnectorsStore } from '../../store';
import type { ConnectorInstance, ConnectorConfig } from '../../types';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { PermissionLockIcon, useUserPermission } from '@/config';
import { shownAccessMode } from '../../utils/user-access-mode';
import { WorkspaceAccessValue } from '../user-access/workspace-access-warning';

// ========================================
// Props
// ========================================

interface InstanceCardProps {
  instance: ConnectorInstance;
  /** Per-instance config from GET /connectors/{id}/config */
  config?: ConnectorConfig;
  onManage?: (instance: ConnectorInstance) => void;
  /** POST …/toggle — flips sync `isActive` */
  onToggleSyncActive?: (instance: ConnectorInstance) => void | Promise<void>;
  onChevronClick?: (instance: ConnectorInstance) => void;
  /** Refetch instance row + config shown on this card */
  onRefresh?: () => void | Promise<void>;
  /** Parent-driven refresh in progress (e.g. per-card or refresh-all) */
  isRefreshing?: boolean;
  /** Extra action buttons rendered before the chevron */
  renderExtraActions?: (instance: ConnectorInstance) => React.ReactNode;
}

// ========================================
// InstanceCard
// ========================================

export function InstanceCard({
  instance,
  config,
  onManage,
  onToggleSyncActive,
  onChevronClick,
  onRefresh,
  isRefreshing = false,
  renderExtraActions,
}: InstanceCardProps) {
  const isMobile = useIsMobile();
  const { t } = useTranslation();
  const [syncToggleBusy, setSyncToggleBusy] = useState(false);
  const [disableConfirmOpen, setDisableConfirmOpen] = useState(false);
  // Set by whichever surface started the change (this switch or the setup dialog).
  const syncTogglePending = useConnectorsStore((s) =>
    instance._key ? s.syncTogglePending[instance._key] : undefined
  );
  const canConfigureConnector = useUserPermission('configureConnector');
  const canManageConnectorSync = useUserPermission('manageConnectorSync');

  const updatedBy = useUserDirectoryEntry(instance.updatedBy);
  const enabledByName = shortUserName(updatedBy?.name);
  const enabledByAvatar = updatedBy?.profilePicture;

  // Restarted when the status flips (a Sync click, a run ending), so the line never lags the buttons.
  const progress = useConnectorProgress(
    instance.supportsSync ? instance._key : undefined,
    'summary',
    instance.status,
  );
  // A sync this page did not start (a schedule, another tab) shows in the progress answer first; the stored
  // status, which the buttons follow, is then read until it agrees.
  usePollInstanceWhileSyncing(
    instance._key,
    isSyncRunning(instance.status) ? instance.status : (progress?.status ?? instance.status),
  );

  // Being removed: every action on the card is off (the server refuses them now), and says why.
  const removing = instance.status === CONNECTOR_INSTANCE_STATUS.DELETING;
  const removingReason = t('workspace.connectors.instanceCard.removing');
  const removingReasonId = `instance-removing-${instance._key}`;
  const withRemovingReason = (control: React.ReactNode) =>
    removing ? (
      <Tooltip content={removingReason}>
        <span style={{ display: 'inline-flex', flexShrink: 0 }}>{control}</span>
      </Tooltip>
    ) : (
      control
    );

  const { status: effectiveStatus, oauthAuthIncompleteForSync: oauthAuthIncomplete } =
    deriveSyncStatusState(instance, undefined, config);
  const syncStrategy = getSyncStrategyLabel(t, config);
  const syncInterval = getSyncIntervalLabel(t, config);
  const accessMode = shownAccessMode(instance, config);
  const lastSyncedTime = formatRelativeTime(lastSyncedAt(instance));
  const lastSynced =
    instance.lastSyncOutcome && instance.lastSyncOutcome !== 'succeeded' && lastSyncedTime
      ? t('workspace.connectors.overview.lastRun.lastSyncedWithOutcome', {
          time: lastSyncedTime,
          outcome: t(`workspace.connectors.overview.lastRun.outcome.${instance.lastSyncOutcome}`),
        })
      : lastSyncedTime;

  const canToggleSync =
    Boolean(instance._key) &&
    instance.supportsSync &&
    instance.isConfigured &&
    !oauthAuthIncomplete &&
    instance.status !== CONNECTOR_INSTANCE_STATUS.DELETING;

  const syncToggleHelp: string | null =
    instance.status === CONNECTOR_INSTANCE_STATUS.DELETING
      ? t('workspace.connectors.instanceCard.removing')
      : !instance.isConfigured
        ? t('workspace.connectors.instanceCard.configureFirst')
        : oauthAuthIncomplete
          ? t('workspace.connectors.instanceCard.authenticateFirst')
          : null;

  const syncToggleInFlight = syncToggleBusy || Boolean(syncTogglePending);
  const syncToggleDirection = syncTogglePending ?? (instance.isActive ? 'off' : 'on');
  const syncToggleLabel = t(
    syncToggleDirection === 'on'
      ? 'workspace.connectors.instanceCard.turningOn'
      : 'workspace.connectors.instanceCard.turningOff'
  );
  // In flight the switch is busy, not disabled: a disabled control drops keyboard focus.
  const syncSwitchDisabled = !canToggleSync || !onToggleSyncActive || !canManageConnectorSync;

  const showIndexingActions =
    Boolean(instance._key) &&
    instance.isActive &&
    instance.isConfigured &&
    !oauthAuthIncomplete &&
    instance.status !== CONNECTOR_INSTANCE_STATUS.DELETING;

  const runSyncToggle = async () => {
    if (!onToggleSyncActive || !instance._key || syncToggleInFlight) return;
    setSyncToggleBusy(true);
    try {
      await onToggleSyncActive(instance);
    } finally {
      setSyncToggleBusy(false);
      setDisableConfirmOpen(false);
    }
  };

  const syncSwitchControl = (
    <Switch
      size="1"
      checked={instance.isActive}
      disabled={syncSwitchDisabled}
      aria-label={t('workspace.connectors.instanceCard.syncEnabled')}
      aria-describedby={removing ? removingReasonId : undefined}
      aria-busy={syncToggleInFlight || undefined}
      aria-disabled={syncToggleInFlight || undefined}
      onCheckedChange={() => {
        if (syncToggleInFlight) return;
        if (instance.isActive) {
          if (onToggleSyncActive && instance._key && !syncToggleInFlight) setDisableConfirmOpen(true);
          return;
        }
        void runSyncToggle();
      }}
    />
  );

  return (
    <Flex
      direction="column"
      style={{
        backgroundColor: 'var(--gray-2)',
        border: '1px solid var(--gray-3)',
        borderRadius: 'var(--radius-4)',
        overflow: 'hidden',
      }}
    >
      <Flex direction="column" gap="4" style={{ padding: 16 }}>
        <Flex align="center" gap="2" style={{ width: '100%' }}>
          <Flex
            align="center"
            justify="center"
            style={{
              width: 32,
              height: 32,
              padding: 8,
              backgroundColor: 'var(--gray-a2)',
              borderRadius: 'var(--radius-2)',
              flexShrink: 0,
              overflow: 'hidden',
            }}
          >
            <ConnectorIcon type={instance.type} size={16} />
          </Flex>

          <InlineEditableName
            connectorId={instance._key}
            name={instance.name?.trim() || instance.type}
            textSize="2"
            textWeight="medium"
            truncate
            style={{ flex: 1, minWidth: 0, overflow: 'hidden' }}
            locked={!canConfigureConnector}
            disabledReason={removing ? removingReason : undefined}
          />

          {/* One limit badge: the licence notice's, which says why and what restores access, when it lists this connector. */}
          <ConnectorLicenseBadge connectorId={instance._key} fallback={<InstanceLimitedBadge instance={instance} />} />
          {removing ? (
            <>
              <span id={removingReasonId} hidden>
                {removingReason}
              </span>
              <InstanceRemovingBadge />
            </>
          ) : (
            <InstanceActionNeededBadge instance={instance} onOpen={onChevronClick} />
          )}

          {onRefresh ? withRemovingReason(
            <IconButton className="touch-hit"
              variant="outline"
              color="gray"
              size="1"
              aria-label={t('workspace.connectors.refreshInstance')}
              aria-describedby={removing ? removingReasonId : undefined}
              disabled={isRefreshing || removing}
              onClick={() => {
                if (!isRefreshing) void onRefresh();
              }}
              style={{
                cursor: isRefreshing ? 'wait' : 'pointer',
                borderRadius: 'var(--radius-2)',
                width: 32,
                height: 32,
                flexShrink: 0,
              }}
            >
              <span
                style={{
                  display: 'inline-flex',
                  animation: isRefreshing ? 'spin 0.8s linear infinite' : undefined,
                }}
              >
                <MaterialIcon name="refresh" size={18} color={removing ? 'var(--gray-a8)' : 'var(--gray-11)'} />
              </span>
            </IconButton>
          ) : null}

          {renderExtraActions?.(instance)}

          {withRemovingReason(
            <IconButton
              className="touch-hit"
              variant="outline"
              color="gray"
              size="1"
              aria-label={t('workspace.skills.cta.manage')}
              aria-describedby={removing ? removingReasonId : undefined}
              disabled={removing}
              onClick={() => onChevronClick?.(instance)}
              style={{ cursor: removing ? 'default' : 'pointer', borderRadius: 'var(--radius-2)', width: 32, height: 32, flexShrink: 0 }}
            >
              <MaterialIcon name="chevron_right" size={18} color={removing ? 'var(--gray-a8)' : 'var(--gray-11)'} />
            </IconButton>
          )}
        </Flex>

        <div style={{ height: 1, backgroundColor: 'var(--gray-a3)' }} />

        <InstanceSetupStatusRow instance={instance} config={config} />

        {syncStrategy ? (
          <Flex direction={isMobile ? 'column' : 'row'} align={isMobile ? 'start' : 'center'} gap={isMobile ? '1' : '4'}>
            <Text
              size="1"
              weight="medium"
              style={{ color: 'var(--gray-11)', width: isMobile ? 'auto' : 164, flexShrink: 0, lineHeight: '16px' }}
            >
              {t('workspace.connectors.instanceCard.syncStrategy')}
            </Text>
            <Flex align="center" gap="3">
              <Text size="2" style={{ color: 'var(--gray-12)' }}>
                {syncStrategy}
              </Text>
              {syncInterval && (
                <>
                  <DotSeparator />
                  <Text size="2" style={{ color: 'var(--gray-11)' }}>
                    {syncInterval}
                  </Text>
                </>
              )}
            </Flex>
          </Flex>
        ) : (
          <InfoRow label={t('workspace.connectors.instanceCard.syncStrategy')} value="—" />
        )}

        {accessMode ? (
          <InfoRow
            label={t('workspace.connectors.fields.notion.accessMode.label')}
            value={
              accessMode === 'workspace' ? (
                <WorkspaceAccessValue />
              ) : (
                t(`workspace.connectors.fields.notion.accessMode.options.${accessMode}`)
              )
            }
          />
        ) : null}

        {enabledByName ? (
          <Flex direction={isMobile ? 'column' : 'row'} align={isMobile ? 'start' : 'center'} gap={isMobile ? '1' : '4'}>
            <Text
              size="1"
              weight="medium"
              style={{ color: 'var(--gray-11)', width: isMobile ? 'auto' : 164, flexShrink: 0, lineHeight: '16px' }}
            >
              {t('workspace.connectors.settingsTab.enabledBy')}
            </Text>
            <Flex align="center" gap="3">
              <Flex align="center" gap="2">
                <Avatar
                  size="1"
                  radius="small"
                  src={enabledByAvatar}
                  fallback={enabledByName?.[0] ?? '?'}
                  style={{ width: 24, height: 24 }}
                />
                <Text size="2" style={{ color: 'var(--gray-12)' }}>
                  {enabledByName}
                </Text>
              </Flex>
            </Flex>
          </Flex>
        ) : (
          <InfoRow label={t('workspace.connectors.settingsTab.enabledBy')} value="—" />
        )}

        {progress ? (
          <Flex direction={isMobile ? 'column' : 'row'} align={isMobile ? 'start' : 'center'} gap={isMobile ? '1' : '4'}>
            <Text
              size="1"
              weight="medium"
              style={{ color: 'var(--gray-11)', width: isMobile ? 'auto' : 164, flexShrink: 0, lineHeight: '16px' }}
            >
              {t('workspace.connectors.progress.label')}
            </Text>
            <Box style={{ flex: 1, minWidth: 0, width: isMobile ? '100%' : undefined }}>
              <ConnectorProgressLine view={progress} source={instance.name?.trim() || instance.type} />
            </Box>
          </Flex>
        ) : (
          <InfoRow label={t('workspace.connectors.instanceCard.lastSynced')} value={lastSynced} />
        )}

        {instance.status === CONNECTOR_INSTANCE_STATUS.DELETING && <DeletionProgress instance={instance} />}

        {instance._key && instance.supportsSync && (
          <Flex direction={isMobile ? 'column' : 'row'} align={isMobile ? 'start' : 'center'} gap={isMobile ? '1' : '4'} style={{ marginTop: 2 }}>
            <Text
              size="1"
              weight="medium"
              style={{
                color: 'var(--gray-11)',
                width: isMobile ? 'auto' : 164,
                flexShrink: 0,
                lineHeight: '16px',
              }}
            >
              {t('workspace.connectors.instanceCard.syncEnabled')}
            </Text>
            <Flex align="center" gap="1">
              {syncToggleHelp && syncSwitchDisabled ? (
                <Tooltip content={syncToggleHelp} side="top">
                  <span
                    style={{
                      display: 'inline-flex',
                      alignItems: 'center',
                      verticalAlign: 'middle',
                      cursor: 'default',
                    }}
                  >
                    {syncSwitchControl}
                  </span>
                </Tooltip>
              ) : (
                syncSwitchControl
              )}
              {syncToggleInFlight && (
                // The toast announces the change; this is the visible cue on the card itself.
                <Flex align="center" gap="1" style={{ marginLeft: 'var(--space-1)' }}>
                  <span aria-hidden="true" style={{ display: 'inline-flex' }}>
                    <Spinner size={12} color="var(--gray-11)" />
                  </span>
                  <Text size="1" style={{ color: 'var(--gray-11)', whiteSpace: 'nowrap' }}>
                    {syncToggleLabel}
                  </Text>
                </Flex>
              )}
              {!canManageConnectorSync && <PermissionLockIcon />}
            </Flex>
          </Flex>
        )}

        <ConfirmationDialog
          open={disableConfirmOpen}
          onOpenChange={(open) => {
            if (!syncToggleBusy) setDisableConfirmOpen(open);
          }}
          title={t('workspace.connectors.disableSyncConfirm.title', {
            name: instance.name?.trim() || instance.type,
          })}
          message={
            instance.recordsWhenOff === 'hide'
              ? t('workspace.connectors.disabledHiddenNotice')
              : t('workspace.connectors.disabledSearchNotice', { source: instance.type })
          }
          confirmLabel={t('workspace.connectors.disableSyncConfirm.confirm')}
          confirmLoadingLabel={t('workspace.connectors.disableSyncConfirm.confirming')}
          confirmVariant="primary"
          isLoading={syncToggleBusy}
          onConfirm={() => void runSyncToggle()}
        />

        {showIndexingActions && (
          <Flex
            wrap="wrap"
            gap="2"
            align="center"
            style={{
              marginTop: 4,
              paddingTop: 12,
              borderTop: '1px solid var(--gray-a3)',
            }}
          >
            <SyncButton
              connectorId={instance._key}
              connectorType={instance.type}
              status={instance.status}
            />
            <FullSyncButton
              connectorId={instance._key}
              connectorType={instance.type}
              status={instance.status}
            />
            {/* Until the first progress answer arrives (or if it cannot), the stored status still says a sync runs. */}
            {!progress && <InstanceSyncOperationIndicator instance={instance} />}
          </Flex>
        )}
      </Flex>

      {effectiveStatus === 'auth_incomplete' && !removing && (
        <Flex
          align="center"
          justify="between"
          style={{ padding: 'var(--space-3) var(--space-4)', borderTop: '1px solid var(--gray-a4)', backgroundColor: 'var(--gray-a2)' }}
        >
          <Flex direction="column" gap="1">
            <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
              {t('workspace.connectors.instanceCard.authBannerTitle')}
            </Text>
            <Text size="1" style={{ color: 'var(--gray-11)' }}>
              {t('workspace.connectors.instanceCard.authBannerDescription')}
            </Text>
          </Flex>
          <ConnectButton onClick={() => onManage?.(instance)} />
        </Flex>
      )}
    </Flex>
  );
}
