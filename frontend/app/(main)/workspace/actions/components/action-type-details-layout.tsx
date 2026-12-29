'use client';

import { useTranslation } from 'react-i18next';
import { Box, Flex, Heading, Text } from '@radix-ui/themes';
import { Spinner } from '@/app/components/ui/spinner';
import { EmptyState } from '@/app/components/ui/empty-state';
import { SearchField } from '@/app/components/ui/search-field';
import { IconButton } from '@/app/components/ui/icon-button';
import { IconTile } from '@/app/components/ui/icon-tile';
import { Button } from '@/app/components/ui/button';
import { Notice } from '@/app/components/ui/notice';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ConnectorIcon } from '@/app/components/ui';
import { resolveConnectorType } from '@/app/components/ui/ConnectorIcon';
import type { BuilderSidebarToolset } from '@/app/(main)/toolsets/api';
import type { RegistryToolsetRow } from '@/app/(main)/toolsets/api';
import { primaryHttpDocumentationUrl } from '@/app/(main)/agents/agent-builder/components/toolset-agent-auth-helpers';
import { EXTERNAL_LINKS } from '@/lib/constants/external-links';
import { useBrand } from '@/lib/branding';
import { ToolsetInstanceRowCard } from './toolset-instance-row-card';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { StoredSettingsBanner } from '@/app/components/stored-settings-banner';
import type { StoredSettingsErrorKind } from '@/lib/api/stored-settings-error';
import { InstanceCardsSkeleton } from '@/app/components/data-display/page-skeletons';

export type ActionInstanceAuthTab = 'all' | 'authenticated' | 'not_authenticated';

export interface ActionTypeInstanceFilter {
  tab: ActionInstanceAuthTab;
  onTabChange: (tab: ActionInstanceAuthTab) => void;
  counts: { all: number; authenticated: number; notAuthenticated: number };
  search: string;
  onSearchChange: (value: string) => void;
  onRefresh?: () => void;
  showInfoBanner?: boolean;
}

export interface ActionTypeDetailsPagination {
  page: number;
  totalPages: number;
  hasNext: boolean;
  hasPrev: boolean;
  onPageChange: (page: number) => void;
}

export interface ActionTypeDetailsLayoutProps {
  /** Breadcrumb parent label: team vs personal actions. */
  scope: 'team' | 'personal';
  registryRow: RegistryToolsetRow | null;
  instances: BuilderSidebarToolset[];
  isLoading: boolean;
  /** In-place update (e.g. after OAuth): keep list visible with a light busy state instead of a full loading swap. */
  listRefreshing?: boolean;
  onBack: () => void;
  /** When omitted, the add button is hidden. */
  onAddInstance?: () => void;
  /** The add button's label (default: "Add instance"). */
  addInstanceLabel?: string;
  onOpenDocs?: () => void;
  onAuthenticateInstance: (instance: BuilderSidebarToolset) => void;
  /** Opens user credential / sign-in panel (personal). */
  onConfigureInstance: (instance: BuilderSidebarToolset) => void;
  /** Admin: OAuth app / instance management (gear); personal: the owner's own actions. */
  onManageInstance?: (instance: BuilderSidebarToolset) => void;
  /** Which rows get the manage gear (default: every row). */
  canManageInstance?: (instance: BuilderSidebarToolset) => boolean;
  /** When set, shows instance tabs, search, refresh, and optional banner (admin team detail). */
  instanceFilter?: ActionTypeInstanceFilter | null;
  /** Server-paginated instance list (type detail). */
  pagination?: ActionTypeDetailsPagination | null;
  /** The stored instances cannot be read: the banner replaces the empty state, and nothing can be added over them. */
  storedSettingsError?: StoredSettingsErrorKind | null;
  /** Admin: the banner's "Replace stored settings" (opens the add form in replace mode). */
  onReplaceStoredSettings?: () => void;
}

export function ActionTypeDetailsLayout({
  scope,
  registryRow,
  instances,
  isLoading,
  listRefreshing = false,
  onBack,
  onAddInstance,
  addInstanceLabel,
  onOpenDocs,
  onAuthenticateInstance,
  onConfigureInstance,
  onManageInstance,
  canManageInstance,
  instanceFilter,
  pagination = null,
  storedSettingsError = null,
  onReplaceStoredSettings,
}: ActionTypeDetailsLayoutProps) {
  const { t } = useTranslation();
  const brand = useBrand();
  const scopeBackLabel =
    scope === 'team' ? t('workspace.actions.typeDetail.scopeTeam') : t('workspace.actions.typeDetail.scopePersonal');
  const title = registryRow?.displayName || registryRow?.name || '';
  const description = registryRow?.description || '';

  const tabItems = instanceFilter
    ? [
        {
          value: 'all' as const,
          label: t('workspace.actions.typeDetail.instanceTabs.all', {
            count: instanceFilter.counts.all,
          }),
        },
        {
          value: 'authenticated' as const,
          label: t('workspace.actions.typeDetail.instanceTabs.authenticated', {
            count: instanceFilter.counts.authenticated,
          }),
        },
        {
          value: 'not_authenticated' as const,
          label: t('workspace.actions.typeDetail.instanceTabs.notAuthenticated', {
            count: instanceFilter.counts.notAuthenticated,
          }),
        },
      ]
    : [];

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
            {scopeBackLabel}
          </Button>
          <MaterialIcon name="chevron_right" size={14} color="var(--text-secondary)" />
          <Text size="2" weight="medium" truncate style={{ color: 'var(--text-primary)' }}>
            {title}
          </Text>
        </Flex>

        <Flex justify="between" align="start" wrap="wrap" gap="4" style={{ width: '100%' }}>
          <Flex align="start" gap="3" style={{ flex: '1 1 320px', minWidth: 0 }}>
            <IconTile size="lg">
              {registryRow?.name ? (
                <ConnectorIcon type={resolveConnectorType(registryRow.name)} size={24} />
              ) : (
                <MaterialIcon name="bolt" size={22} />
              )}
            </IconTile>
            <Flex direction="column" gap="1" style={{ minWidth: 0 }}>
              <Heading size="5" weight="medium" style={{ color: 'var(--text-primary)' }}>
                {title}
              </Heading>
              {description ? (
                <Text size="2" style={{ color: 'var(--text-secondary)', maxWidth: '72ch' }}>
                  {description}
                </Text>
              ) : null}
            </Flex>
          </Flex>

          <Flex align="center" gap="2" wrap="wrap">
            {instanceFilter?.onRefresh ? (
              <IconButton
                type="button"
                intent="secondary"
                size="md"
                icon="refresh"
                loading={listRefreshing}
                aria-label={
                  listRefreshing
                    ? t('workspace.actions.typeDetail.refreshingList')
                    : t('workspace.actions.typeDetail.refresh')
                }
                onClick={() => instanceFilter.onRefresh?.()}
              />
            ) : null}
            <Button
              type="button"
              intent="secondary"
              icon="open_in_new"
              onClick={() => {
                if (onOpenDocs) {
                  onOpenDocs();
                  return;
                }
                const url =
                  primaryHttpDocumentationUrl(registryRow?.documentationLinks) ||
                  brand.docsHref() ||
                  EXTERNAL_LINKS.documentation;
                window.open(url, '_blank', 'noopener,noreferrer');
              }}
            >
              {t('workspace.actions.documentation')}
            </Button>
            {onAddInstance ? (
              <Button icon="add" onClick={onAddInstance} disabled={storedSettingsError === 'unreadable'}>
                {addInstanceLabel ?? t('workspace.actions.typeDetail.addInstance')}
              </Button>
            ) : null}
          </Flex>
        </Flex>

        {instanceFilter ? (
          <Flex align="center" justify="between" gap="4" wrap="wrap" style={{ width: '100%' }}>
            <SegmentedTabs
              value={instanceFilter.tab}
              onValueChange={(v) => instanceFilter.onTabChange(v)}
              items={tabItems.map((item) => ({ value: item.value, label: item.label, disabled: listRefreshing }))}
            />
            <SearchField
              placeholder={t('workspace.actions.typeDetail.searchInstances')}
              value={instanceFilter.search}
              disabled={listRefreshing}
              loading={listRefreshing}
              onChange={instanceFilter.onSearchChange}
              style={{ flex: '0 1 320px', minWidth: 'min(220px, 100%)' }}
            />
          </Flex>
        ) : null}

        {storedSettingsError ? (
          <StoredSettingsBanner kind={storedSettingsError} onReplace={onReplaceStoredSettings} />
        ) : isLoading && instances.length === 0 ? (
          <InstanceCardsSkeleton count={2} label={t('workspace.actions.loading')} />
        ) : !isLoading && instances.length === 0 ? (
          <EmptyState
            icon={<MaterialIcon name="extension" size={40} color="var(--text-tertiary)" />}
            title={t('workspace.actions.typeDetail.empty')}
          />
        ) : (
          <Box className="enter-fade" style={{ width: '100%' }}>
            {listRefreshing ? (
              <Flex align="center" gap="2" mb="3" role="status" aria-live="polite">
                <Spinner size={12} />
                <Text size="1" style={{ color: 'var(--text-secondary)', letterSpacing: '0.02em' }}>
                  {t('workspace.actions.typeDetail.refreshingList')}
                </Text>
              </Flex>
            ) : null}
            <Flex
              direction="column"
              gap="4"
              style={{
                opacity: listRefreshing ? 0.9 : 1,
                transition: 'opacity var(--motion-control) var(--motion-ease)',
                pointerEvents: listRefreshing ? 'none' : 'auto',
              }}
            >
              {instanceFilter ? null : (
                <Text size="2" weight="medium" style={{ color: 'var(--text-secondary)' }}>
                  {t('workspace.actions.typeDetail.instancesHeading', { count: instances.length })}
                </Text>
              )}
              {instances.map((inst) => (
                <ToolsetInstanceRowCard
                  key={inst.instanceId || inst.instanceName}
                  scope={scope}
                  instance={inst}
                  onAuthenticate={() => onAuthenticateInstance(inst)}
                  onConfigure={() => onConfigureInstance(inst)}
                  onManage={
                    onManageInstance && (canManageInstance?.(inst) ?? true) ? () => onManageInstance(inst) : undefined
                  }
                />
              ))}
              {pagination && pagination.totalPages > 1 ? (
                <Flex align="center" justify="center" gap="3" mt="4" wrap="wrap">
                  <Button
                    intent="secondary"
                    type="button"
                    disabled={!pagination.hasPrev || listRefreshing}
                    onClick={() => pagination.onPageChange(pagination.page - 1)}
                  >
                    {t('workspace.actions.typeDetail.paginationPrevious')}
                  </Button>
                  <Text size="2" color="gray">
                    {t('workspace.actions.typeDetail.paginationPage', {
                      current: pagination.page,
                      total: pagination.totalPages,
                    })}
                  </Text>
                  <Button
                    intent="secondary"
                    type="button"
                    disabled={!pagination.hasNext || listRefreshing}
                    onClick={() => pagination.onPageChange(pagination.page + 1)}
                  >
                    {t('workspace.actions.typeDetail.paginationNext')}
                  </Button>
                </Flex>
              ) : null}
            </Flex>
          </Box>
        )}

        {instanceFilter?.showInfoBanner ? (
          <Notice>
            {scope === 'team'
              ? t('workspace.actions.typeDetail.teamInstanceInfo')
              : t('workspace.actions.typeDetail.personalInstanceInfo')}
          </Notice>
        ) : null}
      </Flex>
    </SettingsPageContainer>
  );
}
