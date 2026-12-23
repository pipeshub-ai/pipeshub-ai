'use client';

import React from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Text } from '@radix-ui/themes';
import type { LastSyncSummary } from '../../types';

/** Counts worth a line, in the order they are shown; zero and missing counts are left out. */
const COUNT_KEYS = [
  'pagesSaved',
  'failed',
  'robotsSkipped',
  'noindexSkipped',
  'skippedMaxPages',
  'pruned',
  'sitemapUrls',
] as const satisfies readonly (keyof LastSyncSummary)[];

export type LastRunLine = { key: string; count?: number };

export function lastRunLines(summary: LastSyncSummary | null | undefined): LastRunLine[] {
  if (!summary) return [];
  const lines: LastRunLine[] = [];
  if (summary.stopReason) lines.push({ key: `stopReason.${summary.stopReason}` });
  if (summary.resumed) lines.push({ key: 'resumed' });
  for (const key of COUNT_KEYS) {
    const count = summary[key];
    if (typeof count === 'number' && count > 0) lines.push({ key, count });
  }
  return lines;
}

/** Why the last sync stopped and what it left out. Its time and outcome are on the connector card. */
export function LastRunSummary({ summary }: { summary: LastSyncSummary | null | undefined }) {
  const { t } = useTranslation();
  const lines = lastRunLines(summary);
  if (lines.length === 0) return null;
  return (
    <Flex direction="column" gap="1">
      <Text size="3" weight="medium" style={{ color: 'var(--gray-12)' }}>
        {t('workspace.connectors.overview.lastRun.title')}
      </Text>
      {lines.map((line) => (
        <Text key={line.key} size="2" style={{ color: 'var(--gray-11)' }}>
          {t(`workspace.connectors.overview.lastRun.${line.key}`, { count: line.count })}
        </Text>
      ))}
    </Flex>
  );
}
