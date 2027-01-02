'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import Link from 'next/link';
import { Button, Flex, IconButton, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { PageMessage } from '@/app/(main)/dashboards/components/page-message';
import { Page, PageHeader } from '@/app/(main)/dashboards/components/page-header';
import { Why, whyOnlyForMaker } from '@/app/(main)/dashboards/components/report-dialog';
import { TileGrid } from '@/app/(main)/dashboards/components/tile-grid';
import { usePrinting } from '@/app/(main)/dashboards/use-printing';
import { CardGridSkeleton } from '@/app/components/data-display/page-skeletons';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { onSessionEnd } from '@/lib/api/session-cache';
import { formatDate } from '@/lib/utils/formatters';
import { ArtifactsApi } from '../api';
import { drawn, madeWhen, type DashboardReport } from './report';
import '@/app/(main)/dashboards/print.css';

type Opening =
  | { phase: 'loading' | 'missing' | 'newer' | 'failed' }
  | { phase: 'closed'; own: boolean; by: string | null; at: number | null }
  | { phase: 'open'; report: DashboardReport };

/** What the server said when it gave none. Only its codes are read, never its words. */
function refused(error: unknown): Opening {
  const { statusCode, reasonCode, details } = (error ?? {}) as { statusCode?: number; reasonCode?: string; details?: Record<string, unknown> };
  if (reasonCode === 'report_closed') {
    return {
      phase: 'closed',
      own: details?.own === true,
      by: typeof details?.sharedBy === 'string' ? details.sharedBy : null,
      at: typeof details?.sharedAt === 'number' ? details.sharedAt : null,
    };
  }
  if (reasonCode === 'newer_version') return { phase: 'newer' };
  return { phase: statusCode === 404 || statusCode === 400 ? 'missing' : 'failed' };
}

/** A report, held here only: gone when the page is left, at sign-out, and as soon as the server says that it may not be opened. */
function useReport(id: string) {
  const [opening, setOpening] = useState<Opening>({ phase: 'loading' });
  const aborter = useRef<AbortController | null>(null);

  const load = useCallback(async (keep: boolean) => {
    aborter.current?.abort();
    const mine = new AbortController();
    aborter.current = mine;
    if (!keep) setOpening({ phase: 'loading' });
    try {
      const report = await ArtifactsApi.report(id, mine.signal);
      if (!mine.signal.aborted) setOpening({ phase: 'open', report });
    } catch (error) {
      if (mine.signal.aborted) return;
      const next = refused(error);
      // Asked again for its names only: what is shown stays when that did not work, and goes when it was refused.
      setOpening((shown) => (keep && next.phase === 'failed' ? shown : next));
    }
  }, [id]);

  useEffect(() => {
    void load(false);
    const stop = onSessionEnd(() => {
      aborter.current?.abort();
      setOpening({ phase: 'loading' });
    });
    return () => {
      stop();
      aborter.current?.abort();
    };
  }, [load]);

  return { opening, load };
}

function Line({ children }: { children: string }) {
  return <Text as="p" size="1" style={{ color: 'var(--text-secondary)', margin: 0 }}>{children}</Text>;
}

function OpenReport({ report, onNamesAgain }: { report: DashboardReport; onNamesAgain: () => void }) {
  const { t } = useTranslation();
  // The words of a report are the same on paper, but for the rows that it does not hold.
  const printing = usePrinting();
  const { tiles, states } = useMemo(() => drawn(report, t), [report, t]);
  const { when, zone } = madeWhen(report);
  const why = report.own ? whyOnlyForMaker(report.onlyForMaker, (id) => tiles.find((tile) => tile.id === id)?.title, t) : [];
  return (
    <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: 'var(--space-3) var(--space-4) var(--space-6)' }}>
      <Flex direction="column" gap="1" mb="3">
        <Text as="p" size="2" style={{ color: 'var(--text-primary)', margin: 0 }}>{t('dashboards.report.asOf', { when, zone })}</Text>
        <Line>{report.own ? t('dashboards.report.forYou') : t('dashboards.report.forMaker')}</Line>
        {why.length > 0 ? (
          <>
            <Line>{t('dashboards.report.onlyYou')}</Line>
            <Why lines={why} />
          </>
        ) : null}
        {report.namesUnread ? (
          <Flex align="center" gap="2" wrap="wrap">
            <MaterialIcon name="warning" size={16} color="var(--amber-11)" />
            <Text size="1" style={{ color: 'var(--text-primary)' }}>{t('dashboards.report.namesUnread')}</Text>
            <Button size="1" variant="soft" color="gray" className="touch-size" onClick={onNamesAgain}>{t('action.tryAgain')}</Button>
          </Flex>
        ) : null}
      </Flex>
      <TileGrid tiles={tiles} descriptions={[]} state={{ tiles: states, fixedTimezone: zone }} explained kept onPaper={printing} onRetry={() => {}} onShowMore={() => {}} />
    </div>
  );
}

export function ReportView({ id }: { id: string }) {
  const { t } = useTranslation();
  const { opening, load } = useReport(id);
  const back = (
    <IconButton asChild variant="ghost" color="gray" size="1" className="touch-size" style={{ margin: 0 }}>
      <Link href="/artifacts/" aria-label={t('nav.allArtifacts')}><MaterialIcon name="arrow_back" size={18} /></Link>
    </IconButton>
  );

  if (opening.phase === 'open') {
    return (
      <Page>
        <PageHeader title={opening.report.title} before={back}>
          <Button variant="soft" color="gray" size="1" className="touch-size" onClick={() => window.print()}>
            <MaterialIcon name="print" size={14} />
            {t('dashboards.report.print')}
          </Button>
        </PageHeader>
        <OpenReport report={opening.report} onNamesAgain={() => void load(true)} />
      </Page>
    );
  }

  let body;
  if (opening.phase === 'loading') body = <CardGridSkeleton />;
  else if (opening.phase === 'missing') body = <PageMessage icon="search_off" title={t('dashboards.report.missing')} />;
  else if (opening.phase === 'newer') body = <PageMessage icon="info" title={t('dashboards.report.newer')} />;
  else if (opening.phase === 'closed') {
    const { own, by, at } = opening;
    const date = at === null ? null : formatDate(at);
    const whose = own ? t('dashboards.report.closedOwn')
      : by && date ? t('dashboards.report.closedSharedBy', { name: by, date })
        : date ? t('dashboards.report.closedShared', { date }) : null;
    body = (
      <PageMessage
        icon="lock"
        title={t('dashboards.report.closed')}
        description={<>{whose ? <><bdi>{whose}</bdi>{' '}</> : null}{t('dashboards.report.closedWhy')}</>}
      />
    );
  } else {
    body = (
      <PageMessage
        icon="cloud_off"
        title={t('dashboards.report.loadFailed')}
        action={<Button variant="soft" color="gray" onClick={() => void load(false)}>{t('action.tryAgain')}</Button>}
      />
    );
  }
  return (
    <Page>
      <PageHeader title={t('dashboards.report.title')} before={back} />
      {body}
    </Page>
  );
}
