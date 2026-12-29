'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Pager } from './entity-pagination';

export interface CursorPaginationProps {
  /** 1-based position of the first row on this page */
  from: number;
  /** Rows on this page */
  count: number;
  hasNewer: boolean;
  hasOlder: boolean;
  onNewer: () => void;
  onOlder: () => void;
  limit?: number;
  onLimitChange?: (limit: number) => void;
}

/** The pager of a list paged by a cursor, which has no cheap total: "Showing 1–25" and Newer / Older. */
export function CursorPagination({
  from,
  count,
  hasNewer,
  hasOlder,
  onNewer,
  onOlder,
  limit,
  onLimitChange,
}: CursorPaginationProps) {
  const { t } = useTranslation();

  return (
    <Pager
      summary={count === 0 ? '' : t('workspace.pagination.showingRange', { from, to: from + count - 1 })}
      previousLabel={t('workspace.pagination.newer')}
      nextLabel={t('workspace.pagination.older')}
      hasPrevious={hasNewer}
      hasNext={hasOlder}
      onPrevious={onNewer}
      onNext={onOlder}
      limit={limit}
      onLimitChange={onLimitChange}
      perPageLabel={(value) => t('workspace.pagination.perPage', { count: value })}
    />
  );
}
