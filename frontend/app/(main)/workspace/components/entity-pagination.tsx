'use client';

import React from 'react';
import { DropdownMenu, Flex, Separator, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';

const LIMITS = [10, 25, 50, 100];

interface PagerProps {
  /** "Showing 1-25 of 60 items"; empty with no rows, as the table's empty state says so. */
  summary: string;
  previousLabel: string;
  nextLabel: string;
  hasPrevious: boolean;
  hasNext: boolean;
  onPrevious: () => void;
  onNext: () => void;
  /** Between the two buttons. */
  page?: number;
  limit?: number;
  onLimitChange?: (limit: number) => void;
  /** "25 per page", for the size menu and its entries. */
  perPageLabel: (limit: number) => string;
}

/** The foot of a table card: what is shown, the two page buttons, and the page size. */
export function Pager({
  summary,
  previousLabel,
  nextLabel,
  hasPrevious,
  hasNext,
  onPrevious,
  onNext,
  page,
  limit,
  onLimitChange,
  perPageLabel,
}: PagerProps) {
  return (
    <Flex
      justify="between"
      align="center"
      wrap="wrap"
      gap="2"
      style={{
        padding: 'var(--space-3) var(--space-4)',
        borderTop: '1px solid var(--border-subtle)',
        flexShrink: 0,
        width: '100%',
      }}
    >
      <Text size="2" style={{ color: 'var(--text-secondary)', fontVariantNumeric: 'tabular-nums' }}>
        {summary}
      </Text>

      <Flex gap="2" align="center">
        <Button intent="quiet" size="sm" icon="chevron_left" disabled={!hasPrevious} onClick={onPrevious}>
          {previousLabel}
        </Button>
        {page !== undefined && (
          <Text size="1" weight="medium" align="center" style={{ minWidth: 20, color: 'var(--text-primary)', fontVariantNumeric: 'tabular-nums' }}>
            {page}
          </Text>
        )}
        <Button intent="quiet" size="sm" iconEnd="chevron_right" disabled={!hasNext} onClick={onNext}>
          {nextLabel}
        </Button>

        {onLimitChange && limit !== undefined && (
          <>
            <Separator orientation="vertical" size="1" />
            <DropdownMenu.Root>
              <DropdownMenu.Trigger>
                <Button
                  intent="secondary"
                  size="sm"
                  iconEnd="expand_less"
                  data-testid="page-size-trigger"
                  aria-label={perPageLabel(limit)}
                >
                  {limit}
                </Button>
              </DropdownMenu.Trigger>
              <DropdownMenu.Content align="end" sideOffset={4}>
                {LIMITS.map((value) => (
                  <DropdownMenu.Item key={value} onClick={() => onLimitChange(value)}>
                    {perPageLabel(value)}
                  </DropdownMenu.Item>
                ))}
              </DropdownMenu.Content>
            </DropdownMenu.Root>
          </>
        )}
      </Flex>
    </Flex>
  );
}

export interface EntityPaginationProps {
  /** Current page (1-based) */
  page: number;
  /** Items per page */
  limit: number;
  /** Total number of items */
  totalCount: number;
  /** Called when page changes */
  onPageChange: (page: number) => void;
  /** Called when items per page changes (optional) */
  onLimitChange?: (limit: number) => void;
}

/** The pager of a list that knows its total. */
export function EntityPagination({ page, limit, totalCount, onPageChange, onLimitChange }: EntityPaginationProps) {
  const { t } = useTranslation();
  const totalPages = Math.max(1, Math.ceil(totalCount / limit));
  const summary =
    totalCount > 0
      ? t('workspace.pagination.showing', {
          from: (page - 1) * limit + 1,
          to: Math.min(page * limit, totalCount),
          count: totalCount,
        })
      : '';

  return (
    <Pager
      summary={summary}
      previousLabel={t('workspace.pagination.previous')}
      nextLabel={t('workspace.pagination.next')}
      hasPrevious={page > 1}
      hasNext={page < totalPages}
      onPrevious={() => onPageChange(page - 1)}
      onNext={() => onPageChange(page + 1)}
      page={page}
      limit={limit}
      onLimitChange={onLimitChange}
      perPageLabel={(value) => t('common.pagination.perPage', { value })}
    />
  );
}
