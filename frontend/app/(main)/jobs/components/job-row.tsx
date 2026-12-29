'use client';

import { useState } from 'react';
import { Flex, Text } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { IconButton } from '@/app/components/ui/icon-button';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { Link } from '@/lib/navigation';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { toast } from '@/lib/store/toast-store';
import { toastApiFailure } from '@/lib/api/error-toast';
import { JobsApi } from '@/lib/harness-jobs/jobs-api';
import { isLive, type JobStatus } from '@/lib/harness-jobs/job-status';
import { rowMeta, type JobRow } from '@/lib/harness-jobs/jobs-list';
import { refreshJobLists } from '@/lib/harness-jobs/swr-keys';
import { chatAtHref } from '../url-params';

const STATUS_MARK: Record<JobStatus, { icon: string; color: string }> = {
  upNext: { icon: 'schedule', color: 'var(--text-secondary)' },
  working: { icon: 'progress_activity', color: 'var(--accent-11)' },
  needsYou: { icon: 'pan_tool', color: 'var(--amber-11)' },
  done: { icon: 'check_circle', color: 'var(--accent-11)' },
  couldntFinish: { icon: 'error', color: 'var(--red-11)' },
  stopped: { icon: 'stop_circle', color: 'var(--text-secondary)' },
};

/** What a row says on its right: how a stopped job stopped, else the adapter's clock or word. */
export function jobRowWords(row: JobRow, now: number, t: (key: string, vars?: Record<string, unknown>) => string): string {
  if (row.status === 'stopped') return row.stoppedBy ?? t('jobsPage.stoppedByYou');
  return rowMeta(row, now, t);
}

/**
 * One job on the Jobs page: its title, its chat and agent, where it stands, Open (its chat with its panel, D5) and,
 * while it can still be stopped, Stop (one click, D11). The caller's own jobs only, so Stop is theirs to press.
 */
export function JobRowItem({ row, now }: { row: JobRow; now: number }) {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [stopping, setStopping] = useState(false);
  const mark = STATUS_MARK[row.status];
  const meta = [row.chatTitle, row.agent].filter(Boolean).join(' · ');
  const href = chatAtHref({ conversationId: row.sessionId, agentKey: row.agentKey, jobRunId: row.runId });

  const stop = async () => {
    setStopping(true);
    try {
      const stopped = await JobsApi.stop({ sessionId: row.sessionId, ...(row.agentKey ? { agentId: row.agentKey } : {}) }, row.runId);
      if (!stopped) toast.info(t('jobsPage.stopGone'));
    } catch (error) {
      toastApiFailure(error, t('jobsPage.stopFailed'));
    } finally {
      setStopping(false);
      refreshJobLists();
    }
  };

  return (
    <Card
      padding="none"
      role="listitem"
      data-testid="job-row"
      data-status={row.status}
      data-run-id={row.runId}
      style={{ minHeight: 44, padding: 'var(--space-2) var(--space-3)', borderColor: row.status === 'needsYou' ? 'var(--amber-6)' : undefined }}
    >
      <Flex
        direction={isMobile ? 'column' : 'row'}
        align={isMobile ? 'stretch' : 'center'}
        gap={isMobile ? '2' : '3'}
      >
        <Flex align="center" gap="3" style={{ flex: 1, minWidth: 0 }}>
          <MaterialIcon name={mark.icon} size={18} color={mark.color} />
          <Flex direction="column" style={{ minWidth: 0, flex: 1 }}>
            <Text size="2" weight="medium" truncate title={row.title} style={{ color: 'var(--text-primary)' }}>
              {row.title}
            </Text>
            {meta && (
              <Text size="1" truncate style={{ color: 'var(--text-secondary)' }}>
                {meta}
              </Text>
            )}
          </Flex>
          <Text size="1" style={{ color: 'var(--text-secondary)', flexShrink: 0, whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' }}>
            {jobRowWords(row, now, t)}
          </Text>
        </Flex>
        <Flex align="center" justify={isMobile ? 'between' : 'end'} gap="2" style={{ flexShrink: 0 }}>
          <Button intent="secondary" size="sm" asChild>
            <Link href={href} aria-label={t('jobsPage.openAria', { title: row.title })}>
              {t('jobsPage.open')}
            </Link>
          </Button>
          {isLive(row.status) &&
            (isMobile ? (
              <IconButton
                intent="dangerQuiet"
                icon="stop"
                aria-label={t('jobsPage.stopAria', { title: row.title })}
                loading={stopping}
                onClick={() => void stop()}
              />
            ) : (
              <Button
                intent="dangerQuiet"
                size="sm"
                icon="stop"
                aria-label={t('jobsPage.stopAria', { title: row.title })}
                loading={stopping}
                onClick={() => void stop()}
              >
                {t('jobsPage.stop')}
              </Button>
            ))}
        </Flex>
      </Flex>
    </Card>
  );
}
