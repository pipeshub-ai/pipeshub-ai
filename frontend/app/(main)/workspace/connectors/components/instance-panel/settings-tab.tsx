'use client';

import React from 'react';
import { useTranslation, Trans } from 'react-i18next';
import { Flex, Text, Avatar, Box, Button, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { PermissionLockIcon } from '@/config';
import { ConnectorIcon } from '@/app/components/ui';
import { useUserDirectoryEntry } from '@/lib/hooks/use-user-directory-entry';
import { DotSeparator } from '../instance-card/primitives';
import { getSyncStrategyLabel, getSyncIntervalLabel } from '../instance-card/utils';
import type { ConnectorInstance, ConnectorConfig } from '../../types';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { PermissionFilterSetting } from './permission-freshness';
import { RecordsWhenOffSection } from './records-when-off-section';
import { shownAccessMode } from '../../utils/user-access-mode';
import { WorkspaceAccessValue, WorkspaceAccessWarning } from '../user-access/workspace-access-warning';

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
  const accessMode = shownAccessMode(instance, config);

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
      type="button"
      color="red"
      variant="soft"
      disabled={removeDisabled || removePermissionLocked}
      style={{
        alignSelf: 'flex-start',
        cursor: removeDisabled || removePermissionLocked ? 'not-allowed' : 'pointer',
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
    <Flex direction="column" gap="5" style={{ padding: '0' }}>
      {/* ── Connector name & ID ── */}
      <SectionCard title={t('workspace.connectors.settingsTab.connectorIdentitySection')}>
        <Flex direction="column" gap="4">
          <InfoRow
            label={t('workspace.connectors.settingsTab.connectorNameLabel')}
            value={
              <Flex align="center" gap="2" style={{ flexWrap: 'wrap', minWidth: 0 }}>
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
                  }}
                >
                  <ConnectorIcon type={instance.type} size={16} />
                </Flex>
                <Flex align="center" gap="2" style={{ minWidth: 0, flex: 1 }}>
                  <Text size="2" style={{ color: 'var(--gray-12)' }}>
                    {displayName ?? '—'}
                  </Text>
                  {displayAppGroup ? (
                    <>
                      <DotSeparator />
                      <Text size="2" style={{ color: 'var(--gray-11)' }}>
                        {displayAppGroup}
                      </Text>
                    </>
                  ) : null}
                </Flex>
              </Flex>
            }
          />
          <InfoRow
            label={t('workspace.connectors.settingsTab.connectorIdLabel')}
            value={
              <Text
                size="2"
                style={{
                  color: 'var(--gray-12)',
                  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
                  wordBreak: 'break-all',
                }}
              >
                {instance._key ?? '—'}
              </Text>
            }
          />
        </Flex>
      </SectionCard>

      {accessMode ? (
        <SectionCard title={t('workspace.connectors.fieldGroups.notion.access.title')}>
          <InfoRow
            label={t('workspace.connectors.fields.notion.accessMode.label')}
            value={
              accessMode === 'workspace' ? (
                <WorkspaceAccessValue />
              ) : (
                <Text size="2" style={{ color: 'var(--gray-12)' }}>
                  {t(`workspace.connectors.fields.notion.accessMode.options.${accessMode}`)}
                </Text>
              )
            }
          />
          {accessMode === 'workspace' ? <WorkspaceAccessWarning /> : null}
        </SectionCard>
      ) : null}

      {/* ── Created by ── */}
      <SectionCard title={t('workspace.connectors.settingsTab.createdBySection')}>
        <Flex direction="column" gap="4">
          <InfoRow
            label={t('workspace.connectors.settingsTab.creator')}
            value={
              displayCreatorName ? (
                <Flex align="center" gap="2">
                  <Avatar
                    size="1"
                    fallback={displayCreatorName.charAt(0)}
                    src={displayCreatorAvatar}
                    radius="full"
                  />
                  <Text size="2" style={{ color: 'var(--gray-12)' }}>
                    {displayCreatorName}
                  </Text>
                </Flex>
              ) : (
                <Text size="2" style={{ color: 'var(--gray-11)' }}>—</Text>
              )
            }
          />
          <InfoRow
            label={t('workspace.connectors.settingsTab.createdOn')}
            value={
              <Text size="2" style={{ color: 'var(--gray-12)' }}>
                {instance.createdAtTimestamp
                  ? new Date(instance.createdAtTimestamp).toLocaleDateString(i18n.resolvedLanguage, {
                      day: 'numeric',
                      month: 'short',
                      year: 'numeric',
                    })
                  : '—'}
              </Text>
            }
          />
        </Flex>
      </SectionCard>

      {/* ── Sync Settings ── */}
      <SectionCard title={t('workspace.connectors.settingsTab.syncSettings')}>
        <Flex direction="column" gap="4">
          {/* Sync Strategy */}
          <Flex direction="column" gap="1">
            <Flex direction="column" gap="2">
              <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
                {t('workspace.connectors.configTab.syncStrategy')}
              </Text>
              <ReadOnlyField value={syncStrategy} />
            </Flex>
            <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>
              <Trans
                i18nKey="workspace.connectors.settingsTab.syncStrategySettingsHint"
                values={{
                  manageConfig: t('workspace.connectors.instancePanel.manageConfig'),
                }}
                components={{
                  bold: <strong style={{ fontWeight: 600, color: 'var(--gray-11)' }} />,
                }}
              />
            </Text>
          </Flex>

          {/* Sync Interval (shown only for scheduled) */}
          {isScheduled && syncInterval && (
            <Flex direction="column" gap="1">
              <Flex direction="column" gap="2">
                <Text size="2" weight="medium" style={{ color: 'var(--gray-12)' }}>
                  {t('workspace.connectors.configTab.syncInterval')}
                </Text>
                <ReadOnlyField value={syncInterval} />
              </Flex>
              <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>
                {t('workspace.connectors.configTab.syncIntervalHelper', { name: instance.name })}
              </Text>
            </Flex>
          )}

          <PermissionFilterSetting key={instance._key} instance={instance} />
        </Flex>
      </SectionCard>

      {/* ── What its records do while it is off ── */}
      <SectionCard title={t('workspace.connectors.settingsTab.recordsWhenOff.title')}>
        {/* Keyed by connector only: a save must not remount it and drop keyboard focus from the chosen option. */}
        <RecordsWhenOffSection key={instance._key} instance={instance} />
      </SectionCard>

      {onRequestRemoveConnector ? (
        <Flex
          direction="column"
          gap="3"
          p="3"
          style={{
            borderRadius: 'var(--radius-3)',
            border: '1px solid var(--red-a6)',
            backgroundColor: 'var(--red-a2)',
          }}
        >
          <Text size="2" weight="bold" color="red">
            {t('workspace.actions.manage.dangerZone')}
          </Text>
          <Text size="2" color="gray" style={{ maxWidth: 420 }}>
            {t('workspace.connectors.settingsTab.removeInstanceDescription')}
          </Text>
          {removeConnectorControl}
        </Flex>
      ) : null}
    </Flex>
  );
}

// ========================================
// Sub-components
// ========================================

function SectionCard({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <Flex
      direction="column"
      gap="4"
      style={{
        backgroundColor: 'var(--olive-2)',
        border: '1px solid var(--olive-3)',
        borderRadius: 'var(--radius-2)',
        padding: 16,
      }}
    >
      <Flex direction="column" gap="4">
        <Text size="3" weight="medium" style={{ color: 'var(--gray-12)' }}>
          {title}
        </Text>
        <Box
          style={{
            height: 1,
            backgroundColor: 'var(--olive-3)',
            width: '100%',
          }}
        />
      </Flex>
      {children}
    </Flex>
  );
}

function InfoRow({ label, value }: { label: string; value: React.ReactNode }) {
  const isMobile = useIsMobile();
  return (
    <Flex direction={isMobile ? 'column' : 'row'} align={isMobile ? 'start' : 'center'} gap={isMobile ? '1' : '4'}>
      <Text
        size="1"
        weight="medium"
        style={{
          color: 'var(--gray-11)',
          width: isMobile ? 'auto' : 164,
          flexShrink: 0,
        }}
      >
        {label}
      </Text>
      {value}
    </Flex>
  );
}

function ReadOnlyField({ value, leadingIcon }: { value: string; leadingIcon?: string }) {
  return (
    <Flex
      align="center"
      style={{
        height: 32,
        padding: '0 4px',
        backgroundColor: 'var(--gray-a3)',
        border: '1px solid var(--gray-a6)',
        borderRadius: 'var(--radius-2)',
      }}
    >
      {leadingIcon && (
        <Flex
          align="center"
          justify="center"
          style={{ padding: '0 4px' }}
        >
          <MaterialIcon name={leadingIcon} size={16} color="var(--gray-11)" />
        </Flex>
      )}
      <Flex
        align="center"
        style={{ flex: 1, padding: '0 4px' }}
      >
        <Text size="2" style={{ color: 'var(--gray-12)' }}>
          {value}
        </Text>
      </Flex>
    </Flex>
  );
}
