'use client';

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Box, Button, Callout, Flex, Heading, SegmentedControl, Spinner, Text } from '@radix-ui/themes';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { BetaBadge } from '@/app/components/ui/beta-badge';
import { GraphApi } from '../api';
import { ExplorerController } from '../controller';
import { probeCapabilities } from '../engine/capabilities';
import { createCytoscapeEngine } from '../engine/cytoscape-engine';
import type { EngineLabels } from '../engine/model-diff';
import { Revalidator, type VerifyState } from '../engine/revalidate';
import { chooseTier, FrameMeter, qualityFor, type Capabilities } from '../engine/tiers';
import type { GraphEngine } from '../engine/types';
import { enabledFamilies, FAMILY_HUE, familyOf, groupTitleKey, linkWordKey, onlyFamily, toggleFamily, type Family, type Side } from '../model/families';
import { groupsOf } from '../model/graph-model';
import { displayLabels } from '../model/labels';
import { emptyStateKey, noticesFor, type NoticeAction } from '../status';
import { useGraphStore } from '../store';
import { parseGraphEntry, parseGraphTab, parseGraphUrl, parseRepoScope, parseTrailPosition, serializeGraphUrl } from '../url-params';
import type { Direction, NodeId } from '../types';
import { DetailPanel } from './detail-panel';
import { FamilyChips } from './family-chips';
import { Notices } from './notices';
import { SearchBox } from './search-box';
import { TableTwin } from './table-twin';
import { KnowledgeStart } from './knowledge-start';
import { Toolbar } from './toolbar';

/** A spinner appears only if the wait is longer than this, so quick answers do not flicker. */
const SPINNER_DELAY_MS = 200;

/** Below this width two columns of names cannot be read: the page opens on the list, the graph a tap away. */
const NARROW = '(max-width: 599px)';

/**
 * The explorer. It wires the pieces and holds no rule of its own: the controller decides
 * what to ask, the model what is shown, the policy on the server what may be seen.
 */
export function GraphExplorer() {
  const { t, i18n } = useTranslation();
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const store = useGraphStore();
  const controller = useMemo(() => new ExplorerController(GraphApi), []);
  const { model, failure, failureDetail, loading, lastAdded, selectionGone, moving, path } = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot);

  const [caps, setCaps] = useState<Capabilities | null>(null);
  const [tableView, setTableView] = useState(false);
  const [searchFocus, setSearchFocus] = useState(0);
  const [hover, setHover] = useState<{ id: NodeId; x: number; y: number } | null>(null);
  const [hoverEdge, setHoverEdge] = useState<{ id: string; x: number; y: number } | null>(null);
  const [waiting, setWaiting] = useState(false);
  /** Bumped when a followed Back or Forward has finished, so the address is looked at again once `following` is clear. */
  const [followed, setFollowed] = useState(0);
  const [announcement, setAnnouncement] = useState('');
  const main = useRef<HTMLDivElement>(null);
  /** A link named where to start and it has not resolved yet: its parameters stay in the address bar until it does. */
  const entryPending = useRef(false);
  /** The place on the trail the address named after Back or Forward, until the view has moved there. */
  const following = useRef<string | null>(null);
  /** The addresses this page wrote that the router has not shown back yet. The router applies a write a moment later,
   * and that late arrival must never read as a Back or Forward. */
  const written = useRef<string[]>([]);
  /** The browser landed on an entry and the page followed it: the entry already is the visit, so its address is corrected in place, never pushed. */
  const fromBrowser = useRef(false);
  const repoScope = useMemo(() => parseRepoScope(params), []);
  const host = useRef<HTMLDivElement>(null);
  const canvasBox = useRef<HTMLDivElement>(null);
  const engine = useRef<GraphEngine | null>(null);
  const meter = useRef(new FrameMeter());

  useEffect(() => setCaps(probeCapabilities()), []);
  useEffect(() => {
    if (typeof window.matchMedia === 'function' && window.matchMedia(NARROW).matches) setTableView(true);
  }, []);
  // The picture's own words, read at draw time; a language change rebuilds the canvas so drawn words change too.
  const tRef = useRef(t);
  const langRef = useRef(i18n.language);
  useEffect(() => {
    tRef.current = t;
    langRef.current = i18n.language;
  });
  const engineLabels = useMemo<EngineLabels>(() => {
    const count = (n: number, exact: boolean) => {
      const text = n.toLocaleString(langRef.current);
      return exact ? text : tRef.current('graph.ui.countAtLeast', { n: text });
    };
    return {
      head: (g) => tRef.current('graph.ui.groupHead', { title: tRef.current(groupTitleKey(g.family, g.side)), count: count(g.total, g.exact) }),
      more: () => tRef.current('graph.ui.moreRow'),
      verb: (e) => tRef.current(linkWordKey(e.type, 'out')),
    };
  }, []);
  // Leaving the page leaves nothing behind for the next visit: no trail, selection or verify state.
  useEffect(() => () => useGraphStore.getState().reset(), []);
  const tier = caps ? chooseTier(caps) : 'canvas';
  const quality = useMemo(() => (caps ? qualityFor(caps, tier, store.qualityStep) : null), [caps, tier, store.qualityStep]);
  const tableOnly = Boolean(quality?.tableOnly) || tableView;
  const hasNodes = Object.keys(model.nodes).length > 0;

  // The link is the starting state: ids and filters only. Applied once per mount, then the store leads. A mount that
  // is replayed (React Strict Mode runs the effects, their cleanup and the effects again in development) applies it
  // again, because the cleanup above reset the store.
  const started = useRef(false);
  useEffect(() => {
    started.current = true;
    const url = parseGraphUrl(params);
    useGraphStore.getState().setGraphSource(parseGraphTab(params));
    store.setFilters({ direction: url.direction, edgeTypes: url.edgeTypes, includeTests: url.includeTests });
    const entry = parseGraphEntry(params);
    entryPending.current = Boolean(url.node || entry);
    if (url.node) void controller.open(url.node);
    else if (entry) void controller.openAddress({ source: useGraphStore.getState().graphSource, ...entry, includeTests: url.includeTests });
    return () => {
      started.current = false;
    };
  }, []);

  // A later address (the Graph item, Back) can change the tab. The first run is the mount above.
  const skipTabFollow = useRef(true);
  const search = params.toString();
  useEffect(() => {
    if (skipTabFollow.current) {
      skipTabFollow.current = false;
      return;
    }
    if (written.current.includes(search)) return;
    const nextSource = parseGraphTab(params);
    if (nextSource === useGraphStore.getState().graphSource) return;
    useGraphStore.getState().setGraphSource(nextSource);
    if (nextSource === 'knowledge') useGraphStore.getState().setFilters({ direction: 'any', edgeTypes: [], includeTests: false });
    controller.clear();
    const url = parseGraphUrl(params);
    const entry = parseGraphEntry(params);
    if (url.node) void controller.open(url.node);
    else if (entry && nextSource === 'code') void controller.openAddress({ source: 'code', ...entry, includeTests: url.includeTests });
  }, [search]);

  useEffect(() => {
    // What the store holds now, not what this render saw: the first run comes in the same pass that applied the
    // filters of the link, and must not write the defaults over them.
    const now = useGraphStore.getState();
    const writtenParams = serializeGraphUrl(
      { node: now.node, direction: now.direction, edgeTypes: now.edgeTypes, includeTests: now.includeTests },
      now.trailIndex,
    );
    if (now.graphSource === 'knowledge') writtenParams.set('tab', 'knowledge');
    const next = writtenParams.toString();
    if (now.node) entryPending.current = false;
    // A link that has not resolved (or that failed for a reason a retry or reload can fix) keeps its address.
    if (entryPending.current) {
      if (failure && failure !== 'unavailable' && failure !== 'unexpected') entryPending.current = false;
      else return;
    }
    // The address leads while the view is catching up with Back or Forward: a filter finishing then must not write the old node back.
    if (!started.current || following.current || moving) return;
    const followedBrowser = fromBrowser.current;
    fromBrowser.current = false;
    if (next === params.toString()) return;
    const url = next ? `${pathname}?${next}` : pathname;
    written.current.push(next);
    const shown = parseGraphUrl(params).node;
    const shownAt = parseTrailPosition(params);
    // Moving to another place on the trail from the page is a step the browser's Back can undo; the first centre, a
    // rewritten entry link, a filter change and the entry a Back or Forward just landed on replace the entry instead.
    const moved = now.node !== shown || (shownAt !== undefined && shownAt !== now.trailIndex);
    if (shown && now.node && moved && !followedBrowser) router.push(url, { scroll: false });
    else router.replace(url, { scroll: false });
  }, [store.node, store.trailIndex, store.direction, store.edgeTypes, store.includeTests, store.graphSource, failure, moving, followed]);

  // The browser's Back and Forward change the address: follow it to the place on the trail it names.
  const urlNode = parseGraphUrl(params).node;
  const urlAt = parseTrailPosition(params);
  useEffect(() => {
    const now = useGraphStore.getState();
    // Our own write arriving is not a navigation (and neither is any write before it).
    const arrived = written.current.lastIndexOf(search);
    if (arrived >= 0) {
      written.current.splice(0, arrived + 1);
      return;
    }
    if (!started.current || entryPending.current || !urlNode) return;
    const move = `${urlNode}@${urlAt}`;
    if (following.current === move) return; // already on its way
    // The view matching the address means nothing while an earlier move is still loading: it is about to leave it.
    if (!following.current && urlNode === now.node && (urlAt === undefined || urlAt === now.trailIndex)) return;
    following.current = move;
    fromBrowser.current = true;
    void controller.follow(urlNode, urlAt).finally(() => {
      if (following.current === move) following.current = null;
      setFollowed((n) => n + 1);
    });
  }, [search]);

  // The canvas engine lives while the canvas is on screen. The canvas element is always there (the
  // empty prompt sits over it), so the engine is ready before the first node arrives.
  useEffect(() => {
    if (!host.current || !quality || quality.tableOnly || tableView) return;
    const e = createCytoscapeEngine({ labels: engineLabels });
    engine.current = e;
    let alive = true;
    void e
      .mount(host.current, quality, {
        onSelect: (id) => {
          useGraphStore.getState().select(id);
          controller.acknowledgeSelection();
        },
        onExpand: (id) => void controller.expand([id]),
        onSelectEdge: (id) => {
          useGraphStore.getState().selectEdge(id);
          controller.acknowledgeSelection();
        },
        onShowMore: (key) => void controller.showMore(key),
        onHoverEdge: (id, point) => {
          const box = canvasBox.current;
          setHoverEdge(
            id && point
              ? {
                  id,
                  x: Math.max(0, Math.min(point.x + 12, (box?.clientWidth ?? 9999) - 372)),
                  y: Math.max(0, Math.min(point.y + 12, (box?.clientHeight ?? 9999) - 72)),
                }
              : null,
          );
        },
        onHover: (id, point) => {
          // Placed inside the picture here, where its size can be read, so the card is never cut off at an edge.
          const box = canvasBox.current;
          setHover(
            id && point
              ? {
                  id,
                  x: Math.max(0, Math.min(point.x + 12, (box?.clientWidth ?? 9999) - 332)),
                  y: Math.max(0, Math.min(point.y + 12, (box?.clientHeight ?? 9999) - 64)),
                }
              : null,
          );
        },
        onFrame: (at, ms) => {
          if (meter.current.observe(at, ms)) useGraphStore.getState().stepDown();
        },
      })
      .then(() => {
        if (!alive) return;
        e.setModel(controller.getSnapshot().model);
        e.setFocus(useGraphStore.getState().node);
        e.select(useGraphStore.getState().selection);
        e.selectEdge(useGraphStore.getState().edgeSelection);
      });
    return () => {
      alive = false;
      e.destroy();
      engine.current = null;
    };
    // The engine is rebuilt when the canvas appears or goes, or the language changes (the diff keeps drawn words);
    // quality changes go through setQuality.
  }, [Boolean(quality), tableOnly, i18n.language]);

  useEffect(() => {
    engine.current?.setModel(model);
  }, [model]);
  useEffect(() => {
    if (quality) engine.current?.setQuality(quality);
  }, [quality]);
  useEffect(() => {
    engine.current?.select(store.selection);
  }, [store.selection]);
  useEffect(() => {
    engine.current?.selectEdge(store.edgeSelection);
  }, [store.edgeSelection]);
  // A link that left the view (a re-check took one end, a new view) leaves the panel with it.
  useEffect(() => {
    if (store.edgeSelection && !model.edges[store.edgeSelection]) store.selectEdge(null);
  }, [model, store.edgeSelection]);
  useEffect(() => {
    engine.current?.setFocus(store.node);
  }, [store.node]);

  // Access is re-checked on a timer, on focus and when the tab returns. When it could not be checked for
  // long enough the picture is cleared; when a check works again the view comes back.
  useEffect(() => {
    let previous: VerifyState = 'ok';
    const revalidator = new Revalidator({
      getIds: controller.ids,
      call: async (ids, signal) =>
        (await GraphApi.revalidate({ source: useGraphStore.getState().graphSource, nodeIds: ids, includeTests: useGraphStore.getState().includeTests }, signal)).visible,
      onResult: (asked, visible) => controller.revoke(asked, visible),
      onState: (state: VerifyState) => {
        useGraphStore.getState().setVerify(state);
        if (state === 'blank') controller.clear();
        else if (previous === 'blank' && state === 'ok') void controller.restoreFocus();
        previous = state;
      },
    });
    revalidator.start();
    const onVisibility = () => revalidator.setVisible(document.visibilityState === 'visible');
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('focus', onVisibility);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('focus', onVisibility);
      revalidator.stop();
    };
  }, [controller]);

  // `/` goes to the search box and Escape clears the selection, unless the person is typing.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(target?.tagName ?? '');
      // A menu, list or dialog that handled the key (Escape closing the repository list) has had its say.
      if (event.defaultPrevented || target?.closest?.('[role=listbox],[role=menu],[role=dialog]')) return;
      if (event.key === '/' && !typing && !event.metaKey && !event.ctrlKey) {
        event.preventDefault();
        setSearchFocus((n) => n + 1);
      } else if (event.key === 'Escape' && !typing) {
        useGraphStore.getState().select(null);
        useGraphStore.getState().selectEdge(null);
        useGraphStore.getState().setPathFrom(null);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  useEffect(() => {
    if (!loading) {
      setWaiting(false);
      return;
    }
    const timer = setTimeout(() => setWaiting(true), SPINNER_DELAY_MS);
    return () => clearTimeout(timer);
  }, [loading]);

  // The result of a call is said in words, so a screen reader hears what the picture shows.
  const nodeCount = Object.keys(model.nodes).length;
  const announced = useRef(0);
  useEffect(() => {
    if (loading || nodeCount === announced.current) return;
    announced.current = nodeCount;
    setAnnouncement(lastAdded ? t('graph.ui.announce.added', { n: lastAdded }) : t('graph.ui.announce.opened', { n: nodeCount }));
  }, [nodeCount, loading, lastAdded, t]);

  // When what had focus goes away (a revoked node's row, a closed panel) focus lands on the explorer, not on the page.
  const hadSelection = useRef(false);
  useEffect(() => {
    // Only when a selection goes away, never on page load.
    if (store.selection === null && hadSelection.current && (document.activeElement === document.body || document.activeElement === null)) {
      main.current?.focus({ preventScroll: true });
    }
    hadSelection.current = store.selection !== null;
  }, [store.selection, nodeCount]);

  const select = useCallback((id: NodeId | null) => {
    store.select(id);
    controller.acknowledgeSelection();
  }, [controller, store]);

  const open = useCallback((id: NodeId) => void controller.open(id), [controller]);
  const expand = useCallback((id: NodeId) => void controller.expand([id]), [controller]);
  const showMore = useCallback((key: string) => void controller.showMore(key), [controller]);
  const toggle = useCallback((family: Family) => void controller.applyFilters({ edgeTypes: toggleFamily(useGraphStore.getState().edgeTypes, family) }), [controller]);
  const only = useCallback(
    (id: NodeId, side: Side, family: Family) => {
      const filters = { direction: side === 'in' ? 'inbound' : 'outbound', edgeTypes: onlyFamily(family) } as const;
      if (id === useGraphStore.getState().node) void controller.applyFilters(filters);
      else void controller.openWithFilters(id, filters);
    },
    [controller],
  );
  // As the canvas's link pick does: a new pick clears the "selection is gone" note.
  const selectEdge = useCallback((id: string) => {
    useGraphStore.getState().selectEdge(id);
    controller.acknowledgeSelection();
  }, [controller]);
  const readLines = useCallback(
    (recordId: string, from: number, to: number, signal: AbortSignal) =>
      GraphApi.readLines(recordId, from, to, useGraphStore.getState().includeTests, signal),
    [],
  );
  const pathTo = useCallback(
    (id: NodeId) => {
      const { pathFrom: from, pathFromName } = useGraphStore.getState();
      useGraphStore.getState().setPathFrom(null);
      // The names as they read now, for a result that keeps a view without one of the ends.
      const labels = displayLabels(controller.getSnapshot().model.nodes);
      if (from) void controller.findPath(from, id, { from: labels[from] ?? pathFromName ?? undefined, to: labels[id] });
    },
    [controller],
  );
  const selectNode = useCallback((id: NodeId) => {
    useGraphStore.getState().select(id);
    controller.acknowledgeSelection();
  }, [controller]);
  const onAction = (action: NoticeAction) => {
    if (action === 'retry') void controller.retry();
    else store.restoreQuality();
  };

  const empty = emptyStateKey(model.status);
  const notices = noticesFor({
    status: empty ? 'ready' : model.status,
    incomplete: model.incomplete,
    verify: store.verify,
    failure,
    failureDetail,
    simplified: store.qualityStep > 0,
    nodeCount: Object.keys(model.nodes).length,
    softCap: quality?.softCap,
    hardCap: quality?.hardCap,
    includeTests: store.includeTests,
    lastAdded,
    tableOnly: Boolean(quality?.tableOnly),
  });
  const hovered = hover ? model.nodes[hover.id] : undefined;
  const hoveredEdge = hoverEdge ? model.edges[hoverEdge.id] : undefined;
  const names = useMemo(() => displayLabels(model.nodes), [model.nodes]);
  const centreGroups = useMemo(() => (model.centre ? groupsOf(model, model.centre) : []), [model]);
  // A filter naming no type the explorer knows reads as the default set, as the controller reads it.
  const shownFamilies = enabledFamilies(store.edgeTypes).length ? enabledFamilies(store.edgeTypes) : enabledFamilies([]);

  return (
    <Flex ref={main} tabIndex={-1} className="graph-explorer" direction="column" gap="3" p="4" style={{ height: '100%', minHeight: 0, minWidth: 0, outline: 'none' }}>
      <div role="status" aria-live="polite" style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap' }}>
        {announcement}
      </div>
      <Flex align="center" gap="2" wrap="wrap">
        <Heading as="h1" size="4">{t('graph.title')}</Heading>
        <BetaBadge />
        <SegmentedControl.Root
          size="1"
          value={store.graphSource}
          onValueChange={(value) => {
            const nextSource = value === 'knowledge' ? 'knowledge' : 'code';
            if (nextSource === store.graphSource) return;
            useGraphStore.getState().setGraphSource(nextSource);
            if (nextSource === 'knowledge') useGraphStore.getState().setFilters({ direction: 'any', edgeTypes: [], includeTests: false });
            controller.clear();
          }}
        >
          <SegmentedControl.Item value="knowledge">{t('graph.knowledge.tab', { defaultValue: 'Knowledge' })}</SegmentedControl.Item>
          <SegmentedControl.Item value="code">{t('graph.knowledge.codeTab', { defaultValue: 'Code' })}</SegmentedControl.Item>
        </SegmentedControl.Root>
      </Flex>
      {store.graphSource === 'knowledge' && !hasNodes && !store.node ? (
        <KnowledgeStart
          onOpen={(id) => void controller.open(id)}
          onSearch={(query) => GraphApi.knowledgeSearch(query)}
        />
      ) : null}
      {store.graphSource === 'code' ? (
      <SearchBox
        includeTests={store.includeTests}
        initialRepo={repoScope}
        focusSignal={searchFocus}
        onPick={({ repo, filePath, qualifiedName }) => {
          const address = { source: 'code' as const, repo, filePath, qualifiedName, includeTests: store.includeTests };
          // While a path is being looked for, the symbol picked is its other end.
          if (store.pathFrom) {
            const from = store.pathFrom;
            const fromName = names[from] ?? store.pathFromName ?? undefined;
            store.setPathFrom(null);
            void controller.findPathToAddress(from, address, { from: fromName });
          } else void controller.openAddress(address);
        }}
      />
      )}
      <Toolbar
        direction={store.direction}
        includeTests={store.includeTests}
        canBack={store.trailIndex > 0}
        canForward={store.trailIndex < store.trail.length - 1}
        hasGraph={hasNodes}
        tableView={tableView}
        tableOnly={Boolean(quality?.tableOnly)}
        onDirection={(direction: Direction) => void controller.applyFilters({ direction })}
        onIncludeTests={(includeTests) => void controller.applyFilters({ includeTests })}
        onBack={() => void controller.go(-1)}
        onForward={() => void controller.go(1)}
        onFit={() => engine.current?.reveal()}
        onToggleView={() => setTableView((v) => !v)}
        codeControls={store.graphSource === 'code'}
      />
      {store.graphSource === 'code' ? <FamilyChips enabled={shownFamilies} groups={centreGroups} disabled={loading && !hasNodes} onToggle={toggle} /> : null}
      {store.pathFrom ? (
        <Callout.Root size="1" color="blue">
          <Flex gap="3" align="center" wrap="wrap">
            <Callout.Text>{t('graph.path.picking', { name: names[store.pathFrom] ?? store.pathFromName ?? '' })}</Callout.Text>
            <Button size="1" variant="soft" onClick={() => store.setPathFrom(null)}>{t('graph.path.cancel')}</Button>
          </Flex>
        </Callout.Root>
      ) : null}
      <Flex gap="3" style={{ flex: 1, minHeight: 0 }} direction={{ initial: 'column', md: 'row' }}>
        <Box ref={canvasBox} style={{ position: 'relative', flex: 1, minHeight: 'max(420px, 55dvh)', minWidth: 0, overflow: tableOnly ? 'auto' : 'hidden' }} aria-busy={loading}>

          {/* Over the picture's top edge, so a message appearing or going never moves the picture under the pointer. */}
          <div style={tableOnly ? { position: 'sticky', top: 0, zIndex: 3 } : { position: 'absolute', top: 0, left: 0, right: 0, zIndex: 3, pointerEvents: notices.length ? 'auto' : 'none' }}>
            <Notices notices={notices} onAction={onAction} />
          </div>
          {tableOnly ? (
            <TableTwin model={model} selection={store.selection} focus={model.centre ?? store.node} onSelect={select} onOpen={open} onExpand={expand} onShowMore={showMore} onSelectEdge={selectEdge} />
          ) : (
            <>
              {/* The picture is for the eyes; this line is for everything else, and points at the way in. */}
              <span style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap' }}>
                {t('graph.ui.canvasHint')}
              </span>
              <div ref={host} style={{ position: 'absolute', inset: 0 }} aria-hidden="true" />
            </>
          )}
          {store.graphSource === 'code' && (empty || (!hasNodes && !loading && !store.node && !failure)) ? (
            <Flex align="center" justify="center" p="4" style={{ position: 'absolute', inset: 0, pointerEvents: 'none', background: empty ? 'var(--color-background)' : undefined }}>
              <Text color="gray" align="center">{t(empty ?? 'graph.ui.emptyPrompt')}</Text>
            </Flex>
          ) : null}
          {waiting ? (
            <Flex align="center" gap="2" style={{ position: 'absolute', top: 8, left: 8 }} role="status">
              <Spinner size="2" />
              <Text size="1" color="gray">{t('graph.ui.loading')}</Text>
            </Flex>
          ) : null}
          {hovered && hover && !tableOnly ? (
            <Box
              role="tooltip"
              style={{
                position: 'absolute',
                left: hover.x,
                top: hover.y,
                pointerEvents: 'none',
                background: 'var(--color-panel-solid)',
                border: '1px solid var(--gray-6)',
                borderRadius: 'var(--radius-2)',
                padding: '4px 8px',
                maxWidth: 320,
                zIndex: 2,
              }}
            >
              <Text size="2" weight="bold" as="div">{names[hovered.id] ?? hovered.id}</Text>
              <Text size="1" color="gray" as="div">
                {hovered.kind ?? ''} {hovered.file ?? ''}
                {hovered.line ? `:${hovered.line}` : ''}
              </Text>
            </Box>
          ) : null}
          {hoveredEdge && hoverEdge && !tableOnly && model.nodes[hoveredEdge.from] && model.nodes[hoveredEdge.to] ? (
            <Box
              role="tooltip"
              style={{
                position: 'absolute',
                left: hoverEdge.x,
                top: hoverEdge.y,
                pointerEvents: 'none',
                background: 'var(--color-panel-solid)',
                border: '1px solid var(--gray-6)',
                borderRadius: 'var(--radius-2)',
                padding: '4px 8px',
                maxWidth: 360,
                zIndex: 2,
              }}
            >
              <Text size="2" as="div">
                {names[hoveredEdge.from]}{' '}
                <Text weight="bold" color={FAMILY_HUE[familyOf(hoveredEdge.type) ?? 'calls'] as 'violet'}>{t(linkWordKey(hoveredEdge.type, 'out'))}</Text>{' '}
                {names[hoveredEdge.to]}
              </Text>
              <Text size="1" color="gray" as="div">
                {t(`graph.confidence.${hoveredEdge.confidence === 'EXTRACTED' || hoveredEdge.confidence === 'INFERRED' ? hoveredEdge.confidence : 'none'}`)}
                {hoveredEdge.line ? ` · ${t('graph.ui.line', { n: hoveredEdge.line })}` : ''}
              </Text>
            </Box>
          ) : null}
        </Box>
        <Box style={{ width: 'min(100%, 340px)' }}>
          <DetailPanel
            model={model}
            selection={store.selection}
            edgeSelection={store.edgeSelection}
            focus={model.centre ?? store.node}
            selectionGone={selectionGone && store.selection === null && failure !== 'revoked'}
            onOpen={open}
            onExpand={expand}
            onShowMore={showMore}
            onOnly={only}
            onSelect={selectNode}
            readLines={readLines}
            pathFrom={store.pathFrom}
            onStartPath={(id) => store.setPathFrom(id, names[id])}
            onPathTo={pathTo}
            path={path}
            onClosePath={() => void controller.closePath()}
            onWhy={store.graphSource === 'knowledge'
              ? async (id) => (await GraphApi.accessPath(id)).nodes.map((step) => ({ id: step.id, label: step.label, kind: step.kind }))
              : undefined}
          />
        </Box>
      </Flex>
    </Flex>
  );
}
