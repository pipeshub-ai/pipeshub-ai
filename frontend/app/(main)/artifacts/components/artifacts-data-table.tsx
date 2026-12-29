'use client';

import type { ReactNode, RefObject } from 'react';
import Link from 'next/link';
import { Flex } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { EmptyIcon } from '@/app/components/ui';
import { EmptyState } from '@/app/components/ui/empty-state';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useTranslation } from 'react-i18next';
import type { ArtifactListItem, ArtifactsOwnership, ArtifactsSortField, ArtifactsViewMode } from '../types';
import type { ArtifactActionHandlers } from './artifact-actions';
import type { PaginationState } from '@/app/components/data-display/pagination-footer';
import { ArtifactsListView } from './artifacts-list-view';
import { ArtifactsGridView } from './artifacts-grid-view';
import { ArtifactsGridSkeleton, ArtifactsListSkeleton } from './artifacts-skeleton';

interface ArtifactsDataTableProps extends ArtifactActionHandlers {
  items: ArtifactListItem[];
  viewMode: ArtifactsViewMode;
  ownership: ArtifactsOwnership;
  isLoading: boolean;
  error: string | null;
  /** Why the list did not load, in the server's words; the generic hint when empty. */
  errorHint?: string;
  /** Search, type or date filters are narrowing the list. */
  hasActiveFilters: boolean;
  sortBy: ArtifactsSortField;
  sortOrder: 'asc' | 'desc';
  onSort: (field: ArtifactsSortField) => void;
  onRetry: () => void;
  onClearFilters: () => void;
  /** Focus lands here after a delete removes the focused row. */
  listRef?: RefObject<HTMLDivElement | null>;
  pagination: PaginationState;
  onPageChange: (page: number) => void;
}

export function ArtifactsDataTable({
  items,
  viewMode,
  ownership,
  isLoading,
  error,
  errorHint,
  hasActiveFilters,
  sortBy,
  sortOrder,
  onSort,
  onRetry,
  onClearFilters,
  listRef,
  pagination,
  onPageChange,
  ...handlers
}: ArtifactsDataTableProps) {
  const { t } = useTranslation();
  const region = (content: ReactNode, busy = false) => (
    <Flex
      ref={listRef}
      tabIndex={-1}
      direction="column"
      aria-label={t('nav.allArtifacts')}
      aria-busy={busy}
      style={{ flex: 1, minHeight: 0, outline: 'none', opacity: busy ? 0.6 : 1, transition: 'opacity var(--motion-micro) var(--motion-ease)' }}
    >
      {content}
    </Flex>
  );

  if (error) {
    return region(
      <EmptyState
        icon={<MaterialIcon name="cloud_off" size={40} color="var(--text-secondary)" />}
        title={error}
        description={errorHint || t('artifacts.loadFailedHint')}
        action={
          <Button intent="secondary" icon="refresh" onClick={onRetry}>
            {t('action.tryAgain')}
          </Button>
        }
      />,
    );
  }

  if (isLoading && items.length === 0) {
    return region(
      viewMode === 'grid' ? (
        <ArtifactsGridSkeleton label={t('nav.allArtifacts')} />
      ) : (
        <ArtifactsListSkeleton label={t('nav.allArtifacts')} />
      ),
    );
  }

  if (items.length === 0) {
    return region(hasActiveFilters ? (
      <EmptyState
        icon={<MaterialIcon name="search_off" size={40} color="var(--text-secondary)" />}
        title={t('artifacts.noMatches')}
        description={t('artifacts.noMatchesHint')}
        action={
          <Button intent="secondary" onClick={onClearFilters}>
            {t('artifacts.clearFilters')}
          </Button>
        }
      />
    ) : (
      <EmptyState
        icon={<EmptyIcon />}
        title={ownership === 'shared' ? t('artifacts.emptyShared') : t('artifacts.empty')}
        description={ownership === 'shared' ? t('artifacts.emptySharedHint') : t('artifacts.emptyHint')}
        action={
          ownership === 'shared' ? undefined : (
            <Button intent="accent" asChild>
              <Link href="/chat/">
                <MaterialIcon name="chat_bubble_outline" size={16} />
                {t('chat.startChat')}
              </Link>
            </Button>
          )
        }
      />
    ));
  }

  const view =
    viewMode === 'grid' ? (
      <ArtifactsGridView items={items} pagination={pagination} onPageChange={onPageChange} {...handlers} />
    ) : (
      <ArtifactsListView
        items={items}
        sortBy={sortBy}
        sortOrder={sortOrder}
        onSort={onSort}
        pagination={pagination}
        onPageChange={onPageChange}
        {...handlers}
      />
    );

  return region(view, isLoading);
}
