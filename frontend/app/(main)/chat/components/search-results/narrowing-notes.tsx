'use client';

import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text, Tooltip } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import type { SearchResultItem } from '@/chat/types';
import { getConnectorConfig } from '../message-area/response-tabs/citations/utils';
import { hiddenForNoPerson, type ResultNarrowing } from './narrowing';

/**
 * Says how many results a people filter hides only because their source records nobody, in words (never colour
 * alone), and names those sources in a tooltip. Nothing when no such result is hidden.
 */
export function HiddenForNoPersonNote({
  results,
  narrowing,
  noun = 'results',
}: {
  results: SearchResultItem[];
  narrowing: ResultNarrowing;
  /** What the list holds, so the note counts "sources" on an answer's Sources tab. */
  noun?: 'results' | 'sources';
}) {
  const { t } = useTranslation();
  const hidden = useMemo(() => hiddenForNoPerson(results, narrowing), [results, narrowing]);
  if (hidden.length === 0) return null;
  const sources = [...new Set(hidden.map((r) => getConnectorConfig(r.metadata.connector, undefined).label))];
  const scope = noun === 'sources' ? 'search.sources' : 'search.filters';
  const which =
    narrowing.authorIds.length && narrowing.modifierIds.length
      ? 'hiddenNoPerson'
      : narrowing.authorIds.length
        ? 'hiddenNoAuthor'
        : 'hiddenNoModifier';
  const key = `${scope}.${which}`;
  return (
    <Tooltip content={t('search.filters.hiddenTip', { sources: sources.join(', ') })}>
      <Flex align="center" gap="1" tabIndex={0} data-testid="hidden-no-person" style={{ cursor: 'default' }}>
        <MaterialIcon name="info" size={14} color="var(--text-secondary)" />
        <Text size="1" style={{ color: 'var(--text-secondary)' }}>
          {t(key, { count: hidden.length })}
        </Text>
      </Flex>
    </Tooltip>
  );
}
