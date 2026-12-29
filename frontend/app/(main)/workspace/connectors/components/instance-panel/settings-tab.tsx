'use client';

import React from 'react';
import { useTranslation, Trans } from 'react-i18next';
import { Avatar, Flex, Text, Tooltip } from '@radix-ui/themes';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconTile } from '@/app/components/ui/icon-tile';
import { PermissionLockIcon } from '@/config';
import { ConnectorIcon } from '@/app/components/ui';
import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { InfoRow } from '../instance-card/primitives';
import { getSyncStrategyLabel, getSyncIntervalLabel } from '../instance-card/utils';
import type { ConnectorInstance, ConnectorConfig } from '../../types';
import { PermissionFilterSetting } from './permission-freshness';
import { RecordsWhenOffSection } from './records-when-off-section';

// ========================================
// Props
// ========================================

interface SettingsTabProps {
  instance: ConnectorInstance;
  /** Config data from GET /connectors/{id}/config */
  config?: ConnectorConfig | null;
  /** Opens remove confirmation (parent owns the dialog). */
  onRequestRemoveConnector?: () => void;
  removeDisabled?: boolean;
  removeDisabledTooltip?: string;
  removePermissionLocked?: boolean;
}

// ========================================
// SettingsTab
// ========================================

export function SettingsTab({
  instance,
  config,
  onRequestRemoveConnector,
  removeDisabled = false,
  removeDisabledTooltip,
  removePermissionLocked = false,
}: SettingsTabProps) {
  const { t, i18n } = useTranslation();
  const syncStrategy = getSyncStrategyLabel(t, config ?? undefined) ?? t('workspace.connectors.syncStrategies.MANUAL');
  const syncInterval = getSyncIntervalLabel(t, config ?? undefined);
  const isScheduled = config?.config?.sync?.selectedStrategy === 'SCHEDULED';

  const creator = useUserDirectoryEntry(instance.createdBy);
  const creatorNameFromDirectory = creator?.name?.trim() || null;
  const creatorAvatarUrl = creator?.profilePicture ?? null;

  const displayCreatorName =
    creatorNameFromDirectory ?? instance.enabledBy?.name ?? null;
  const displayCreatorAvatar =
    creatorAvatarUrl ?? instance.enabledBy?.avatar ?? undefined;

  const displayName = instance.name?.trim() ? instance.name.trim() : null;
  const displayAppGroup = instance.appGroup?.trim() ? instance.appGroup.trim() : null;

  const removeConnectorButton = onRequestRemoveConnector ? (
    <Button
      intent="dangerQuiet"
      type="button"
      disabled={removeDisabled || removePermissionLocked}
      style={{
        alignSelf: 'flex-start',
      }}
      onClick={() => {
        if (removeDisabled || removePermissionLocked) return;
        onRequestRemoveConnector();
      }}
    >
      {t('workspace.connectors.settingsTab.removeInstance')}
      {removePermissionLocked && <PermissionLockIcon />}
    </Button>
  ) : null;

  const removeConnectorControl =
    removeConnectorButton && removeDisabled && removeDisabledTooltip ? (
      <Tooltip content={removeDisabledTooltip}>
        <span style={{ display: 'inline-flex' }}>{removeConnectorButton}</span>
      </Tooltip>
    ) : (
      removeConnectorButton
    );

  return (
    <Flex direction="column" gap="5">
      {/* ── Connector name & ID ── */}
      <SettingsSection title={t('workspace.connectors.settingsTab.connectorIdentitySection')}>
        <Flex direction="column" gap="4">
          <InfoRow label={t('workspace.connectors.settingsTab.connectorNameLabel')}>
            <Flex align="center" gap="2" style={{ flexWrap: 'wrap', minWidth: 0 }}>
              <IconTile>
                <ConnectorIcon type={instance.type} size={18} />
              </IconTile>
              <Flex align="center" gap="2" style={{ minWidth: 0, flex: 1 }}>
                <Text size="2" style={{ color: 'var(--text-primary)' }}>
                  {displayName ?? '—'}
                </Text>
                {displayAppGroup ? (
                  <Text size="2" style={{ color: 'var(--text-secondary)' }}>
                    {displayAppGroup}
                  </Text>
                ) : null}
              </Flex>
            </Flex>
          </InfoRow>
          <InfoRow label={t('workspace.connectors.settingsTab.connectorIdLabel')}>
            <Text
              size="2"
              style={{
                color: 'var(--text-primary)',
                fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
                wordBreak: 'break-all',
              }}
            >
              {instance._key ?? '—'}
            </Text>
          </InfoRow>
        </Flex>
      </SettingsSection>

      {/* ── Created by ── */}
      <SettingsSection title={t('workspace.connectors.settingsTab.createdBySection')}>
        <Flex direction="column" gap="4">
          <InfoRow label={t('workspace.connectors.settingsTab.creator')}>
            {displayCreatorName ? (
              <Flex align="center" gap="2">
                <Avatar
                  size="1"
                  fallback={displayCreatorName.charAt(0)}
                  src={displayCreatorAvatar}
                  radius="full"
                />
                <Text size="2" style={{ color: 'var(--text-primary)' }}>
                  {displayCreatorName}
                </Text>
              </Flex>
            ) : (
              '—'
            )}
          </InfoRow>
          <InfoRow label={t('workspace.connectors.settingsTab.createdOn')}>
            <Text size="2" style={{ color: 'var(--text-primary)' }}>
              {instance.createdAtTimestamp
                ? new Date(instance.createdAtTimestamp).toLocaleDateString(i18n.resolvedLanguage, {
                    day: 'numeric',
                    month: 'short',
                    year: 'numeric',
                  })
                : '—'}
            </Text>
          </InfoRow>
        </Flex>
      </SettingsSection>

      {/* ── Sync Settings ── */}
      <SettingsSection title={t('workspace.connectors.settingsTab.syncSettings')}>
        <Flex direction="column" gap="4">
          {/* Sync Strategy */}
          <Flex direction="column" gap="1">
            <Flex direction="column" gap="2">
              <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {t('workspace.connectors.configTab.syncStrategy')}
              </Text>
              <ReadOnlyField value={syncStrategy} />
            </Flex>
            <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
              <Trans
                i18nKey="workspace.connectors.settingsTab.syncStrategySettingsHint"
                values={{
                  manageConfig: t('workspace.connectors.instancePanel.manageConfig'),
                }}
                components={{
                  bold: <strong style={{ fontWeight: 600, color: 'var(--text-secondary)' }} />,
                }}
              />
            </Text>
          </Flex>

          {/* Sync Interval (shown only for scheduled) */}
          {isScheduled && syncInterval && (
            <Flex direction="column" gap="1">
              <Flex direction="column" gap="2">
                <Text size="2" weight="medium" style={{ color: 'var(--text-primary)' }}>
                  {t('workspace.connectors.configTab.syncInterval')}
                </Text>
                <ReadOnlyField value={syncInterval} />
              </Flex>
              <Text size="1" weight="medium" style={{ color: 'var(--text-secondary)' }}>
                {t('workspace.connectors.configTab.syncIntervalHelper', { name: instance.name })}
              </Text>
            </Flex>
          )}

          <PermissionFilterSetting key={instance._key} instance={instance} />
        </Flex>
      </SettingsSection>

      {/* ── What its records do while it is off ── */}
      <SettingsSection title={t('workspace.connectors.settingsTab.recordsWhenOff.title')}>
        {/* Keyed by connector only: a save must not remount it and drop keyboard focus from the chosen option. */}
        <RecordsWhenOffSection key={instance._key} instance={instance} />
      </SettingsSection>

      {onRequestRemoveConnector ? (
        <Card surface="subtle" style={{ borderColor: 'var(--red-a6)' }}>
          <Flex direction="column" gap="3">
            <Text size="3" weight="medium" color="red">
              {t('workspace.actions.manage.dangerZone')}
            </Text>
            <Text size="2" style={{ color: 'var(--text-secondary)', maxWidth: 420 }}>
              {t('workspace.connectors.settingsTab.removeInstanceDescription')}
            </Text>
            {removeConnectorControl}
          </Flex>
        </Card>
      ) : null}
    </Flex>
  );
}

// ========================================
// Sub-components
// ========================================

function ReadOnlyField({ value }: { value: string }) {
  return (
    <Flex
      align="center"
      px="2"
      style={{
        height: 'var(--control-md)',
        backgroundColor: 'var(--fill-muted)',
        border: '1px solid var(--border-subtle)',
        borderRadius: 'var(--radius-2)',
      }}
    >
      <Text size="2" style={{ color: 'var(--text-primary)' }}>
        {value}
      </Text>
    </Flex>
  );
}
