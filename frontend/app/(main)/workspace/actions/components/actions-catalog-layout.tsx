'use client';

import { CardGridSkeleton } from '@/app/components/data-display/page-skeletons';
import React, { useMemo } from 'react';
import { Box, Flex, Grid, Heading, Text, TextField } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { ActionCatalogItem } from '../types';
import { ActionCard, type ActionCardCta } from './action-card';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { pagePaddingX } from '@/app/components/ui/responsive';
import { PAGE_PADDING_TOP, usePagePaddingTop } from '@/app/(main)/workspace/components/settings-page-container';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';

interface SegmentedTab {
  value: string;
  label: string;
}

export interface ActionsCatalogLayoutProps {
  title: string;
  subtitle: string;
  searchPlaceholder?: string;
  searchQuery: string;
  onSearchChange: (value: string) => void;
  tabs: SegmentedTab[];
  activeTab: string;
  onTabChange: (value: string) => void;
  trailingAction?: React.ReactNode;
  /** Shown after the cards once they have loaded. */
  footer?: React.ReactNode;
  /** Its own group of cards above the catalog's (API actions); the catalog then gets `itemsHeading`. */
  leadingSection?: React.ReactNode;
  itemsHeading?: string;
  items: ActionCatalogItem[];
  resolveCta: (item: ActionCatalogItem) => { cta: ActionCardCta; label: string };
  onCta?: (item: ActionCatalogItem) => void;
  onCardClick?: (item: ActionCatalogItem) => void;
  isLoading?: boolean;
  /** Set when the list could not be read: then an empty grid says so instead of `emptyLabel`. */
  onRetry?: () => void;
  loadingLabel: string;
  /** Empty: no empty state, for a page that already says why there is nothing (a note above the list). */
  emptyLabel: string;
  /** When set, tab chip counts use these values (e.g. server filterCounts for my-toolsets). */
  tabCountsOverride?: Record<string, number> | null;
  /**
   * Team / browse catalog: filter **configured** by org instances (`hasOrgInstance`).
   * Personal “my”: filter **authenticated** by user credential state (`isUserAuthenticated`).
   */
  tabFilterMode?: 'orgInstances' | 'userAuth';
  /** Merged catalog cards: hide trailing “+” (personal browse). */
  showQuickAddOnMergedCards?: boolean;
  /**
   * Parent already filtered `items` by tab (and optionally applied server-side search).
   * Skips tab + search filtering inside the layout so counts and the grid stay consistent.
   */
  preFilteredCatalog?: boolean;
}

export function ActionsCatalogLayout({
  title,
  subtitle,
  searchPlaceholder = 'Search...',
  searchQuery,
  onSearchChange,
  tabs,
  activeTab,
  onTabChange,
  trailingAction,
  footer,
  leadingSection,
  itemsHeading,
  items,
  resolveCta,
  onCta,
  onCardClick,
  isLoading = false,
  onRetry,
  loadingLabel,
  emptyLabel,
  tabCountsOverride = null,
  tabFilterMode = 'userAuth',
  showQuickAddOnMergedCards = true,
  preFilteredCatalog = false,
}: ActionsCatalogLayoutProps) {
  const isMobile = useIsMobile();
  const pagePaddingTop = usePagePaddingTop(PAGE_PADDING_TOP);
  const tabFiltered = useMemo(() => {
    if (preFilteredCatalog) return items;
    if (tabFilterMode === 'orgInstances') {
      switch (activeTab) {
        case 'configured':
          return items.filter((c) => c.hasOrgInstance);
        case 'not_configured':
          return items.filter((c) => !c.hasOrgInstance);
        default:
          return items;
      }
    }
    switch (activeTab) {
      case 'authenticated':
        return items.filter((c) => c.isUserAuthenticated);
      case 'not_authenticated':
        return items.filter((c) => !c.isUserAuthenticated);
      default:
        return items;
    }
  }, [items, activeTab, tabFilterMode, preFilteredCatalog]);

  const filtered = useMemo(() => {
    if (preFilteredCatalog) return tabFiltered;
    if (!searchQuery.trim()) return tabFiltered;
    const q = searchQuery.toLowerCase();
    return tabFiltered.filter(
      (c) =>
        c.title.toLowerCase().includes(q) ||
        c.toolsetType.toLowerCase().includes(q) ||
        c.description.toLowerCase().includes(q) ||
        c.category.toLowerCase().includes(q)
    );
  }, [tabFiltered, searchQuery, preFilteredCatalog]);

  const tabCounts = useMemo(() => {
    if (tabCountsOverride) return tabCountsOverride;
    const counts: Record<string, number> = {};
    const searchFiltered = (list: ActionCatalogItem[]) => {
      if (!searchQuery.trim()) return list;
      const q = searchQuery.toLowerCase();
      return list.filter(
        (c) =>
          c.title.toLowerCase().includes(q) ||
          c.toolsetType.toLowerCase().includes(q) ||
          c.description.toLowerCase().includes(q) ||
          c.category.toLowerCase().includes(q)
      );
    };
    const base = searchFiltered(items);
    counts['all'] = base.length;
    counts['configured'] = base.filter((c) => c.hasOrgInstance).length;
    counts['not_configured'] = base.filter((c) => !c.hasOrgInstance).length;
    counts['authenticated'] = base.filter((c) => c.isUserAuthenticated).length;
    counts['not_authenticated'] = base.filter((c) => !c.isUserAuthenticated).length;
    return counts;
  }, [items, searchQuery, tabCountsOverride]);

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
      <Flex justify="between" align="start" wrap="wrap" gap="3" style={{ width: '100%' }}>
        <Flex direction="column" gap="2" style={{ flex: '1 1 240px', minWidth: 0 }}>
          <Heading size="5" weight="medium" style={{ color: 'var(--gray-12)' }}>
            {title}
          </Heading>
          <Text size="2" style={{ color: 'var(--gray-11)' }}>
            {subtitle}
          </Text>
        </Flex>

        {/* Phones: the trailing link sits under the subtitle, above search */}
        {isMobile && trailingAction && <Box width="100%">{trailingAction}</Box>}

        <Box width={{ initial: '100%', sm: '224px' }} flexShrink="0">
          <TextField.Root
            size="2"
            placeholder={searchPlaceholder}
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

      {leadingSection}

      {leadingSection && itemsHeading ? (
        <Text size="3" weight="medium" style={{ color: 'var(--gray-12)' }}>
          {itemsHeading}
        </Text>
      ) : null}

      {isLoading ? (
        <CardGridSkeleton columns={{ initial: '1', sm: '2', md: '3', lg: '3' }}  label={loadingLabel} />
      ) : filtered.length === 0 && onRetry ? (
        <LoadFailed onRetry={onRetry} />
      ) : filtered.length === 0 && !emptyLabel ? null : filtered.length === 0 ? (
        <Flex
          direction="column"
          align="center"
          justify="center"
          gap="2"
          style={{ width: '100%', paddingTop: 80 }}
        >
          <MaterialIcon name="extension" size={48} color="var(--gray-11)" />
          <Text size="2" style={{ color: 'var(--gray-11)' }}>
            {emptyLabel}
          </Text>
        </Flex>
      ) : (
        <Grid columns={{ initial: '1', sm: '2', md: '3', lg: '3' }} gap="4" style={{ width: '100%' }}>
          {filtered.map((item) => {
            const { cta, label } = resolveCta(item);
            return (
              <ActionCard
                key={item.key}
                item={item}
                cta={cta}
                ctaLabel={label}
                showQuickAdd={showQuickAddOnMergedCards}
                onCta={onCta}
                onCardClick={onCardClick}
              />
            );
          })}
        </Grid>
      )}
      {!isLoading ? footer : null}
    </Flex>
  );
}
