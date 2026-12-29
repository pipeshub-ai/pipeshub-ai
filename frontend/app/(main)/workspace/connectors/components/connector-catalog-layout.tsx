'use client';

import React, { useMemo } from 'react';
import { lower } from '@/lib/utils/safe';
import { useTranslation } from 'react-i18next';
import { Flex } from '@radix-ui/themes';
import { EmptyState, NoResults } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SearchField } from '@/app/components/ui/search-field';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { CatalogGrid, CatalogGridSkeleton, CatalogToolbar } from '@/app/(main)/workspace/components/catalog-card';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import type { Connector } from '../types';
import { ConnectorCard } from './connector-card';

// ========================================
// Types
// ========================================

interface SegmentedTab {
  value: string;
  label: string;
}

interface ConnectorCatalogLayoutProps {
  /** Page heading. */
  title: string;
  /** Subtitle. */
  subtitle: string;
  /** Search placeholder text. */
  searchPlaceholder?: string;
  /** Controlled search value. */
  searchQuery: string;
  /** Search change handler. */
  onSearchChange: (value: string) => void;
  /** Tabs for the segmented control. */
  tabs: SegmentedTab[];
  /** Currently selected tab value. */
  activeTab: string;
  /** Tab change handler. */
  onTabChange: (value: string) => void;
  /** Optional way to a sibling page, at the end of the header (e.g. "Your connectors →"). */
  trailingAction?: React.ReactNode;
  /** Optional admin actions in the header, before `trailingAction`. */
  headerActions?: React.ReactNode;
  /** Optional notice shown between the header and the tabs. */
  banner?: React.ReactNode;
  /** Registry connectors to display as cards. */
  registryConnectors: Connector[];
  /** Active connectors to display as cards. */
  activeConnectors: Connector[];
  /** Called when a connector Setup / Add button is clicked. */
  onSetup?: (connector: Connector) => void;
  /** Called when "+" is used to add another instance (catalog active card). */
  onAddInstance?: (connector: Connector) => void;
  /** A connector type whose card offers no "+": no more of it can be added. */
  noAddFor?: string;
  /** Lock the labelled Setup button when create connector is denied. */
  setupPermissionDenied?: boolean;
  /** Called when a connector card body is clicked (navigate to type page). */
  onCardClick?: (connector: Connector) => void;
  /** Whether data is loading. */
  isLoading?: boolean;
  /** Set when a list could not be read: then an empty grid says so instead of "none found". */
  onRetry?: () => void;
  /** Override tab counts for tabs whose content is externally managed. */
  extraTabCounts?: Record<string, number>;
  /** Custom content for a tab, replacing the default connector card grid. */
  tabContent?: React.ReactNode;
  /** Optional content under the connector grid (e.g. an Enterprise Edition notice). */
  footer?: React.ReactNode;
}

// ========================================
// Component
// ========================================

export function ConnectorCatalogLayout({
  title,
  subtitle,
  searchPlaceholder,
  searchQuery,
  onSearchChange,
  tabs,
  activeTab,
  onTabChange,
  trailingAction,
  headerActions,
  banner,
  registryConnectors,
  activeConnectors,
  onSetup,
  onAddInstance,
  noAddFor,
  setupPermissionDenied = false,
  onCardClick,
  isLoading = false,
  onRetry,
  footer,
  extraTabCounts,
  tabContent,
}: ConnectorCatalogLayoutProps) {
  const { t } = useTranslation();
  // Count active (isActive=true) and inactive (isActive=false) instances per connector type
  const { activeCountByType, inactiveCountByType } = useMemo(() => {
    const active: Record<string, number> = {};
    const inactive: Record<string, number> = {};
    for (const c of activeConnectors) {
      if (c.isActive) {
        active[c.type] = (active[c.type] || 0) + 1;
      } else {
        inactive[c.type] = (inactive[c.type] || 0) + 1;
      }
    }
    return { activeCountByType: active, inactiveCountByType: inactive };
  }, [activeConnectors]);

  // Merge registry + active connectors for display, deduplicating by type.
  // Active connectors take priority (isConfigured=true); registry fills in types with no instances.
  // Always use the registry connector's name/description so cards show the type name,
  // not the instance name of the first configured instance.
  const allConnectors = useMemo(() => {
    const registryByType = new Map(registryConnectors.map((c) => [c.type, c]));
    const seenTypes = new Set<string>();
    const result: Connector[] = [];
    for (const c of activeConnectors) {
      if (!seenTypes.has(c.type)) {
        seenTypes.add(c.type);
        const reg = registryByType.get(c.type);
        result.push(reg ? { ...c, name: reg.name, appDescription: reg.appDescription } : c);
      }
    }
    for (const c of registryConnectors) {
      if (!seenTypes.has(c.type)) {
        seenTypes.add(c.type);
        result.push(c);
      }
    }
    return result;
  }, [activeConnectors, registryConnectors]);

  // Apply tab filter. Personal "active"/"inactive" tabs must reflect all instances per type,
  // not the first merged row's isActive (multiple instances can disagree).
  const tabFiltered = useMemo(() => {
    switch (activeTab) {
      case 'configured':
        return allConnectors.filter((c) => c.isConfigured);
      case 'not_configured':
        return allConnectors.filter((c) => !c.isConfigured);
      case 'active':
        return allConnectors.filter((c) => (activeCountByType[c.type] ?? 0) > 0);
      case 'inactive':
        return allConnectors.filter((c) => (inactiveCountByType[c.type] ?? 0) > 0);
      default:
        return allConnectors;
    }
  }, [allConnectors, activeTab, activeCountByType, inactiveCountByType]);

  // Apply search filter
  const filtered = useMemo(() => {
    if (!searchQuery.trim()) return tabFiltered;
    const q = searchQuery.toLowerCase();
    return tabFiltered.filter(
      (c) =>
        lower(c.name).includes(q) ||
        lower(c.type).includes(q) ||
        lower(c.appDescription).includes(q) ||
        lower(c.appGroup).includes(q)
    );
  }, [tabFiltered, searchQuery]);

  // Tab counts
  const tabCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    const searchFiltered = (list: Connector[]) => {
      if (!searchQuery.trim()) return list;
      const q = searchQuery.toLowerCase();
      return list.filter(
        (c) =>
          lower(c.name).includes(q) ||
          lower(c.type).includes(q) ||
          lower(c.appDescription).includes(q) ||
          lower(c.appGroup).includes(q)
      );
    };
    const base = searchFiltered(allConnectors);
    counts['all'] = base.length;
    counts['configured'] = base.filter((c) => c.isConfigured).length;
    counts['not_configured'] = base.filter((c) => !c.isConfigured).length;
    counts['active'] = base.filter((c) => (activeCountByType[c.type] ?? 0) > 0).length;
    counts['inactive'] = base.filter(
      (c) => (inactiveCountByType[c.type] ?? 0) > 0
    ).length;
    if (extraTabCounts) {
      for (const [k, v] of Object.entries(extraTabCounts)) {
        counts[k] = v;
      }
    }
    return counts;
  }, [allConnectors, searchQuery, activeCountByType, inactiveCountByType, extraTabCounts]);

  return (
    <SettingsPageContainer>
      <SettingsPageHeader title={title} subtitle={subtitle} actions={(headerActions || trailingAction) && <>{headerActions}{trailingAction}</>} />
      <Flex direction="column" gap="5">
        {banner}

        <CatalogToolbar
          tabs={
            <SegmentedTabs
              value={activeTab}
              onValueChange={(value) => onTabChange(value)}
              items={tabs.map((tab) => ({ value: tab.value, label: onRetry ? tab.label : `${tab.label} (${tabCounts[tab.value] ?? 0})` }))}
              style={{ minWidth: 'max-content' }}
            />
          }
          search={
            <SearchField
              placeholder={searchPlaceholder ?? t('form.searchPlaceholder')}
              value={searchQuery}
              onChange={onSearchChange}
            />
          }
        />

        {tabContent ? tabContent : isLoading ? (
          <CatalogGridSkeleton label={t('workspace.connectors.loadingConnectors')} />
        ) : (
          <CatalogGrid
            data-tour="connector-grid"
            empty={
              onRetry ? (
                <LoadFailed onRetry={onRetry} />
              ) : searchQuery.trim() ? (
                <NoResults title={t('workspace.connectors.emptyState')} description={t('workspace.users.noFilterResultsHint')} />
              ) : (
                <EmptyState
                  icon={<MaterialIcon name="hub" size={32} color="var(--text-secondary)" />}
                  title={t('workspace.connectors.emptyState')}
                />
              )
            }
          >
            {filtered.map((connector, idx) => (
              <ConnectorCard
                key={`${connector.type}-${connector._key ?? idx}`}
                connector={connector}
                variant={connector.isConfigured ? 'active' : 'registry'}
                activeInstanceCount={activeCountByType[connector.type] ?? 0}
                inactiveInstanceCount={inactiveCountByType[connector.type] ?? 0}
                onSetup={onSetup}
                onAddInstance={onAddInstance}
                canAdd={connector.type !== noAddFor}
                setupPermissionDenied={setupPermissionDenied}
                onCardClick={onCardClick}
              />
            ))}
          </CatalogGrid>
        )}
        {footer}
      </Flex>
    </SettingsPageContainer>
  );
}
