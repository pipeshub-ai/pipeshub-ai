'use client';

import { InstanceCardsSkeleton } from '@/app/components/data-display/page-skeletons';
import React, { useCallback, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Heading, Text, Box } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconTile } from '@/app/components/ui/icon-tile';
import { ConnectorIcon, MaterialIcon } from '@/app/components/ui';
import { PermissionLockIcon } from '@/config';
import { ConnectorInfoNotice } from './connector-info-notice';
import { InstanceCard } from './instance-card';
import type { Connector, ConnectorInstance, ConnectorConfig, ConnectorScope } from '../types';
import { toastApiFailure } from '@/lib/api/error-toast';
import { getConnectorInfoText, getConnectorDocumentationUrl } from '../utils/connector-metadata';
import { getPersonalConnectorRedirectType } from '../utils/admin-access-helpers';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';


// ========================================
// Props
// ========================================

interface ConnectorDetailsLayoutProps {
  /** Connector type info */
  connector: Connector | null;
  /** @deprecated Not read; kept so edition pages that still pass it compile. */
  scope?: ConnectorScope;
  /** Scope label for breadcrumb */
  scopeLabel: string;
  /** Instances for this connector type */
  instances: ConnectorInstance[];
  /** Per-instance config data from API */
  instanceConfigs?: Record<string, ConnectorConfig>;
  /** Loading state */
  isLoading: boolean;
  /** Navigate back to connectors list */
  onBack: () => void;
  /** Add another instance */
  onAddInstance: () => void;
  /** Show lock on Add Instance (labelled button) instead of a denied dialog. */
  createPermissionDenied?: boolean;
  /** Open external docs */
  onOpenDocs?: () => void;
  /** Manage a specific instance (open panel) */
  onManageInstance: (instance: ConnectorInstance) => void;
  /** Enable / disable sync (POST …/toggle with type sync) */
  onToggleSyncActive: (instance: ConnectorInstance) => void | Promise<void>;
  /** Open chevron → management panel */
  onInstanceChevron: (instance: ConnectorInstance) => void;
  /** Refresh all instance rows + configs for this connector type */
  onRefreshAll?: () => void | Promise<void>;
  isRefreshingAll?: boolean;
  /** Refresh one instance row + config */
  onRefreshInstance?: (instance: ConnectorInstance) => void | Promise<unknown>;
  /** Extra action buttons rendered on each instance card */
  renderInstanceActions?: (instance: ConnectorInstance) => React.ReactNode;
}

// ========================================
// ConnectorDetailsLayout
// ========================================

export function ConnectorDetailsLayout({
  connector,
  scopeLabel,
  instances,
  instanceConfigs,
  isLoading,
  onBack,
  onAddInstance,
  createPermissionDenied = false,
  onOpenDocs,
  onManageInstance,
  onToggleSyncActive,
  onInstanceChevron,
  onRefreshAll,
  isRefreshingAll = false,
  onRefreshInstance,
  renderInstanceActions,
}: ConnectorDetailsLayoutProps) {
  const { t } = useTranslation();
  const connectorName = connector?.name ?? '';
  const connectorInfoText = getConnectorInfoText(connector);

  const personalConnectorType = getPersonalConnectorRedirectType(connector);

  const emailVisibilityDocUrl = React.useMemo(() => {
    if (!connector || (connector.type !== 'Confluence' && connector.type !== 'Jira')) {
      return null;
    }
    const baseUrl = getConnectorDocumentationUrl(connector);
    if (!baseUrl) return null;
    return `${baseUrl}#prerequisite-email-visibility`;
  }, [connector]);

  const [refreshingCardIds, setRefreshingCardIds] = useState<Set<string>>(() => new Set());

  const handleRefreshAllClick = useCallback(async () => {
    if (!onRefreshAll || isRefreshingAll) return;
    const ids = instances
      .map((i) => i._key)
      .filter((id): id is string => Boolean(id));
    setRefreshingCardIds(new Set(ids));
    try {
      await onRefreshAll();
    } finally {
      setRefreshingCardIds(new Set());
    }
  }, [onRefreshAll, isRefreshingAll, instances]);

  const handleRefreshCardClick = useCallback(
    async (instance: ConnectorInstance) => {
      const id = instance._key;
      if (!id || !onRefreshInstance || refreshingCardIds.has(id)) return;

      setRefreshingCardIds((prev) => new Set(prev).add(id));
      try {
        await onRefreshInstance(instance);
      } catch (error) {
        toastApiFailure(error, t('workspace.connectors.toasts.refreshInstancesError'));
      } finally {
        setRefreshingCardIds((prev) => {
          const next = new Set(prev);
          next.delete(id);
          return next;
        });
      }
    },
    [onRefreshInstance, refreshingCardIds, t]
  );

  return (
    <SettingsPageContainer>
      <Flex direction="column" gap="5">
        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
          <Button
            type="button"
            intent="quiet"
            size="sm"
            icon="arrow_back"
            onClick={onBack}
            style={{ flexShrink: 0, marginLeft: 'calc(-1 * var(--space-2))' }}
          >
            {scopeLabel}
          </Button>
          <MaterialIcon name="chevron_right" size={14} color="var(--text-secondary)" />
          <Text size="2" weight="medium" truncate style={{ color: 'var(--text-primary)' }}>
            {connectorName}
          </Text>
        </Flex>

        <Flex justify="between" align="start" wrap="wrap" gap="4" style={{ width: '100%' }}>
          <Flex align="start" gap="3" style={{ flex: '1 1 320px', minWidth: 0 }}>
            {connector && (
              <IconTile size="lg">
                <ConnectorIcon type={connector.type} size={24} />
              </IconTile>
            )}
            <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
              <Heading size="5" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {connectorName}
              </Heading>
              <Text size="2" style={{ color: 'var(--text-secondary)', maxWidth: '72ch' }}>
                {connector?.appDescription}
              </Text>
            </Flex>
          </Flex>

          <Flex align="center" gap="2" wrap="wrap">
            {onOpenDocs && (
              <IconButton
                type="button"
                intent="secondary"
                size="md"
                icon="open_in_new"
                tooltip
                aria-label={t('workspace.actions.documentation')}
                onClick={onOpenDocs}
              />
            )}
            {onRefreshAll && instances.length > 0 ? (
              <Button
                intent="secondary"
                type="button"
                icon="refresh"
                disabled={isLoading}
                loading={isRefreshingAll}
                onClick={() => void handleRefreshAllClick()}
              >
                {t('workspace.connectors.refreshAllInstances')}
              </Button>
            ) : null}
            <Button
              icon="add"
              onClick={() => {
                if (createPermissionDenied) return;
                onAddInstance();
              }}
            >
              {t('workspace.connectors.addInstance')}
              {createPermissionDenied && <PermissionLockIcon />}
            </Button>
          </Flex>
        </Flex>

        {connectorInfoText ? (
          <ConnectorInfoNotice
            text={connectorInfoText}
            emailVisibilityDocUrl={emailVisibilityDocUrl}
            personalConnectorType={personalConnectorType}
          />
        ) : null}

        {/* ── Instance list ── */}
        {isLoading ? (
          <InstanceCardsSkeleton label={t('workspace.connectors.loadingInstances')} />
        ) : instances.length === 0 ? (
          <EmptyState icon={<MaterialIcon name="hub" size={40} color="var(--text-tertiary)" />} title={t('workspace.connectors.noInstances')} />
        ) : (
          // Two cards per row once there is room for both; one on narrow screens.
          <Box
            className="stagger"
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fill, minmax(min(100%, 480px), 1fr))',
              gap: 'var(--space-4)',
            }}
          >
            {instances.map((instance) => (
              <InstanceCard
                // Keyed by id alone: turning sync on also authenticates the instance, and a
                // rebuilt card drops the keyboard focus its switch had.
                key={instance._key}
                instance={instance}
                config={instance._key ? instanceConfigs?.[instance._key] : undefined}
                onManage={onManageInstance}
                onToggleSyncActive={onToggleSyncActive}
                onChevronClick={onInstanceChevron}
                isRefreshing={instance._key ? refreshingCardIds.has(instance._key) : false}
                onRefresh={
                  onRefreshInstance && instance._key
                    ? () => void handleRefreshCardClick(instance)
                    : undefined
                }
                renderExtraActions={renderInstanceActions}
              />
            ))}
          </Box>
        )}
      </Flex>
    </SettingsPageContainer>
  );
}
