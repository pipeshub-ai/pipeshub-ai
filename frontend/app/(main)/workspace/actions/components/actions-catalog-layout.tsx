'use client';

import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import { EmptyState, NoResults } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { SearchField } from '@/app/components/ui/search-field';
import { SegmentedTabs } from '@/app/components/ui/segmented-tabs';
import { CatalogGrid, CatalogGridSkeleton, CatalogToolbar } from '@/app/(main)/workspace/components/catalog-card';
import { LoadFailed } from '@/app/(main)/workspace/components/load-failed';
import { SettingsPageContainer } from '@/app/(main)/workspace/components/settings-page-container';
import { SettingsPageHeader } from '@/app/(main)/workspace/components/settings-page-header';
import type { ActionCatalogItem } from '../types';
import { ActionCard, type ActionCardCta } from './action-card';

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
  searchPlaceholder,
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
  const { t } = useTranslation();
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
    <SettingsPageContainer>
      <SettingsPageHeader title={title} subtitle={subtitle} actions={trailingAction} />
      <Flex direction="column" gap="5">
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

        {leadingSection}

        <Flex direction="column" gap="3">
          {leadingSection && itemsHeading ? (
            <Text size="3" weight="medium" style={{ color: 'var(--text-primary)' }}>
              {itemsHeading}
            </Text>
          ) : null}

          {isLoading ? (
            <CatalogGridSkeleton label={loadingLabel} />
          ) : (
            <CatalogGrid
              empty={
                onRetry ? (
                  <LoadFailed onRetry={onRetry} />
                ) : !emptyLabel ? null : searchQuery.trim() ? (
                  <NoResults title={emptyLabel} description={t('workspace.users.noFilterResultsHint')} />
                ) : (
                  <EmptyState
                    icon={<MaterialIcon name="extension" size={32} color="var(--text-secondary)" />}
                    title={emptyLabel}
                  />
                )
              }
            >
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
            </CatalogGrid>
          )}
        </Flex>
        {!isLoading ? footer : null}
      </Flex>
    </SettingsPageContainer>
  );
}
