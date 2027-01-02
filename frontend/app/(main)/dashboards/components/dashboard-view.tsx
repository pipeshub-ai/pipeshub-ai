'use client';

import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import { Box, Button, Flex, IconButton, Select, Text, VisuallyHidden } from '@radix-ui/themes';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { buildChatHref } from '@/app/(main)/chat/build-chat-url';
import { useNow } from '@/app/(main)/jobs/use-now';
import { CardGridSkeleton } from '@/app/components/data-display/page-skeletons';
import { PinButton, usePinAction, usePinnedItems } from '@/app/components/pins';
import { ShareSidebar } from '@/app/components/share';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ItemActionMenu } from '@/knowledge-base/components/item-action-menu';
import { formatDateTime, formatRelativeTime } from '@/lib/utils/formatters';
import { canChange } from '../edit';
import { formatNumber } from '../format';
import type { RefresherState, Tiles } from '../refresh';
import { createDashboardShareAdapter } from '../share-adapter';
import { sharedBy } from '../sharing-words';
import type { Dashboard, OwnDashboard, SharingState } from '../types';
import { useOpenDashboard } from '../use-open-dashboard';
import { BusyLine } from './busy-line';
import { CopyButton } from './copy-button';
import { usePrint, usePrinting } from '../use-printing';
import { DeleteDialog, type ToDelete } from './delete-dialog';
import { EditDashboard } from './edit-dashboard';
import { HeaderButton, Page, PageHeader } from './page-header';
import { PageMessage } from './page-message';
import { PrintDialog } from './print-dialog';
import { ReportDialog } from './report-dialog';
import { TakeOut } from './take-out';
import { TileGrid } from './tile-grid';
import { VersionHistory } from './version-history';
import '../print.css';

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
function aboutLines(state: RefresherState, t: TFunction, ageOf: (time: number) => string): string[] {
  const lines = state.sources
    .filter((source) => source.name)
    .map((source) => (source.lastSyncedAt
      ? t('dashboards.page.synced', { app: source.name, when: ageOf(source.lastSyncedAt) })
      : t('dashboards.page.syncUnknown', { app: source.name })));
  if (state.moreSources > 0) lines.push(t('dashboards.page.moreSources', { value: formatNumber(state.moreSources) }));
  if (state.fixedTimezone) lines.push(t('dashboards.page.timezone', { zone: state.fixedTimezone }));
  if (state.narrowed) lines.push(t('dashboards.page.narrowed'));
  return lines;
}

/** What the person has to know about who else reads this, or whose it is. */
function SharingLine({ dashboard, sharing }: { dashboard: Dashboard; sharing: SharingState | null }) {
  const { t } = useTranslation();
  let line: string | null = null;
  if (dashboard.relation === 'reader') {
    const { name, since } = dashboard.owner;
    line = `${since && name ? t('dashboards.shared.nowOwnedBy', { name }) : sharedBy(name, t)} · ${t('dashboards.shared.ownNumbers')}`;
  } else if (sharing?.sharingStopped) {
    const { by, at } = sharing.sharingStopped;
    const when = formatRelativeTime(Date.parse(at));
    line = by ? t('dashboards.shared.stoppedBy', { name: by, when }) : t('dashboards.shared.stopped', { when });
  } else if (sharing?.readers?.length) {
    line = `${t('dashboards.list.readers', { value: formatNumber(sharing.readers.length) })} · ${t('dashboards.shared.ownNumbers')}`;
  }
  return line ? <Text as="p" size="1" mb="1" style={{ color: 'var(--text-secondary)', overflowWrap: 'anywhere' }}>{line}</Text> : null;
}

interface OpenDashboardProps {
  dashboard: Dashboard;
  refresher: Tiles;
  /** With who reads it now, which may have changed since it was opened. */
  onEdit: (now: OwnDashboard) => void;
  onReload: () => void;
}

function OpenDashboard({ dashboard, refresher, onEdit, onReload }: OpenDashboardProps) {
  const { t } = useTranslation();
  const router = useRouter();
  const definition = dashboard.definition!;
  const state = useSyncExternalStore(refresher.subscribe, () => refresher.state, () => refresher.state);
  const [interval, setInterval] = useState<number | null>(dashboard.description ? refresher.interval : definition.refreshSeconds);
  const [toDelete, setToDelete] = useState<ToDelete | null>(null);
  const [toReport, setToReport] = useState(false);
  const [spoken, setSpoken] = useState('');
  const [sharing, setSharing] = useState<SharingState | null>(dashboard.relation === 'owner' ? dashboard : null);
  const [isShareOpen, setIsShareOpen] = useState(false);
  const shareAdapter = useMemo(() => {
    if (dashboard.relation !== 'owner') return null;
    const readAgain = () => {
      setIsShareOpen(false);
      onReload();
    };
    return createDashboardShareAdapter(dashboard, t, { onChanged: setSharing, onOutdated: readAgain });
  }, [dashboard, t, onReload]);
  const [isHistoryOpen, setIsHistoryOpen] = useState(false);
  const printing = usePrinting();
  // On paper "2 minutes ago" says nothing.
  const ageOf = printing ? formatDateTime : formatRelativeTime;
  const own = dashboard.relation === 'owner' ? { ...dashboard, ...sharing } : null;
  // Without a description nothing can be counted now, and so nothing kept. A reader's report holds what they can open.
  const report = dashboard.description !== null && { icon: 'summarize', label: t('dashboards.report.save'), onClick: () => setToReport(true) };
  const toPaper = usePrint(refresher);
  const print = { icon: 'print', label: t('dashboards.page.print'), onClick: toPaper.print };
  const asked = useRef(false);
  // The rail asks for the pins too, but a phone does not show it.
  usePinnedItems();
  const pinnable = { kind: 'dashboard' as const, id: dashboard.id, title: definition.title };
  const pin = usePinAction(pinnable);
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

  return (
    <Page>
      <PageHeader title={definition.title} before={<BackToList />}>
        <HeaderButton icon="refresh" label={t('action.refresh')} busy={state.refreshing} onClick={refresh} />
        {shareAdapter && own ? (
          <>
            <HeaderButton icon="person_add" label={t('action.share')} onClick={() => setIsShareOpen(true)} />
            <ItemActionMenu
              triggerLabel={t('dashboards.page.options')}
              actions={[
                // While its tiles cannot be described nobody could see what they change.
                canChange(own) && { icon: 'edit', label: t('action.edit'), onClick: () => onEdit(own) },
                canChange(own) && { icon: 'chat', label: t('dashboards.page.editInChat'), onClick: () => router.push(buildChatHref({ dashboardId: dashboard.id })) },
                { icon: 'history', label: t('dashboards.history.title'), onClick: () => setIsHistoryOpen(true) },
                pin,
                report,
                print,
                { icon: 'delete', label: t('action.delete'), color: 'red', separatorBefore: true, onClick: () => setToDelete({ id: dashboard.id, title: definition.title }) },
              ]}
            />
          </>
        ) : null}
        {dashboard.relation === 'reader' ? (
          <>
            <PinButton item={pinnable} />
            <CopyButton dashboard={dashboard} onOutdated={onReload} />
            <ItemActionMenu triggerLabel={t('dashboards.page.options')} actions={[report, print]} />
          </>
        ) : null}
      </PageHeader>
      <VisuallyHidden role="status">{spoken}</VisuallyHidden>
      <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: 'var(--space-3) var(--space-4) var(--space-6)' }}>
        <SharingLine dashboard={dashboard} sharing={sharing} />
        {dashboard.relation === 'owner' && dashboard.withheld === 'not_visible' ? (
          <TakeOut dashboard={own!} onReload={onReload} />
        ) : null}
        <Flex align="center" gap="2" wrap="wrap" mb="1">
          <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.page.whose')}</Text>
          {state.checkedAt !== null ? (
            <Text size="1" style={{ color: 'var(--text-secondary)' }}>{t('dashboards.page.checked', { when: ageOf(state.checkedAt) })}</Text>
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
          {aboutLines(state, t, ageOf).map((line) => <Text key={line} size="1" style={{ color: 'var(--text-secondary)' }}>{line}</Text>)}
        </Flex>
        {state.busy ? <Box mb="3" data-print="no"><BusyLine /></Box> : null}
        <TileGrid
          tiles={definition.tiles}
          descriptions={dashboard.description?.tiles ?? []}
          state={state}
          onRetry={refresh}
          onShowMore={(id) => refresher.showMore(id)}
          explained={printing}
          onPaper={printing}
        />
      </div>
      <ReportDialog open={toReport} dashboard={{ id: dashboard.id, version: dashboard.version, definition }} onClose={() => setToReport(false)} />
      {own ? <VersionHistory dashboard={own} open={isHistoryOpen} onOpenChange={setIsHistoryOpen} onReload={onReload} /> : null}
      <PrintDialog printing={toPaper} tiles={state.tiles} />
      <DeleteDialog dashboard={toDelete} onClose={() => setToDelete(null)} onDeleted={(id) => { if (isAt(id)) router.replace('/dashboards/'); }} />
      {shareAdapter ? <ShareSidebar open={isShareOpen} onOpenChange={setIsShareOpen} adapter={shareAdapter} /> : null}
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
  const [edited, setEdited] = useState<OwnDashboard | null>(null);
  const [isEditing, setIsEditing] = useState(false);
  const { phase } = opening;
  // What was typed goes with everything else when the session or the access ends. A dashboard that could not be read again
  // takes nothing away from whoever is changing it.
  const editing = isEditing && edited && (phase === 'open' || phase === 'failed') ? edited : null;
  useEffect(() => {
    if (phase !== 'loading' && phase !== 'denied') return;
    setEdited(null);
    setIsEditing(false);
  }, [phase]);

  if (editing) {
    const now = opening.phase === 'open' && opening.dashboard.relation === 'owner' ? opening.dashboard : null;
    return (
      <EditDashboard
        dashboard={editing}
        // Not when it only could not be read again: then the server decides at the save.
        outdated={phase === 'open' && (now?.version !== editing.version || now.shareRevision > editing.shareRevision)}
        onClose={() => setIsEditing(false)}
        onReload={reopen}
      />
    );
  }

  if (opening.phase === 'open' && opening.refresher) {
    // Who reads it may have been changed on this page since it was opened.
    const dashboard = edited?.version === opening.dashboard.version && edited.shareRevision > (opening.dashboard as OwnDashboard).shareRevision ? edited : opening.dashboard;
    return (
      <OpenDashboard
        key={`${dashboard.id} ${dashboard.version}`}
        dashboard={dashboard}
        refresher={opening.refresher}
        onEdit={(now) => {
          setEdited(now);
          setIsEditing(true);
        }}
        onReload={reopen}
      />
    );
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
