'use client';

import { CardGridSkeleton } from '@/app/components/data-display/page-skeletons';
import React, { useMemo } from 'react';
import { lower } from '@/lib/utils/safe';
import { useTranslation } from 'react-i18next';
import { Box, Flex, Grid, Heading, Text, TextField } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { Connector } from '../types';
import { ConnectorCard } from './connector-card';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { pagePaddingX } from '@/app/components/ui/responsive';
import { PAGE_PADDING_TOP, usePagePaddingTop } from '@/app/(main)/workspace/components/settings-page-container';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';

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
  /** Optional right-side element next to segmented control (e.g. "Your connectors →" link). */
  trailingAction?: React.ReactNode;
  /** Optional admin actions rendered beside the search field in the header. */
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
  const isMobile = useIsMobile();
  const pagePaddingTop = usePagePaddingTop(PAGE_PADDING_TOP);
  const { t } = useTranslation();
  const resolvedSearchPlaceholder = searchPlaceholder ?? t('form.searchPlaceholder');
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
    <Flex
      direction="column"
      gap="5"
      style={{
        width: '100%',
        height: '100%',
        paddingTop: pagePaddingTop,
        paddingBottom: 64,
        paddingInline: pagePaddingX(100),
        overflowY: 'auto',
      }}
    >
      {/* ── Header: title + search ── */}
      <Flex justify="between" align="start" wrap="wrap" gap="3" style={{ width: '100%' }}>
        <Flex direction="column" gap="2" style={{ flex: '1 1 240px', minWidth: 0 }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {title}
          </Heading>
          <Text size="2" style={{ color: 'var(--gray-11)' }}>
            {subtitle}
          </Text>
        </Flex>

        {headerActions}

        {/* Phones: the trailing link sits under the subtitle, above search */}
        {isMobile && trailingAction && <Box width="100%">{trailingAction}</Box>}

        <Box width={{ initial: '100%', sm: '224px' }} flexShrink="0">
          <TextField.Root
            size="2"
            placeholder={resolvedSearchPlaceholder}
            value={searchQuery}
            onChange={(e) => onSearchChange(e.target.value)}
            style={{ width: '100%' }}
          >
            <TextField.Slot>
              <MaterialIcon name="search" size={16} color="var(--gray-11)" />
            </TextField.Slot>
          </TextField.Root>
        </Box>
      </Flex>

      {banner}

      {/* ── Tabs + trailing action ── */}
      <Flex align="center" justify="between" wrap="wrap" gap="3" style={{ width: '100%' }}>
        {/* Phones: scroll the tab row sideways instead of pushing it off-screen */}
        <Box className="no-scrollbar tab-scroll-fade" style={{ maxWidth: '100%', overflowX: 'auto' }}>
          <SegmentedTabs
            value={activeTab}
            onValueChange={(value) => onTabChange(value)}
            items={tabs.map((tab) => ({ value: tab.value, label: onRetry ? tab.label : `${tab.label} (${tabCounts[tab.value] ?? 0})` }))}
            style={{ minWidth: 'max-content' }}
          />
        </Box>
        {!isMobile && trailingAction}
      </Flex>

      {/* ── Connector grid (or custom tab content) ── */}
      {tabContent ? tabContent : isLoading ? (
        <CardGridSkeleton columns={{ initial: '1', sm: '2', md: '3', lg: '3' }}  label={t('workspace.connectors.loadingConnectors')} />
      ) : filtered.length === 0 && onRetry ? (
        <LoadFailed onRetry={onRetry} />
      ) : filtered.length === 0 ? (
        <Flex
          direction="column"
          align="center"
          justify="center"
          gap="2"
          style={{ width: '100%', paddingTop: 80 }}
        >
          <MaterialIcon name="hub" size={48} color="var(--gray-11)" />
          <Text size="2" style={{ color: 'var(--gray-11)' }}>
            {t('workspace.connectors.emptyState')}
          </Text>
        </Flex>
      ) : (
        <Grid
          data-tour="connector-grid"
          columns={{ initial: '1', sm: '2', md: '3', lg: '3' }}
          gap="4"
          style={{ width: '100%' }}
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
        </Grid>
      )}
      {footer}
    </Flex>
  );
}

