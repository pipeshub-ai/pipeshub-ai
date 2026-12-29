'use client';

import { PAGE_INSET } from '@/app/components/ui/responsive';
import React, { useCallback, useMemo } from 'react';
import type { TFunction } from 'i18next';
import { Box, Flex, Grid, Tabs } from '@radix-ui/themes';
import { IconButton } from '@/app/components/ui/icon-button';
import { Badge } from '@/app/components/ui/badge';
import { NoResults } from '@/app/components/ui/empty-state';
import { SearchField } from '@/app/components/ui/search-field';
import { useTranslation } from 'react-i18next';
import { ModelRowsSkeleton } from './model-rows-skeleton';
import { AnimatedTabsList } from '@/app/components/ui/animated-tabs-list';
import { EXTERNAL_LINKS } from '@/lib/constants/external-links';
import { useBrand } from '@/lib/branding';
import { useIsMobile, useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { MOBILE_PAGE_PADDING_TOP, PAGE_PADDING_TOP } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import { WorkspaceDocsButton } from '@/app/(main)/workspace/components/workspace-docs-button';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import type { AIModelProvider, ConfiguredModel } from '../types';
import type { CapabilitySection } from '../types';
import { CAPABILITY_SECTION_ORDER, modelTypesForSection } from '../types';
import type { MainSection } from '../store';
import { aiModelsCapabilityBadge, aiModelsCapabilityLabel, aiModelsCapabilitySectionTab } from '../capability-i18n';
import { ProviderRow } from './provider-card';
import { ConfiguredModelsGrid } from './configured-models-grid';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';

export type ProviderGridLayout = 'page' | 'embedded';

interface ProviderGridProps {
  providers: AIModelProvider[];
  configuredModels: Record<string, ConfiguredModel[]>;
  searchQuery: string;
  onSearchChange: (q: string) => void;
  mainSection: MainSection;
  onMainSectionChange: (section: MainSection) => void;
  capabilitySection: CapabilitySection;
  onCapabilitySectionChange: (section: CapabilitySection) => void;
  onAdd: (provider: AIModelProvider, capability: string) => void;
  onEdit: (provider: AIModelProvider, capability: string, model: ConfiguredModel) => void;
  onSetDefault: (modelType: string, modelKey: string) => Promise<void>;
  onDelete: (modelType: string, modelKey: string, modelName: string) => void;
  onRotate?: (model: ConfiguredModel) => void;
  onIdentityForwarding?: (model: ConfiguredModel) => void;
  isLoading?: boolean;
  /** The list of the open tab could not be read. */
  loadFailed?: boolean;
  onRefresh: () => void;
  /** Full workspace page vs compact onboarding-style panel. */
  layout?: ProviderGridLayout;
  /** When unset, true for `page` layout and false for `embedded`. */
  showPageHeader?: boolean;
  /** When unset, `all` for page layout and `hidden` for embedded. */
  capabilityTabs?: 'all' | 'hidden';
  /** When true, hide capability chips on each provider row. */
  hideCapabilityBadges?: boolean;
  /** Passed to configured-models list; false hides built-in embedding row (e.g. onboarding). */
  showEmbeddingBuiltinPlaceholder?: boolean;
  /** Extra page-header actions, rendered before Documentation. */
  headerActions?: React.ReactNode;
  /** Content rendered between the page header and the section tabs. */
  belowHeader?: React.ReactNode;
}

function providerMatchesSearch(
  provider: AIModelProvider,
  q: string,
  t: TFunction
): boolean {
  if (!q.trim()) return true;
  const qq = q.toLowerCase();
  if (provider.name.toLowerCase().includes(qq)) return true;
  if (provider.providerId.toLowerCase().includes(qq)) return true;
  if (provider.description.toLowerCase().includes(qq)) return true;
  if ((provider.notice ?? '').toLowerCase().includes(qq)) return true;
  if ((provider.noticeTitle ?? '').toLowerCase().includes(qq)) return true;
  for (const cap of provider.capabilities) {
    const dn = aiModelsCapabilityLabel(t, cap).toLowerCase();
    const badge = aiModelsCapabilityBadge(t, cap).toLowerCase();
    if (dn.includes(qq) || badge.includes(qq)) return true;
  }
  return false;
}

export function ProviderGrid({
  providers,
  configuredModels,
  searchQuery,
  onSearchChange,
  mainSection,
  onMainSectionChange,
  capabilitySection,
  onCapabilitySectionChange,
  onAdd,
  onEdit,
  onSetDefault,
  onDelete,
  onRotate,
  onIdentityForwarding,
  isLoading = false,
  loadFailed = false,
  onRefresh,
  layout = 'page',
  showPageHeader: showPageHeaderProp,
  capabilityTabs: capabilityTabsProp,
  hideCapabilityBadges = false,
  showEmbeddingBuiltinPlaceholder = true,
  headerActions,
  belowHeader,
}: ProviderGridProps) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const isDrawerLayout = useIsBelowDesktop();
  const brand = useBrand();
  const docsOverviewUrl =
    brand.docsHref('ai-models/overview') ?? `${EXTERNAL_LINKS.documentation}ai-models/overview`;
  const isEmbedded = layout === 'embedded';
  const showPageHeader = showPageHeaderProp ?? !isEmbedded;
  const capabilityTabs = capabilityTabsProp ?? (isEmbedded ? 'hidden' : 'all');

  const matchSearch = useCallback(
    (p: AIModelProvider, q: string) => providerMatchesSearch(p, q, t),
    [t]
  );

  const capabilityFilteredProviders = useMemo(
    () => providers.filter((p) => p.capabilities.includes(capabilitySection)),
    [providers, capabilitySection]
  );

  const searchFilteredProviders = useMemo(
    () => capabilityFilteredProviders.filter((p) => matchSearch(p, searchQuery)),
    [capabilityFilteredProviders, searchQuery, matchSearch]
  );

  const configuredCount = useMemo(() => {
    const types = modelTypesForSection(capabilitySection);
    let total = 0;
    for (const mt of types) {
      total += (configuredModels[mt] ?? []).length;
    }
    return total;
  }, [configuredModels, capabilitySection]);

  const searchField = (
    <Box flexGrow="1" minWidth="0" maxWidth={{ sm: '360px' }}>
      <SearchField
        placeholder={t('workspace.aiModels.searchPlaceholder')}
        value={searchQuery}
        onChange={onSearchChange}
      />
    </Box>
  );

  const refreshButton = (
    <IconButton
      intent="secondary"
      icon="refresh"
      size="md"
      tooltip
      aria-label={t('workspace.aiModels.refreshTitle')}
      onClick={onRefresh}
    />
  );

  const pagePaddingY = 'clamp(var(--space-6), 3vw, 64px)';

  /** Page: one outer scroll (workspace shell). Embedded: fill panel and scroll inside. */
  const rootLayoutStyle: React.CSSProperties = isEmbedded
    ? { height: '100%', overflowY: 'auto' }
    : { minHeight: '100%', overflowY: 'visible' };

  const body = loadFailed && !isLoading ? (
    <LoadFailed onRetry={onRefresh} />
  ) : mainSection === 'providers' ? (
    isLoading ? (
      <ModelRowsSkeleton
        variant="provider"
        count={8}
        label={t('workspace.aiModels.loadingProviders')}
        hideCapabilityBadges={hideCapabilityBadges}
      />
    ) : searchFilteredProviders.length === 0 ? (
      <NoResults title={t('workspace.aiModels.emptyProviders')} description={null} />
    ) : (
      <Grid columns={{ initial: '1', md: '2' }} gap="4" className="stagger" style={{ width: '100%' }}>
        {searchFilteredProviders.map((provider) => (
          <ProviderRow
            key={provider.providerId}
            provider={provider}
            onConfigure={() => onAdd(provider, capabilitySection)}
            hideCapabilityBadges={hideCapabilityBadges}
          />
        ))}
      </Grid>
    )
  ) : (
    <ConfiguredModelsGrid
      providers={providers}
      configuredModels={configuredModels}
      capabilitySection={capabilitySection}
      searchQuery={searchQuery}
      onEdit={onEdit}
      onSetDefault={onSetDefault}
      onDelete={onDelete}
      onRotate={onRotate}
      onIdentityForwarding={onIdentityForwarding}
      isLoading={isLoading}
      showEmbeddingBuiltinPlaceholder={showEmbeddingBuiltinPlaceholder}
    />
  );

  return (
    <Flex
      direction="column"
      gap={isEmbedded ? '4' : '5'}
      style={{
        width: '100%',
        minWidth: 0,
        boxSizing: 'border-box',
        ...rootLayoutStyle,
        ...(isEmbedded
          ? {
            paddingTop: 0,
            paddingBottom: 0,
            paddingLeft: 0,
            paddingRight: 0,
          }
          : {
            paddingTop: isDrawerLayout ? MOBILE_PAGE_PADDING_TOP : PAGE_PADDING_TOP,
            paddingBottom: pagePaddingY,
            paddingInline: PAGE_INSET,
          }),
      }}
    >
      {showPageHeader ? (
        // The header's own margin is the gap below it.
        <Box mb="-5">
          <SettingsPageHeader
            title={t('workspace.aiModels.title')}
            subtitle={t('workspace.aiModels.subtitle')}
            actions={
              <>
                {refreshButton}
                <WorkspaceDocsButton href={docsOverviewUrl} label={t('workspace.aiModels.documentation')} />
                {headerActions}
              </>
            }
          />
        </Box>
      ) : null}

      {belowHeader}

      {/* Primary sections: page = tabs + search; embedded = tabs + refresh + search */}
      <Flex
        direction={{ initial: 'column', sm: 'row' }}
        align={{ initial: 'stretch', sm: 'center' }}
        justify={{ initial: 'start', sm: 'between' }}
        gap="3"
        wrap="wrap"
        style={{ width: '100%', minWidth: 0, flexShrink: 0 }}
      >
        <Box width={{ initial: '100%', sm: 'auto' }} minWidth="0">
          <SegmentedTabs
            value={mainSection}
            onValueChange={(v) => onMainSectionChange(v)}
            fill={isMobile}
            items={[
              { value: 'providers' as MainSection, label: t('workspace.aiModels.mainSectionProviders') },
              {
                value: 'configured' as MainSection,
                label: t('workspace.aiModels.mainSectionConfigured'),
                badge:
                  configuredCount > 0 ? (
                    <Badge className="figures">{configuredCount}</Badge>
                  ) : undefined,
              },
            ]}
          />
        </Box>
        <Flex
          align="center"
          gap="3"
          justify={{ initial: 'start', sm: 'end' }}
          // Basis 240px in the row layout: below that the search drops under the tabs instead of shrinking.
          style={{ flex: isMobile ? 1 : '1 1 240px', minWidth: 0 }}
        >
          {!showPageHeader && refreshButton}
          {searchField}
        </Flex>
      </Flex>

      {capabilityTabs === 'all' ? (
        <Tabs.Root
          value={capabilitySection}
          onValueChange={(v) => onCapabilitySectionChange(v as CapabilitySection)}
          style={{ width: '100%', minWidth: 0 }}
        >
          <AnimatedTabsList size="2">
            {CAPABILITY_SECTION_ORDER.map((tabId) => (
              <Tabs.Trigger key={tabId} value={tabId}>
                {aiModelsCapabilitySectionTab(t, tabId)}
              </Tabs.Trigger>
            ))}
          </AnimatedTabsList>
          <Tabs.Content value={capabilitySection} style={{ paddingTop: 'var(--space-5)' }}>
            {/* Keyed so each switch plays the entrance again; not on Tabs.Content, which cancels its own mount animation */}
            <Box key={`${mainSection}-${capabilitySection}`} className="tab-panel-in">
              {body}
            </Box>
          </Tabs.Content>
        </Tabs.Root>
      ) : (
        body
      )}
    </Flex>
  );
}
