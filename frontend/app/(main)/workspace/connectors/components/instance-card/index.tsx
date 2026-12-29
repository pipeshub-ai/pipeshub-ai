'use client';

import React, { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Avatar, Box, Flex, Separator, Switch, Text, Tooltip } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Spinner } from '@/app/components/ui/spinner';
import { ConnectorIcon } from '@/app/components/ui';
import { formatRelativeTime, shortUserName } from '@/lib/utils/formatters';
import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { ConfirmationDialog } from '@/app/(main)/workspace/components/confirmation-dialog';
import { InfoRow, SyncButton, FullSyncButton, isSyncRunning } from './primitives';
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
import { PermissionLockIcon, useUserPermission } from '@/config';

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
    <Card padding="none" surface="subtle" style={{ display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
      <Flex direction="column" gap="3" p="4">
        <Flex align="center" gap="2" style={{ width: '100%' }}>
          <IconTile>
            <ConnectorIcon type={instance.type} size={18} />
          </IconTile>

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
            <IconButton
              icon="refresh"
              tooltip={!removing}
              aria-label={t('workspace.connectors.refreshInstance')}
              aria-describedby={removing ? removingReasonId : undefined}
              disabled={removing}
              loading={isRefreshing}
              onClick={() => void onRefresh()}
            />
          ) : null}

          {renderExtraActions?.(instance)}

          {withRemovingReason(
            <IconButton
              icon="chevron_right"
              tooltip={!removing}
              aria-label={t('workspace.skills.cta.manage')}
              aria-describedby={removing ? removingReasonId : undefined}
              disabled={removing}
              onClick={() => onChevronClick?.(instance)}
            />
          )}
        </Flex>

        <Separator size="4" />

        <InstanceSetupStatusRow instance={instance} config={config} />

        <InfoRow label={t('workspace.connectors.instanceCard.syncStrategy')}>
          {syncStrategy ? (
            <Flex align="center" gap="2" wrap="wrap">
              <Text size="2" style={{ color: 'var(--text-primary)' }}>
                {syncStrategy}
              </Text>
              {syncInterval && (
                <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                  {syncInterval}
                </Text>
              )}
            </Flex>
          ) : (
            '—'
          )}
        </InfoRow>

        <InfoRow label={t('workspace.connectors.settingsTab.enabledBy')}>
          {enabledByName ? (
            <Flex align="center" gap="2" style={{ minWidth: 0 }}>
              <Avatar size="1" radius="full" src={enabledByAvatar} fallback={enabledByName[0] ?? '?'} />
              <Text size="2" truncate style={{ color: 'var(--text-primary)' }}>
                {enabledByName}
              </Text>
            </Flex>
          ) : (
            '—'
          )}
        </InfoRow>

        {progress ? (
          <InfoRow label={t('workspace.connectors.progress.label')}>
            <Box flexGrow="1" minWidth="0" width={{ initial: '100%', sm: 'auto' }}>
              <ConnectorProgressLine view={progress} source={instance.name?.trim() || instance.type} />
            </Box>
          </InfoRow>
        ) : (
          <InfoRow label={t('workspace.connectors.instanceCard.lastSynced')}>{lastSynced}</InfoRow>
        )}

        {instance.status === CONNECTOR_INSTANCE_STATUS.DELETING && <DeletionProgress instance={instance} />}

        {instance._key && instance.supportsSync && (
          <InfoRow label={t('workspace.connectors.instanceCard.syncEnabled')}>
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
                    <Spinner size={12} color="var(--text-secondary)" />
                  </span>
                  <Text size="1" style={{ color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}>
                    {syncToggleLabel}
                  </Text>
                </Flex>
              )}
              {!canManageConnectorSync && <PermissionLockIcon />}
            </Flex>
          </InfoRow>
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
            pt="3"
            style={{ borderTop: '1px solid var(--border-subtle)' }}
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
          gap="3"
          px="4"
          py="3"
          style={{ borderTop: '1px solid var(--border-subtle)', backgroundColor: 'var(--fill-muted)' }}
        >
          <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
            <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {t('workspace.connectors.instanceCard.authBannerTitle')}
            </Text>
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>
              {t('workspace.connectors.instanceCard.authBannerDescription')}
            </Text>
          </Flex>
          <Button type="button" size="sm" onClick={() => onManage?.(instance)} style={{ flexShrink: 0 }}>
            Connect
          </Button>
        </Flex>
      )}
    </Card>
  );
}
