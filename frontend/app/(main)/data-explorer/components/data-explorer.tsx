'use client';

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Badge, Box, Button, Callout, Flex, Heading, IconButton, Kbd, SegmentedControl, Spinner, Tooltip } from '@radix-ui/themes';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { DataExplorerApi } from '../api';
import { ExplorerController, splitId } from '../controller';
import type { EdgeCount, ExplorerSession, ExplorerStatus, SearchFilter, SessionReason, ViewMode } from '../types';
import { CollectionsSidebar } from './collections-sidebar';
import { GraphCanvas, type CanvasApi } from './graph-canvas';
import { Inspector } from './inspector';
import { QueryBar } from './query-bar';
import { RawView } from './raw-view';
import { SessionGate, SessionTimer } from './session-gate';
import { TableView } from './table-view';

type Ended = 'expired' | 'refused' | 'ended' | null;

/** Which side panels are open on a wide screen, remembered in this browser (a per-viewer convenience only). */
const PANELS_KEY = 'pipeshub.dataExplorer.panels';
type Panels = { left: boolean; right: boolean };

function readPanels(): Panels {
  try {
    const v = JSON.parse(window.localStorage.getItem(PANELS_KEY) ?? 'null') as Partial<Panels> | null;
    return { left: v?.left !== false, right: v?.right !== false };
  } catch {
    return { left: true, right: true };
  }
}

function savePanels(p: Panels): void {
  try {
    window.localStorage.setItem(PANELS_KEY, JSON.stringify(p));
  } catch {
    // Storage blocked (private window): the panels just open again next time.
  }
}

/**
 * The explorer: a session first, then the collections on the left, the graph (or its table or raw answer) in the
 * middle and the selected node on the right. The session lives in memory only, so a reload asks for a new one.
 */
export function DataExplorer() {
  const { t } = useTranslation();
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const narrow = useIsBelowDesktop();
  const controller = useMemo(() => new ExplorerController(DataExplorerApi), []);
  const snap = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot);

  const [status, setStatus] = useState<ExplorerStatus | null | undefined>(undefined);
  const [statusFailed, setStatusFailed] = useState(false);
  const [session, setSession] = useState<ExplorerSession | null>(null);
  const [starting, setStarting] = useState(false);
  const [startFailed, setStartFailed] = useState(false);
  const [ended, setEnded] = useState<Ended>(null);
  const [view, setView] = useState<ViewMode>('graph');
  const [collection, setCollection] = useState<string | null>(null);
  const [showSidebar, setShowSidebar] = useState(true);
  const [showInspector, setShowInspector] = useState(true);
  const canvas = useRef<CanvasApi | null>(null);
  const entry = useRef(params.get('node'));

  useEffect(() => {
    let live = true;
    DataExplorerApi.status()
      .then((s) => live && setStatus(s))
      .catch(() => live && setStatusFailed(true));
    return () => { live = false; };
  }, []);

  useEffect(() => {
    // A narrow screen opens panels over the graph on demand; a wide one restores what the person last chose.
    const p = narrow ? { left: false, right: false } : readPanels();
    setShowSidebar(p.left);
    setShowInspector(p.right);
  }, [narrow]);

  const togglePanel = useCallback((side: 'left' | 'right') => {
    const next = { left: side === 'left' ? !showSidebar : showSidebar, right: side === 'right' ? !showInspector : showInspector };
    setShowSidebar(next.left);
    setShowInspector(next.right);
    if (!narrow) savePanels(next);
  }, [narrow, showSidebar, showInspector]);

  // [ and ] fold the collections and the details away for more graph (wide screens; typing in a field is left alone).
  useEffect(() => {
    if (narrow) return undefined;
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (e.ctrlKey || e.metaKey || e.altKey || (target && /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName))) return;
      if (e.key === '[') togglePanel('left');
      else if (e.key === ']') togglePanel('right');
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [narrow, togglePanel]);

  const endSession = useCallback((why: Ended) => {
    controller.setSession(null);
    controller.clear();
    setSession(null);
    setEnded(why);
  }, [controller]);

  useEffect(() => {
    controller.onSessionLost = () => endSession('expired');
    return () => { controller.onSessionLost = null; };
  }, [controller, endSession]);

  const start = async (reason: SessionReason, minutes: number) => {
    setStarting(true);
    setStartFailed(false);
    try {
      const s = await DataExplorerApi.startSession(reason, minutes);
      controller.setSession(s);
      setSession(s);
      setEnded(null);
      await controller.loadSchema();
      const first = entry.current;
      entry.current = null;
      if (first && first.includes('/')) {
        const [c, k] = splitId(first);
        const id = await controller.open(c, k);
        if (id) setTimeout(() => canvas.current?.reveal(id), 300);
      }
    } catch {
      setStartFailed(true);
    } finally {
      setStarting(false);
    }
  };

  // The address names the selected node, so a link to it can be shared with another admin.
  useEffect(() => {
    if (!session) return;
    const next = new URLSearchParams(params.toString());
    if (snap.selected && !snap.selected.startsWith('group:')) next.set('node', snap.selected);
    else next.delete('node');
    const qs = next.toString();
    if (qs !== params.toString()) router.replace(`${pathname}${qs ? `?${qs}` : ''}`, { scroll: false });
  }, [snap.selected, session]);

  const select = useCallback((id: string | null) => {
    void controller.select(id);
    if (id && narrow) setShowInspector(true);
  }, [controller, narrow]);
  const expand = useCallback((id: string) => void controller.expand(id), [controller]);
  const toggle = useCallback((id: string) => void controller.toggle(id), [controller]);
  const selectEdge = useCallback((id: string) => {
    controller.selectEdge(id);
    if (narrow) setShowInspector(true);
  }, [controller, narrow]);
  const hide = useCallback((id: string) => controller.hide([id]), [controller]);
  const expandEdge = useCallback((id: string, c: EdgeCount) => void controller.expandEdge(id, c), [controller]);

  const openCollection = (c: string) => {
    setCollection(c);
    void controller.search(c, undefined, 100).then(() => setTimeout(() => canvas.current?.fit(), 50));
  };
  const runSearch = (c: string, filter?: SearchFilter) => {
    setCollection(c);
    void controller.search(c, filter, filter ? 50 : 100).then((ids) => {
      if (ids.length === 1) {
        void controller.select(ids[0]);
        setTimeout(() => canvas.current?.reveal(ids[0]), 250);
      } else setTimeout(() => canvas.current?.fit(), 50);
    });
  };

  if (status === undefined && !statusFailed) {
    return <Flex align="center" justify="center" style={{ height: '100%' }}><Spinner size="3" /></Flex>;
  }
  if (statusFailed || status === null) {
    return (
      <Flex align="center" justify="center" style={{ height: '100%', padding: 'var(--space-5)' }}>
        <Callout.Root color={status === null ? 'gray' : 'red'}>
          <Callout.Icon><MaterialIcon name="info" size={16} /></Callout.Icon>
          <Callout.Text>{t(status === null ? 'dataExplorer.gate.offBody' : 'dataExplorer.errors.unavailable')}</Callout.Text>
        </Callout.Root>
      </Flex>
    );
  }
  if (!session || !status) {
    return status ? <SessionGate status={status} starting={starting} ended={ended} failed={startFailed} onStart={start} /> : null;
  }

  const group = snap.selected?.startsWith('group:') ? snap.groups[snap.selected] ?? null : null;
  const busy = snap.busy > 0;

  return (
    <Flex direction="column" style={{ height: '100%', minHeight: 0, background: 'var(--color-background)' }}>
      {/* Header */}
      <Flex align="center" justify="between" gap="3" px="4" py="2" wrap="wrap" style={{ borderBottom: '1px solid var(--gray-a4)' }}>
        <Flex align="center" gap="2">
          {narrow ? (
            <IconButton variant="ghost" color="gray" onClick={() => setShowSidebar((v) => !v)} aria-label={t('dataExplorer.sidebar.title')}>
              <MaterialIcon name="menu" size={18} />
            </IconButton>
          ) : null}
          <MaterialIcon name="account_tree" size={20} color="var(--accent-11)" />
          <Heading as="h1" size="4">{t('dataExplorer.title')}</Heading>
          <Badge color="gray" variant="soft">{t('dataExplorer.readOnly')}</Badge>
          <Badge color="amber" variant="soft">{t(`dataExplorer.reasons.${session.reason}`)}</Badge>
        </Flex>
        <Flex align="center" gap="2">
          <SessionTimer expiresAt={session.expiresAt} onExpire={() => endSession('expired')} onEnd={() => endSession('ended')} />
        </Flex>
      </Flex>

      {/* Query */}
      <Flex align="center" gap="3" px="4" py="2" wrap="wrap" style={{ borderBottom: '1px solid var(--gray-a4)' }}>
        <QueryBar schema={snap.schema} collection={collection} busy={busy} compact={narrow} seenFields={snap.seenFields} onCollection={setCollection} onSearch={runSearch} />
        <Flex align="center" gap="2" wrap="wrap">
          {snap.search?.cursor ? (
            <Button size="2" variant="soft" onClick={() => void controller.searchMore()} disabled={busy}>
              <MaterialIcon name="playlist_add" size={16} />{t('dataExplorer.query.loadMore')}
            </Button>
          ) : null}
          <SegmentedControl.Root size="2" value={view} onValueChange={(v) => setView(v as ViewMode)}>
            <SegmentedControl.Item value="graph">{t('dataExplorer.views.graph')}</SegmentedControl.Item>
            <SegmentedControl.Item value="table">{t('dataExplorer.views.table')}</SegmentedControl.Item>
            <SegmentedControl.Item value="raw">{t('dataExplorer.views.raw')}</SegmentedControl.Item>
          </SegmentedControl.Root>
          <IconButton size="2" variant="soft" color="gray" onClick={() => controller.clear()} aria-label={t('dataExplorer.clear')} title={t('dataExplorer.clear')}>
            <MaterialIcon name="delete_sweep" size={18} />
          </IconButton>
        </Flex>
      </Flex>

      {snap.failure || snap.full ? (
        <Box px="4" pt="2">
          <Callout.Root color={snap.full ? 'amber' : snap.failure === 'rateLimited' || snap.failure === 'tooSlow' ? 'amber' : 'red'} size="1" role="alert">
            <Callout.Icon><MaterialIcon name="warning" size={16} /></Callout.Icon>
            <Flex align="center" justify="between" gap="3" style={{ width: '100%' }}>
              <Callout.Text>{snap.full ? t('dataExplorer.errors.full') : t(`dataExplorer.errors.${snap.failure}`)}</Callout.Text>
              <Button size="1" variant="ghost" onClick={() => controller.dismissFailure()}>{t('dataExplorer.dismiss')}</Button>
            </Flex>
          </Callout.Root>
        </Box>
      ) : null}

      {/* Body */}
      <Flex style={{ flex: 1, minHeight: 0, position: 'relative' }}>
        {showSidebar ? (
          <Box style={{
            width: 260, flexShrink: 0, borderRight: '1px solid var(--gray-a4)', background: 'var(--color-panel-solid)',
            ...(narrow ? { position: 'absolute', zIndex: 6, top: 0, bottom: 0, left: 0, boxShadow: 'var(--shadow-5)' } : {}),
          }}>
            <CollectionsSidebar
              schema={snap.schema}
              loading={busy}
              active={collection}
              onOpen={(c) => { openCollection(c); if (narrow) setShowSidebar(false); }}
              onRefresh={() => void controller.loadSchema()}
              onFold={narrow ? undefined : () => togglePanel('left')}
            />
          </Box>
        ) : !narrow ? (
          <Rail side="left" label={t('dataExplorer.panels.showCollections')} onOpen={() => togglePanel('left')} />
        ) : null}

        <Box style={{ flex: 1, minWidth: 0, minHeight: 0 }}>
          {view === 'graph' ? (
            <GraphCanvas
              graph={controller.graph}
              version={snap.version}
              moving={controller.lastAdded}
              movingFrom={controller.lastAnchor}
              selected={snap.selected}
              selectedEdge={snap.selectedEdge}
              onSelectEdge={selectEdge}
              busy={busy}
              counts={snap.counts}
              edgeCounts={snap.detail?.edgeCounts ?? null}
              onSelect={select}
              onExpand={expand}
              onToggle={toggle}
              onExpandEdge={expandEdge}
              onHide={hide}
              onUnsupported={() => setView('table')}
              apiRef={canvas}
            />
          ) : view === 'table' ? (
            <TableView graph={controller.graph} version={snap.version} selected={snap.selected} selectedEdge={snap.selectedEdge}
                       onSelect={(id) => select(id)} onSelectEdge={selectEdge} />
          ) : (
            <RawView value={snap.selected && snap.detail?.node.id === snap.selected ? snap.detail : snap.lastResponse} />
          )}
        </Box>

        {showInspector ? (
          <Box style={{
            width: narrow ? 'min(360px, 100%)' : 340, flexShrink: 0, borderLeft: '1px solid var(--gray-a4)', background: 'var(--color-panel-solid)',
            ...(narrow ? { position: 'absolute', zIndex: 6, top: 0, bottom: 0, right: 0, boxShadow: 'var(--shadow-5)' } : {}),
            display: narrow && !snap.selected && !snap.selectedEdge ? 'none' : undefined,
          }}>
            <Inspector
              edge={controller.edgeInfo(snap.selectedEdge)}
              onSelectNode={(id) => { select(id); canvas.current?.reveal(id); }}
              selected={snap.selected}
              detail={snap.detail}
              group={group}
              pending={Object.values(snap.groups).filter((g) => g.anchor === snap.selected)}
              busy={busy}
              onExpandEdge={(c) => snap.selected && void controller.expandEdge(snap.selected, c)}
              onExpandAll={() => snap.selected && expand(snap.selected)}
              onLoadGroup={(gid) => { const id = gid ?? snap.selected; if (id) void controller.expandGroup(id); }}
              onHide={() => snap.selected && hide(snap.selected)}
              onFocus={() => snap.selected && canvas.current?.reveal(snap.selected)}
              onClose={() => { select(null); if (narrow) setShowInspector(false); }}
              onFold={narrow ? undefined : () => togglePanel('right')}
            />
          </Box>
        ) : !narrow ? (
          <Rail side="right" label={t('dataExplorer.panels.showDetails')} onOpen={() => togglePanel('right')}
                marked={Boolean(snap.selected || snap.selectedEdge)} />
        ) : null}
      </Flex>
    </Flex>
  );
}

/**
 * What is left of a folded panel: a thin strip at the edge that opens it again. The details strip shows a dot while
 * something is selected, so a selection made with the panel folded is not missed.
 */
function Rail({ side, label, marked, onOpen }: { side: 'left' | 'right'; label: string; marked?: boolean; onOpen: () => void }) {
  return (
    <Flex direction="column" align="center" gap="2" py="2" style={{
      width: 40, flexShrink: 0, background: 'var(--color-panel-solid)',
      [side === 'left' ? 'borderRight' : 'borderLeft']: '1px solid var(--gray-a4)',
    }}>
      <Tooltip content={<>{label} <Kbd>{side === 'left' ? '[' : ']'}</Kbd></>} side={side === 'left' ? 'right' : 'left'}>
        <IconButton size="2" variant="ghost" color="gray" aria-label={label} onClick={onOpen}>
          <MaterialIcon name={side === 'left' ? 'left_panel_open' : 'right_panel_open'} size={18} />
        </IconButton>
      </Tooltip>
      {marked ? <span aria-hidden style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--accent-9)' }} /> : null}
    </Flex>
  );
}
