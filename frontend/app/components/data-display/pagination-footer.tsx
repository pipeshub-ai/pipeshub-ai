'use client';

import { DropdownMenu, Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { useTranslation } from 'react-i18next';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { cappedFloor } from './capped-count';

export interface PaginationState {
  page: number;
  limit: number;
  totalCount: number;
  totalPages: number;
  /** Real visible range, when the source reports one (cursor paging); derived from page otherwise. */
  startIndex?: number;
  endIndex?: number;
  /** Authoritative flags for sources whose page number is only an estimate. */
  hasPrev?: boolean;
  hasNext?: boolean;
  /** `totalCount` may not be exact (usually lower): the total and the page count read as "at least". */
  totalCapped?: boolean;
}

export function PaginationFooter({
  pagination,
  onPageChange,
  onLimitChange,
}: {
  pagination: PaginationState;
  onPageChange: (page: number) => void;
  /** When set, a per-page selector is shown (hidden on phones to save room). */
  onLimitChange?: (limit: number) => void;
}) {
  const { t, i18n } = useTranslation();
  const isMobile = useIsMobile();
  const { page, limit, totalCount, totalPages } = pagination;
  const start = pagination.startIndex ?? (totalCount === 0 ? 0 : (page - 1) * limit + 1);
  const end = pagination.endIndex ?? Math.min(page * limit, totalCount);
  const hasPrev = pagination.hasPrev ?? page > 1;
  const hasNext = pagination.hasNext ?? page < totalPages;
  const { format } = new Intl.NumberFormat(i18n.language);
  // A capped total moves between calls: show a stable floor, never below what the page already shows.
  const shownTotal = format(pagination.totalCapped ? Math.max(cappedFloor(totalCount), end) : totalCount);

  return (
    <Flex
      justify="between"
      align="center"
      wrap="wrap"
      gap="3"
      style={{
        // 16px around the count text on every side (12px + the 24px controls' centring)
        padding: 'var(--space-3) var(--space-4)',
        borderTop: '1px solid var(--border-subtle)',
        background: 'var(--surface-subtle)',
        flexShrink: 0,
      }}
    >
      <Text size="1" style={{ color: 'var(--text-secondary)' }}>
        {t(pagination.totalCapped ? 'common.pagination.showingAtLeast' : 'common.pagination.showing', { start: format(start), end: format(end), total: shownTotal })}
      </Text>
      <Flex gap="2" align="center">
        <Button intent="quiet" size="sm" icon="chevron_left" disabled={!hasPrev} onClick={() => onPageChange(page - 1)}>
          {t('common.previous')}
        </Button>
        <Text size="1" weight="medium" style={{ minWidth: 48, textAlign: 'center', color: 'var(--text-secondary)' }}>
          {pagination.totalCapped
            ? t('common.pagination.pageOfAtLeast', { page: format(page), total: format(Math.max(totalPages, page, 1)) })
            : t('common.pagination.pageOf', { page: format(page), total: format(Math.max(totalPages, 1)) })}
        </Text>
        <Button
          intent="quiet"
          size="sm"
          iconEnd="chevron_right"
          disabled={!hasNext}
          onClick={() => onPageChange(page + 1)}
        >
          {t('common.next')}
        </Button>
        {onLimitChange && !isMobile && (
          <DropdownMenu.Root>
            <DropdownMenu.Trigger>
              <Button intent="secondary" size="sm" iconEnd="expand_less" style={{ marginLeft: 'var(--space-2)' }}>
                {limit}
              </Button>
            </DropdownMenu.Trigger>
            <DropdownMenu.Content align="end" sideOffset={4}>
              {[10, 25, 50, 100].map((value) => (
                <DropdownMenu.Item key={value} onClick={() => onLimitChange(value)}>
                  {t('common.pagination.perPage', { value })}
                </DropdownMenu.Item>
              ))}
            </DropdownMenu.Content>
          </DropdownMenu.Root>
        )}
      </Flex>
    </Flex>
  );
}
