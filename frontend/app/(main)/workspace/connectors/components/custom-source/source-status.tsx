'use client';

import React from 'react';
import { useRouter } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { Box, Button, Callout, Flex, Grid, Text } from '@radix-ui/themes';
import { SettingsSection } from '@/app/(main)/workspace/components/settings-section';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { LoadingButton } from '@/app/components/ui/loading-button';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { formatDateTime } from '@/lib/utils/formatters';
import type { IndexingProgress } from '../../utils/connector-progress';
import { CustomSourceApi } from './api';
import { BEING_INDEXED, NOT_INDEXED, recordsHref } from '../../utils/records-link';
import type { IndexingStatus } from '@/app/(main)/knowledge-base/types';
import { Stat } from '../instance-panel/connector-overview';
import { ReadFailed } from './shared';
import { useSourceProgress } from './source-info';
import { usePaged } from './use-paged';

export const STATUS_POLL_MS = 15_000;
/** An estimate longer than this counts as falling behind. */
export const BEHIND_AFTER_SECONDS = 60 * 60;

export function isFallingBehind(indexing: IndexingProgress | undefined): boolean {
  // Paused is not slow: the card says so instead.
  if (!indexing || indexing.waiting <= 0 || indexing.onHold) return false;
  if (indexing.etaSeconds !== null && indexing.etaSeconds > BEHIND_AFTER_SECONDS) return true;
  return indexing.inProgress === 0 && indexing.perMinute === 0;
}

export function SourceStatus({ sourceId }: { sourceId: string }) {
  const { t } = useTranslation();
  const router = useRouter();
  // By connector id, so a record under no container is counted too; the stats answer walks containers only.
  const progress = useSourceProgress(sourceId, STATUS_POLL_MS);
  const counts = progress.data?.recordCounts;
  const figures = counts
    ? [
        ['items', counts.total],
        ['indexed', counts.indexed, ['COMPLETED']],
        ['waiting', counts.indexing, BEING_INDEXED],
        ['failed', counts.failed, ['FAILED']],
      ] as [string, number, IndexingStatus[]?][]
    : null;
  // Skipped, unsupported, empty, password-protected and switched-off records are in no figure above.
  const rest = figures ? figures[0][1] - figures.slice(1).reduce((sum, [, n]) => sum + n, 0) : 0;
  if (figures && rest > 0) figures.push(['notIndexed', rest, NOT_INDEXED]);
  const indexing = progress.data?.indexing;
  const backlog = indexing ? indexing.waiting + indexing.inProgress : 0;

  return (
    <SettingsSection title={t('workspace.customSources.status.title')}>
      {progress.error && !progress.data ? (
        <ReadFailed error={progress.error} onRetry={() => void progress.mutate()} />
      ) : !progress.data ? (
        <ListSkeleton variant="two-line" count={1} />
      ) : !figures ? null : (
        <Flex direction="column" gap="4">
          <Grid columns={{ initial: '2', sm: '4' }} gap="3">
            {figures.map(([name, value, statuses]) => (
              <Box key={name} data-testid={`custom-source-count-${name}`}>
                <Stat
                  label={t(`workspace.customSources.status.${name}`)}
                  value={value}
                  valueColor={name === 'failed' && value > 0 ? 'var(--red-11)' : undefined}
                  onClick={() => router.push(recordsHref(sourceId, statuses, value))}
                />
              </Box>
            ))}
          </Grid>
          {counts?.total === 0 ? (
            <Text size="2" role="status" style={{ color: 'var(--gray-11)' }}>
              {t('workspace.customSources.status.nothingYet')}
            </Text>
          ) : null}
          {indexing?.onHold && backlog > 0 ? (
            <Callout.Root color="gray" size="1" role="status">
              <Callout.Icon>
                <MaterialIcon name="pause_circle" size={16} />
              </Callout.Icon>
              <Callout.Text>{t('workspace.connectors.progress.indexing.onHold', { n: backlog })}</Callout.Text>
            </Callout.Root>
          ) : null}
          {isFallingBehind(indexing) ? (
            <Callout.Root color="amber" size="1" role="status">
              <Callout.Icon>
                <MaterialIcon name="schedule" size={16} />
              </Callout.Icon>
              <Callout.Text>
                {t('workspace.customSources.status.behind', { count: indexing?.waiting ?? 0 })}
              </Callout.Text>
            </Callout.Root>
          ) : null}
        </Flex>
      )}
    </SettingsSection>
  );
}

export function ProblemsSection({ sourceId }: { sourceId: string }) {
  const { t } = useTranslation();
  const list = usePaged('problems', sourceId, (cursor) => CustomSourceApi.problems(sourceId, cursor));
  return (
    <SettingsSection
      title={t('workspace.customSources.problems.title')}
      description={t('workspace.customSources.problems.description')}
      rightAction={
        <Button size="1" variant="soft" color="gray" className="touch-hit" disabled={list.busy} onClick={list.reload}>
          {t('action.refresh')}
        </Button>
      }
    >
      {list.error && (!list.items || (list.items.length === 0 && !list.hasMore)) ? (
        <ReadFailed error={list.error} onRetry={list.reload} />
      ) : !list.items ? (
        <ListSkeleton variant="two-line" count={2} />
      ) : list.items.length === 0 && !list.hasMore ? (
        <Text size="2" style={{ color: 'var(--gray-11)' }}>
          {t('workspace.customSources.problems.none')}
        </Text>
      ) : (
        <Flex direction="column" gap="3" align="start">
          {list.items.map((problem) => (
            <Flex direction="column" gap="1" key={`${problem.entity}:${problem.id}:${problem.code}`} style={{ minWidth: 0 }}>
              <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere' }}>
                {problem.id}
              </Text>
              <Text size="2" style={{ color: 'var(--gray-11)', overflowWrap: 'anywhere' }}>
                {problem.message}
              </Text>
              <Text size="1" style={{ color: 'var(--gray-11)' }}>
                {formatDateTime(problem.at)}
              </Text>
            </Flex>
          ))}
          {list.hasMore ? (
            <LoadingButton size="1" variant="soft" color="gray" className="touch-hit" loading={list.busy} onClick={list.more}>
              {t('workspace.customSources.showMore')}
            </LoadingButton>
          ) : null}
          {list.error ? (
            <Text size="2" role="alert" style={{ color: 'var(--red-11)' }}>
              {t('workspace.customSources.moreFailed')}
            </Text>
          ) : null}
        </Flex>
      )}
    </SettingsSection>
  );
}
