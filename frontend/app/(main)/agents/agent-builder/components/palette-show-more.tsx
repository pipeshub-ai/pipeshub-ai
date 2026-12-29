'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/app/components/ui/button';
import type { BuilderCatalogPaging } from '../hooks/use-agent-builder-data';

/**
 * A palette group's "Show more": first the rows read but folded away, then the catalog's next page from the server
 * (R30-LAT-FU-1), then "Show less". Absent when there is nothing more and nothing to fold.
 */
export function PaletteShowMore({
  expanded,
  read,
  visible,
  paging,
  onToggle,
}: {
  expanded: boolean;
  /** Rows the palette has of this group. */
  read: number;
  /** Rows on screen now. */
  visible: number;
  paging?: BuilderCatalogPaging;
  onToggle: (expanded: boolean) => void;
}) {
  const { t } = useTranslation();
  const hasMore = paging?.hasMore === true;
  const hidden = read - visible;
  if (hidden <= 0 && !hasMore && !expanded) return null;
  const fetchNext = hasMore && hidden <= 0;
  // What is not on screen: the catalog's count when the server gives one, else the rows folded away.
  const count = paging?.total != null ? Math.max(paging.total - visible, 0) : fetchNext ? null : hidden;
  const label =
    expanded && !hasMore
      ? t('agentBuilder.showLess')
      : count != null && count > 0
        ? `${t('agentBuilder.showMore')} (${count})`
        : t('agentBuilder.showMore');
  const busy = fetchNext && paging?.loadingMore === true;

  return (
    <Button
      intent="link"
      size="sm"
      type="button"
      icon={expanded && !hasMore ? 'expand_less' : 'expand_more'}
      aria-expanded={expanded}
      loading={busy}
      onClick={() => {
        if (fetchNext) {
          onToggle(true);
          void paging?.more();
        } else {
          onToggle(!expanded);
        }
      }}
      style={{ alignSelf: 'flex-start', margin: 'var(--space-1) var(--space-2)' }}
    >
      {label}
    </Button>
  );
}
