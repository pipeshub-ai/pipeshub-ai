'use client';

import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { Box, Button, Flex, Grid, IconButton, Select, Text, VisuallyHidden } from '@radix-ui/themes';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { useNow } from '@/app/(main)/jobs/use-now';
import { CardGridSkeleton } from '@/app/components/data-display/page-skeletons';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ItemActionMenu } from '@/knowledge-base/components/item-action-menu';
import { formatRelativeTime } from '@/lib/utils/formatters';
import { formatNumber } from '../format';
import type { RefresherState, Tiles } from '../refresh';
import type { Dashboard, TileWidth } from '../types';
import { useOpenDashboard } from '../use-open-dashboard';
import { DeleteDialog, type ToDelete } from './delete-dialog';
import { Page, PageHeader } from './page-header';
import { PageMessage } from './page-message';
import { Tile } from './tile';

/** Of six columns; on a phone every tile takes the whole width. */
const SPANS: Record<TileWidth, string> = { third: 'span 2', half: 'span 3', full: '1 / -1' };
const INTERVALS = [300, 900, 1800, 3600];
const OFF = 'off';

function BackToList() {
  const { t } = useTranslation();
  return (
    <IconButton asChild variant="ghost" color="gray" size="1" className="touch-size" style={{ margin: 0 }}>
      <Link href="/dashboards/" aria-label={t('dashboards.page.back')}><MaterialIcon name="arrow_back" size={18} /></Link>
    </IconButton>
  );
}

/** How old the numbers are and what narrows them. */
function aboutLines(state: RefresherState, t: TFunction): string[] {
  const lines = state.sources
    .filter((source) => source.name)
    .map((source) => (source.lastSyncedAt
      ? t('dashboards.page.synced', { app: source.name, when: formatRelativeTime(source.lastSyncedAt) })
      : t('dashboards.page.syncUnknown', { app: source.name })));
  if (state.moreSources > 0) lines.push(t('dashboards.page.moreSources', { value: formatNumber(state.moreSources) }));
  if (state.fixedTimezone) lines.push(t('dashboards.page.timezone', { zone: state.fixedTimezone }));
  if (state.narrowed) lines.push(t('dashboards.page.narrowed'));
  return lines;
}

function OpenDashboard({ dashboard, refresher }: { dashboard: Dashboard; refresher: Tiles }) {
  const { t } = useTranslation();
  const router = useRouter();
  const definition = dashboard.definition!;
  const state = useSyncExternalStore(refresher.subscribe, () => refresher.state, () => refresher.state);
  const [interval, setInterval] = useState<number | null>(definition.refreshSeconds);
  const [toDelete, setToDelete] = useState<ToDelete | null>(null);
  const [spoken, setSpoken] = useState('');
  const asked = useRef(false);
  // The ages on the page grow while nothing else changes.
  useNow(true, 30_000);

  const refresh = () => {
    asked.current = true;
    setSpoken('');
    refresher.refresh(true);
  };
  // One announcement for a refresh the person asked for, none for an automatic one.
  useEffect(() => {
    if (state.refreshing || !asked.current) return;
    asked.current = false;
    const partly = [...state.tiles.values()].some((tile) => tile.failure !== null);
    setSpoken(partly ? t('dashboards.page.refreshedPartly') : t('dashboards.page.refreshed'));
  }, [state.refreshing, state.tiles, t]);

  const intervals = [...new Set([...(interval ? [interval] : []), ...(definition.refreshSeconds ? [definition.refreshSeconds] : []), ...INTERVALS])].sort((a, b) => a - b);
  const said = new Map(dashboard.description?.tiles.map((d) => [d.tile, d]));

  return (
    <Page>
      <PageHeader title={definition.title} before={<BackToList />}>
        <Button
          variant="soft" color="gray" size="1"
          aria-disabled={state.refreshing || undefined}
          onClick={refresh}
          className="touch-size"
        >
          <MaterialIcon name="refresh" size={14} />
          {t('action.refresh')}
        </Button>
        <ItemActionMenu
          triggerLabel={t('dashboards.page.options')}
          actions={[{ icon: 'delete', label: t('action.delete'), color: 'red', onClick: () => setToDelete({ id: dashboard.id, title: definition.title }) }]}
        />
      </PageHeader>
      <VisuallyHidden role="status">{spoken}</VisuallyHidden>
      <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: 'var(--space-3) var(--space-4) var(--space-6)' }}>
        <Flex align="center" gap="2" wrap="wrap" mb="1">
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.page.whose')}</Text>
          {state.checkedAt !== null ? (
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.page.checked', { when: formatRelativeTime(state.checkedAt) })}</Text>
          ) : null}
          {dashboard.description ? (
            <Select.Root
              size="1"
              value={interval === null ? OFF : String(interval)}
              onValueChange={(value) => {
                const seconds = value === OFF ? null : Number(value);
                setInterval(seconds);
                refresher.setInterval(seconds);
              }}
            >
              <Select.Trigger variant="ghost" color="gray" aria-label={t('dashboards.page.auto')} className="touch-size" style={{ margin: 0 }} />
              <Select.Content>
                <Select.Item value={OFF}>{t('dashboards.page.off')}</Select.Item>
                {intervals.map((seconds) => (
                  <Select.Item key={seconds} value={String(seconds)}>{t('dashboards.page.every', { value: formatNumber(seconds / 60) })}</Select.Item>
                ))}
              </Select.Content>
            </Select.Root>
          ) : null}
        </Flex>
        <Flex gap="3" wrap="wrap" mb="3">
          {aboutLines(state, t).map((line) => <Text key={line} size="1" style={{ color: 'var(--text-secondary)' }}>{line}</Text>)}
        </Flex>
        <Grid columns={{ initial: '1', md: '6' }} gap="3">
          {definition.tiles.map((tile) => (
            <Box key={tile.id} gridColumn={{ initial: '1 / -1', md: SPANS[tile.width ?? 'full'] ?? SPANS.full }} minWidth="0">
              <Tile
                definition={tile}
                description={said.get(tile.id)}
                state={state.tiles.get(tile.id)}
                timezone={state.fixedTimezone ?? undefined}
                onRetry={refresh}
                onShowMore={() => refresher.showMore(tile.id)}
              />
            </Box>
          ))}
        </Grid>
      </div>
      <DeleteDialog dashboard={toDelete} onClose={() => setToDelete(null)} onDeleted={(id) => { if (isAt(id)) router.replace('/dashboards/'); }} />
    </Page>
  );
}

/** Whether the address still is this dashboard's. The page may be closed by then: a refusal comes before the answer to a deletion. */
function isAt(id: string): boolean {
  const { pathname, search } = window.location;
  return pathname.replace(/\/$/, '') === '/dashboards' && new URLSearchParams(search).get('dashboardId') === id;
}

export function DashboardView({ id }: { id: string }) {
  const { t } = useTranslation();
  const { opening, reopen } = useOpenDashboard(id);

  if (opening.phase === 'open' && opening.refresher) {
    return <OpenDashboard key={`${opening.dashboard.id} ${opening.dashboard.version}`} dashboard={opening.dashboard} refresher={opening.refresher} />;
  }
  let body;
  if (opening.phase === 'loading') body = <CardGridSkeleton />;
  else if (opening.phase === 'denied') body = <PageMessage icon="lock" title={t('dashboards.page.denied')} />;
  else if (opening.phase === 'open') body = <PageMessage icon="info" title={t('dashboards.page.newer')} />;
  else {
    body = (
      <PageMessage
        icon="cloud_off"
        title={t('dashboards.page.loadFailed')}
        action={<Button variant="soft" color="gray" onClick={reopen}>{t('action.tryAgain')}</Button>}
      />
    );
  }
  return (
    <Page>
      <PageHeader title={t('dashboards.title')} before={<BackToList />} />
      {body}
    </Page>
  );
}
