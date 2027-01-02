'use client';

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Box, Button, Callout, Card, Flex, IconButton, Kbd, SegmentedControl, Spinner, Text, Tooltip, VisuallyHidden } from '@radix-ui/themes';
import { usePathname, useRouter, useSearchParams } from 'next/navigation';
import { useTranslation } from 'react-i18next';
import { LottieLoader } from '@/app/components/ui/lottie-loader';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useThemeAppearance } from '@/app/components/theme-provider';
import { FindBar, type Match } from '@/app/(main)/data-explorer/components/find-bar';
import { FoldButton } from '@/app/(main)/data-explorer/components/fold-button';
import type { ExplorerGraph } from '@/app/(main)/data-explorer/engine/model';
import { selectKnowledgeGraphEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { GraphApi } from '../api';
import { ExplorerController } from '../controller';
import { probeCapabilities } from '../engine/capabilities';
import { drawnKind, nodeColour } from '../engine/colours';
import { createSigmaEngine } from '../engine/sigma-engine';
import type { EngineLabels } from '../engine/model-diff';
import { Revalidator, type VerifyState } from '../engine/revalidate';
import { chooseTier, FrameMeter, qualityFor, type Capabilities } from '../engine/tiers';
import type { GraphEngine } from '../engine/types';
import { enabledFamilies, FAMILY_HUE, familyOf, groupTitleKey, kindWord, linkWord, onlyFamily, toggleFamily, type Family, type Side } from '../model/families';
import { groupsOf } from '../model/graph-model';
import { groupKey } from '../model/group-placement';
import { displayLabels } from '../model/labels';
import { emptyStateKey, noticesFor, type NoticeAction } from '../status';
import { useGraphStore } from '../store';
import { nodeFitsSource, parseGraphEntry, parseGraphTab, parseGraphUrl, parseRepoScope, parseTrailPosition, serializeGraphUrl } from '../url-params';
import type { Direction, GraphSource, NodeId } from '../types';
import { CanvasLegend } from './canvas-legend';
import { DetailPanel } from './detail-panel';
import { FamilyChips } from './family-chips';
import { FollowCard, useMoreText } from './follow-card';
import { Notices } from './notices';
import { NodeMenu, type NodeMenuItem } from './node-menu';
import { previewableRecord, type PreviewedRecord } from '../model/previewable';
import { RecordPreview } from './record-preview';
import { CodeStart } from './code-start';
import { KnowledgeStart } from './knowledge-start';
import { SearchBox } from './search-box';
import { TableTwin } from './table-twin';
import { Toolbar } from './toolbar';

/** A spinner appears only if the wait is longer than this, so quick answers do not flicker. */
const SPINNER_DELAY_MS = 200;

/** How long an address this page wrote may be waited for before it counts as dropped. */
const WRITE_TTL_MS = 3000;

/** Below this width two columns of names cannot be read: the page opens on the list, the graph a tap away. */
const NARROW = '(max-width: 599px)';

/** Below this width the details panel would leave the picture no room: it floats over it instead, closed until asked for. */
const COMPACT = '(max-width: 899px)';

/** What a tab keeps of itself while the other tab has the page: its picture and where it stood. */
const keepOf = (s: ReturnType<typeof useGraphStore.getState>) => ({
  node: s.node,
  selection: s.selection,
  edgeSelection: s.edgeSelection,
  trail: s.trail,
  trailIndex: s.trailIndex,
  direction: s.direction,
  edgeTypes: s.edgeTypes,
  includeTests: s.includeTests,
});

/**
 * The explorer. It wires the pieces and holds no rule of its own: the controller decides
 * what to ask, the model what is shown, the policy on the server what may be seen.
 */
export function GraphExplorer() {
  const { t, i18n } = useTranslation();
  const { appearance } = useThemeAppearance();
  const router = useRouter();
  const pathname = usePathname();
  const params = useSearchParams();
  const store = useGraphStore();
  const knowledgeEnabled = useFeatureFlagsStore(selectKnowledgeGraphEnabled);
  /** The tab an address asks for. The page mounts the explorer only while Labs has the graph on; without the flag (the browser test harness) it stays on the code graph. */
  const tabOf = (search: URLSearchParams) => (knowledgeEnabled ? parseGraphTab(search) : 'code');
  const controller = useMemo(() => new ExplorerController(GraphApi), []);
  const { model, failure, failureDetail, loading, lastAdded, selectionGone, moving, path } = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot);

  const [caps, setCaps] = useState<Capabilities | null>(null);
  const [tableView, setTableView] = useState(false);
  const [searchFocus, setSearchFocus] = useState(0);
  const [hover, setHover] = useState<{ id: NodeId; x: number; y: number } | null>(null);
  const [hoverEdge, setHoverEdge] = useState<{ id: string; x: number; y: number } | null>(null);
  const [waiting, setWaiting] = useState(false);
  /** The right-click menu: the node it is about and where the pointer was in the picture. */
  const [menu, setMenu] = useState<{ id: NodeId; x: number; y: number } | null>(null);
  const closeMenu = useCallback(() => setMenu(null), []);
  const [preview, setPreview] = useState<PreviewedRecord | null>(null);
  const closePreview = useCallback(() => setPreview(null), []);
  /** Bumped when a followed Back or Forward has finished, so the address is looked at again once `following` is clear. */
  const [followed, setFollowed] = useState(0);
  const [announcement, setAnnouncement] = useState('');
  /** The drawn graph (for the find bar) and a counter bumped each time the engine has taken a model, so a find reads what is drawn. */
  const [findGraph, setFindGraph] = useState<ExplorerGraph | null>(null);
  const [synced, setSynced] = useState(0);
  const moreText = useMoreText();
  const [detailsOpen, setDetailsOpen] = useState(true);
  // A closed panel stays drawn while it folds back into the rail (graph-details-out), then goes.
  const [detailsClosing, setDetailsClosing] = useState(false);
  const [wasOpen, setWasOpen] = useState(detailsOpen);
  if (wasOpen !== detailsOpen) {
    setWasOpen(detailsOpen);
    setDetailsClosing(!detailsOpen && typeof window !== 'undefined' && !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches);
  }
  useEffect(() => {
    if (!detailsClosing) return;
    // Backstop for an animationend that never comes (a hidden tab, a test DOM).
    const timer = window.setTimeout(() => setDetailsClosing(false), 400);
    return () => window.clearTimeout(timer);
  }, [detailsClosing]);
  const [compact, setCompact] = useState(false);
  /** Each tab's picture and place, kept while the other tab is showing, so switching back finds it as it was. */
  const tabs = useRef<Partial<Record<GraphSource, { view: ReturnType<ExplorerController['takeView']>; store: ReturnType<typeof keepOf> }>>>({});
  const [pickedRepo, setPickedRepo] = useState<string | null>(null);
  const main = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  /** The Hide and Show details buttons are two elements, one at a time: focus follows the one that takes over. */
  const toggleWrap = useRef<HTMLSpanElement>(null);
  const findInput = useRef<HTMLInputElement>(null);
  const refocusToggle = useRef(false);
  /** A link named where to start and it has not resolved yet: its parameters stay in the address bar until it does. */
  const entryPending = useRef(false);
  /** The place on the trail the address named after Back or Forward, until the view has moved there. */
  const following = useRef<string | null>(null);
  /** The addresses this page wrote that the router has not shown back yet. The router applies a write a moment later,
   * and that late arrival must never read as a Back or Forward. A write the router dropped (it changed nothing) would
   * otherwise wait here for ever and swallow the next real Back or Forward to that address, so an entry expires. */
  const written = useRef<{ search: string; at: number }[]>([]);
  const pendingWrites = () => {
    written.current = written.current.filter((w) => Date.now() - w.at < WRITE_TTL_MS);
    return written.current.map((w) => w.search);
  };
  /** The browser landed on an entry and the page followed it: the entry already is the visit, so its address is corrected in place, never pushed. */
  const fromBrowser = useRef(false);
  const repoScope = useMemo(() => parseRepoScope(params), []);
  const host = useRef<HTMLDivElement>(null);
  const canvasBox = useRef<HTMLDivElement>(null);
  const engine = useRef<GraphEngine | null>(null);
  const getEngine = useCallback(() => engine.current, []);
  const meter = useRef(new FrameMeter());

  useEffect(() => setCaps(probeCapabilities()), []);
  const [narrow, setNarrow] = useState(false);
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return undefined;
    const query = window.matchMedia(NARROW);
    if (query.matches) setTableView(true);
    const apply = () => setNarrow(query.matches);
    apply();
    query.addEventListener?.('change', apply);
    return () => query.removeEventListener?.('change', apply);
  }, []);
  useEffect(() => {
    if (typeof window.matchMedia !== 'function') return undefined;
    const query = window.matchMedia(COMPACT);
    const apply = () => setCompact(query.matches);
    apply();
    if (query.matches) setDetailsOpen(false);
    query.addEventListener?.('change', apply);
    return () => query.removeEventListener?.('change', apply);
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
      verb: (e) => linkWord(tRef.current, e.type, 'out'),
    };
  }, []);
  // Leaving the page leaves nothing behind for the next visit: no trail, selection or verify state.
  useEffect(() => () => useGraphStore.getState().reset(), []);
  const tier = caps ? chooseTier(caps) : 'canvas';
  const quality = useMemo(() => (caps ? qualityFor(caps, tier, store.qualityStep) : null), [caps, tier, store.qualityStep]);
  // A canvas that cannot start (no WebGL2) leaves the table.
  const [drawFailed, setDrawFailed] = useState(false);
  const tableOnly = Boolean(quality?.tableOnly) || drawFailed || tableView;
  const hasNodes = Object.keys(model.nodes).length > 0;

  // The link is the starting state: ids and filters only. Applied once per mount, then the store leads. A mount that
  // is replayed (React Strict Mode runs the effects, their cleanup and the effects again in development) applies it
  // again, because the cleanup above reset the store.
  const started = useRef(false);
  const skipTabFollow = useRef(true);
  useEffect(() => {
    started.current = true;
    const url = parseGraphUrl(params);
    const source = tabOf(params);
    useGraphStore.getState().setGraphSource(source);
    // The knowledge graph has no filters: a link that carries code ones must not apply them.
    if (source === 'code') store.setFilters({ direction: url.direction, edgeTypes: url.edgeTypes, includeTests: url.includeTests });
    const entry = parseGraphEntry(params);
    const nodeOk = nodeFitsSource(source, url.node);
    entryPending.current = Boolean((url.node && nodeOk) || entry);
    if (url.node && !nodeOk) useGraphStore.getState().clearFocus();
    if (nodeOk && url.node) void controller.open(url.node);
    else if (entry) void controller.openAddress({ source, ...entry, includeTests: url.includeTests });
    return () => {
      started.current = false;
    };
  }, []);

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
    written.current.push({ search: next, at: Date.now() });
    const shown = parseGraphUrl(params).node;
    const shownAt = parseTrailPosition(params);
    // Moving to another place on the trail from the page is a step the browser's Back can undo; the first centre, a
    // rewritten entry link, a filter change and the entry a Back or Forward just landed on replace the entry instead.
    const moved = now.node !== shown || (shownAt !== undefined && shownAt !== now.trailIndex);
    if (shown && now.node && moved && !followedBrowser) router.push(url, { scroll: false });
    else router.replace(url, { scroll: false });
  }, [store.node, store.trailIndex, store.direction, store.edgeTypes, store.includeTests, store.graphSource, failure, moving, followed]);

  // The browser's Back and Forward change the address: follow it to the place on the trail it names.
  const search = params.toString();
  useEffect(() => {
    if (skipTabFollow.current) {
      skipTabFollow.current = false;
      return;
    }
    if (pendingWrites().includes(search)) return;
    const nextSource = tabOf(params);
    if (nextSource === useGraphStore.getState().graphSource) return;
    useGraphStore.getState().setGraphSource(nextSource);
    if (nextSource === 'knowledge') useGraphStore.getState().setFilters({ direction: 'any', edgeTypes: [], includeTests: false });
    controller.clear();
    const url = parseGraphUrl(params);
    const entry = parseGraphEntry(params);
    if (url.node && nodeFitsSource(nextSource, url.node)) void controller.open(url.node);
    else {
      useGraphStore.getState().clearFocus();
      if (entry) void controller.openAddress({ source: nextSource, ...entry, includeTests: url.includeTests });
    }
  }, [search]);
  const urlNode = parseGraphUrl(params).node;
  const urlAt = parseTrailPosition(params);
  useEffect(() => {
    const now = useGraphStore.getState();
    // Our own write arriving is not a navigation (and neither is any write before it).
    const arrived = pendingWrites().lastIndexOf(search);
    if (arrived >= 0) {
      written.current.splice(0, arrived + 1);
      return;
    }
    if (!started.current || entryPending.current || !urlNode || !nodeFitsSource(now.graphSource, urlNode)) return;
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
    if (!host.current || !quality || quality.tableOnly || drawFailed || tableView) return;
    const e = createSigmaEngine(appearance, { labels: engineLabels });
    engine.current = e;
    setFindGraph(e.graph ?? null);
    let alive = true;
    void e
      .mount(host.current, quality, {
        onSelect: (id) => {
          useGraphStore.getState().select(id);
          controller.acknowledgeSelection();
        },
        onExpand: (id) => void controller.expand([id]),
        // A double click expands, or takes back what expanding it brought: nothing is read to take it back.
        onToggle: (id) => void controller.toggle(id),
        onSelectEdge: (id) => {
          useGraphStore.getState().selectEdge(id);
          controller.acknowledgeSelection();
        },
        onShowMore: (key) => void controller.showMore(key),
        onContextMenu: (id, point) => {
          setHover(null);
          setHoverEdge(null);
          setMenu({ id, x: point.x, y: point.y });
        },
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
          // The card places itself (and follows the node); this is only where the pointer was.
          setHover(
            id && point
              ? {
                  id,
                  x: point.x,
                  y: point.y,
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
      })
      .catch(() => { if (alive) setDrawFailed(true); });
    return () => {
      alive = false;
      e.destroy();
      engine.current = null;
      setFindGraph(null);
    };
    // The engine is rebuilt when the canvas appears or goes, the theme or the language changes (the diff keeps drawn words);
    // quality changes go through setQuality.
  }, [Boolean(quality), tableOnly, appearance, i18n.language]);

  useEffect(() => {
    engine.current?.setModel(model);
    if (engine.current?.graph) setSynced((n) => n + 1);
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
  // A menu for a node that has left the picture (a re-check took it, a collapse, a new view) goes with it.
  useEffect(() => {
    if (menu && !model.nodes[menu.id]) setMenu(null);
  }, [model, menu]);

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

  // While access cannot be checked, an open file goes with the rest of what is on screen.
  useEffect(() => {
    if (store.verify === 'blank') closePreview();
  }, [store.verify, closePreview]);

  // `/` goes to the search box and Escape clears the selection, unless the person is typing.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(target?.tagName ?? '') || !!target?.isContentEditable;
      // A menu, list or dialog that handled the key (Escape closing the repository list) has had its say.
      if (event.defaultPrevented || target?.closest?.('[role=listbox],[role=menu],[role=dialog],[role=alertdialog]')) return;
      const plain = !event.metaKey && !event.ctrlKey && !event.altKey;
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'f' && findInput.current) {
        // The page's own find cannot see a canvas: Ctrl (Cmd) F finds in the graph while it is drawn.
        event.preventDefault();
        findInput.current.focus();
        findInput.current.select();
      } else if (event.key === '/' && !typing && !event.metaKey && !event.ctrlKey) {
        // Never from behind an open dialog, wherever the focus is.
        if (document.querySelector('[role=dialog],[role=alertdialog]')) return;
        event.preventDefault();
        setSearchFocus((n) => n + 1);
      } else if (event.altKey && !typing && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) {
        // The desktop window has no history keys of its own; in a browser this replaces the same default.
        event.preventDefault();
        if (event.key === 'ArrowLeft') window.history.back();
        else window.history.forward();
      } else if (plain && !typing && (event.key === 'f' || event.key === 'F')) {
        engine.current?.reveal();
      } else if (plain && !typing && (event.key === '+' || event.key === '=')) {
        engine.current?.zoom?.(1);
      } else if (plain && !typing && event.key === '-') {
        engine.current?.zoom?.(-1);
      } else if (plain && !typing && event.key === ']') {
        setDetailsOpen((open) => !open);
      } else if (plain && event.key === 'Enter' && (target === document.body || target?.classList?.contains('graph-explorer')) && useGraphStore.getState().selection) {
        // Enter on the picture expands the selection; on a button it is that button's own.
        void controller.expand([useGraphStore.getState().selection!]);
      } else if (event.key === 'Escape' && !typing) {
        useGraphStore.getState().select(null);
        useGraphStore.getState().selectEdge(null);
        useGraphStore.getState().setPathFrom(null);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [controller]);

  useEffect(() => {
    // Wait out the fold: until then the toggle in reach is still the panel's own Hide.
    if (!refocusToggle.current || detailsClosing) return;
    refocusToggle.current = false;
    toggleWrap.current?.querySelector('button')?.focus({ preventScroll: true });
  }, [detailsOpen, detailsClosing]);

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

  // The control that asked (Center here) goes once the node is the centre: keep focus in the explorer, not on the page.
  const open = useCallback(
    (id: NodeId) =>
      void controller.open(id).then(() =>
        requestAnimationFrame(() => {
          if (document.activeElement === document.body || document.activeElement === null) (panel.current ?? main.current)?.focus({ preventScroll: true });
        }),
      ),
    [controller],
  );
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
      const labels = displayLabels(controller.getSnapshot().model.nodes, controller.getSnapshot().model.edges);
      if (from) void controller.findPath(from, id, { from: labels[from] ?? pathFromName ?? undefined, to: labels[id] });
    },
    [controller],
  );
  const selectNode = useCallback((id: NodeId) => {
    useGraphStore.getState().select(id);
    controller.acknowledgeSelection();
  }, [controller]);
  const onFound = useCallback((found: { nodes: string[]; edges: string[] } | null) => engine.current?.setFound?.(found), []);
  const onGo = useCallback(
    (match: Match) => {
      if (match.kind === 'node') {
        useGraphStore.getState().select(match.id);
        controller.acknowledgeSelection();
        engine.current?.reveal(match.id);
      } else {
        useGraphStore.getState().selectEdge(match.id);
        controller.acknowledgeSelection();
        const edge = controller.getSnapshot().model.edges[match.id];
        if (edge) engine.current?.reveal(edge.from);
      }
    },
    [controller],
  );
  const onAction = (action: NoticeAction) => {
    if (action === 'retry') void controller.retry();
    else store.restoreQuality();
  };

  const empty = emptyStateKey(model.status);
  const [dismissedNotice, setDismissedNotice] = useState<string | null>(null);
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
    includeTests: store.graphSource === 'code' ? store.includeTests : undefined,
    lastAdded,
    tableOnly: Boolean(quality?.tableOnly) || drawFailed,
  });
  const noticeKey = notices.map((n) => n.key).join('|');
  // A message on the start page (an item that is not available) is the only thing telling the person why they are back there: it stays.
  useEffect(() => {
    if (!hasNodes || !notices.some((n) => n.level === 'info')) return undefined;
    const timer = setTimeout(() => setDismissedNotice(noticeKey), 4000);
    return () => clearTimeout(timer);
  }, [noticeKey, hasNodes]);
  const visibleNotices = dismissedNotice === noticeKey && hasNodes ? notices.filter((n) => n.level === 'error') : notices;
  const hovered = hover ? model.nodes[hover.id] : undefined;
  const hoveredEdge = hoverEdge ? model.edges[hoverEdge.id] : undefined;
  const names = useMemo(() => displayLabels(model.nodes, model.edges), [model.nodes, model.edges]);
  const centreGroups = useMemo(() => (model.centre ? groupsOf(model, model.centre) : []), [model]);
  // A filter naming no type the explorer knows reads as the default set, as the controller reads it.
  const shownFamilies = enabledFamilies(store.edgeTypes).length ? enabledFamilies(store.edgeTypes) : enabledFamilies([]);

  const showStart = !hasNodes && !loading;
  const openNode = store.node ? model.nodes[store.node] : undefined;
  const emptyContainer = Boolean(openNode)
    && (['app', 'record_group'].includes(openNode?.kind ?? '') || openNode?.properties?.isFolder === true)
    && !Object.values(model.edges).some((e) => e.type === 'PARENT_CHILD' && e.from === store.node);
  const nodeRepo = store.node && model.nodes[store.node]?.properties?.repo;
  const activeRepo = (typeof nodeRepo === 'string' && nodeRepo) || pickedRepo || repoScope;
  const pickCode = ({ repo, filePath, qualifiedName }: { repo: string; filePath: string; qualifiedName?: string }) => {
    setPickedRepo(repo);
    const address = { source: 'code' as const, repo, filePath, ...(qualifiedName ? { qualifiedName } : {}), includeTests: store.includeTests };
    // While a path is being looked for, the symbol picked is its other end.
    if (store.pathFrom) {
      const from = store.pathFrom;
      const fromName = names[from] ?? store.pathFromName ?? undefined;
      store.setPathFrom(null);
      return void controller.findPathToAddress(from, address, { from: fromName });
    }
    return void controller.openAddress(address);
  };

  const tools = !tableOnly && hasNodes;
  const openPreview = (id: NodeId) => setPreview(previewableRecord(model.nodes[id]));
  // What the right-click menu offers for its node, in the order of how often it is wanted.
  const menuNode = menu ? model.nodes[menu.id] : undefined;
  const menuItems: NodeMenuItem[] = [];
  if (menu && menuNode) {
    const choose = (run: () => void) => () => {
      setMenu(null);
      run();
    };
    if (previewableRecord(menuNode)) {
      menuItems.push({ key: 'preview', icon: 'visibility', label: t('filePreview.preview'), onClick: choose(() => openPreview(menu.id)) });
    }
    const collapses = controller.canCollapse(menu.id);
    menuItems.push({
      key: 'toggle',
      icon: collapses ? 'unfold_less' : 'unfold_more',
      label: collapses ? t('graph.ui.collapse', { defaultValue: 'Collapse' }) : t('graph.ui.expand'),
      onClick: choose(() => void controller.toggle(menu.id)),
    });
    for (const g of groupsOf(model, menu.id).filter((group) => group.more)) {
      const title = store.graphSource === 'knowledge' ? t(`graph.knowledge.group.${g.side}`) : t(groupTitleKey(g.family, g.side));
      menuItems.push({
        key: `more:${g.side}:${g.family}`,
        icon: 'playlist_add',
        label: `${t('graph.ui.loadMore', { defaultValue: 'Load more' })}: ${title} (${moreText(g)})`,
        onClick: choose(() => void controller.showMore(groupKey(g.anchor, g.side, g.family))),
      });
    }
    if (menu.id !== model.centre) menuItems.push({ key: 'open', icon: 'center_focus_strong', label: t('graph.ui.open'), onClick: choose(() => open(menu.id)) });
    menuItems.push({
      key: 'zoom',
      icon: 'zoom_in',
      label: t('graph.ui.zoomTo', { defaultValue: 'Zoom to node' }),
      onClick: choose(() => engine.current?.reveal(menu.id)),
    });
    if (store.graphSource === 'code' && !store.pathFrom) {
      menuItems.push({ key: 'path', icon: 'route', label: t('graph.path.start'), onClick: choose(() => store.setPathFrom(menu.id, names[menu.id])) });
    }
  }
  const edgeCount = Object.keys(model.edges).length;
  const detailsLabel = t(detailsOpen ? 'graph.ui.hideDetails' : 'graph.ui.showDetails', { defaultValue: detailsOpen ? 'Hide details' : 'Show details' });
  const helpLines = [
    ...(store.graphSource === 'code' ? [t('graph.code.directions', { defaultValue: 'Both shows what this calls and what calls it. Callers shows only the code that uses it. Callees shows only the code it uses. The browser\'s Back and Forward return to nodes you have already centred.' })] : []),
    t('graph.ui.disclosure'),
  ];

  return (
    <Flex ref={main} tabIndex={-1} className="graph-explorer" direction="column" gap="0" style={{ height: '100%', minHeight: 0, minWidth: 0, outline: 'none', background: 'var(--color-background)' }}>
      <div role="status" aria-live="polite" style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap' }}>
        {announcement}
      </div>
      <VisuallyHidden>
        <h1>{t('graph.knowledgeTitle')}</h1>
      </VisuallyHidden>
      {/* One header bar, as the data explorer has: the tabs, then the controls in groups, then help. */}
      <Flex align="center" justify="between" gap={narrow ? '2' : '3'} px={narrow ? '3' : '4'} py="2" wrap="wrap" style={{ borderBottom: '1px solid var(--gray-a4)' }}>
        {/* On a phone the left group steps aside (display: contents): the tabs share the first row with the help, the controls take a row of their own. */}
        <Flex align="center" gap="3" wrap="wrap" style={narrow ? { display: 'contents' } : { minWidth: 0 }}>
          <Flex align="center" gap="2" style={narrow ? { flex: '1 1 0', minWidth: 0, order: 0 } : undefined}>
            {narrow ? null : <MaterialIcon name="hub" size={20} color="var(--accent-11)" />}
            {knowledgeEnabled ? (
              <SegmentedControl.Root
                size="2"
                style={{ flexShrink: 0, ...(narrow ? { flex: 1 } : {}) }}
                value={store.graphSource}
                onValueChange={(value) => {
                  const nextSource = value === 'knowledge' ? 'knowledge' : 'code';
                  const now = useGraphStore.getState();
                  if (nextSource === now.graphSource) return;
                  tabs.current[now.graphSource] = { view: controller.takeView(), store: keepOf(now) };
                  now.setGraphSource(nextSource);
                  const kept = tabs.current[nextSource];
                  // While access cannot be checked nothing kept is drawn back.
                  if (kept && now.verify !== 'blank') {
                    useGraphStore.setState(kept.store);
                    controller.restoreView(kept.view);
                    return;
                  }
                  if (nextSource === 'knowledge') now.setFilters({ direction: 'any', edgeTypes: [], includeTests: false });
                  if (!nodeFitsSource(nextSource, now.node)) now.clearFocus();
                  controller.clear();
                }}
              >
                <SegmentedControl.Item value="knowledge">{t('graph.knowledge.tab', { defaultValue: 'Knowledge' })}</SegmentedControl.Item>
                <SegmentedControl.Item value="code">{t('graph.knowledge.codeTab', { defaultValue: 'Code' })}</SegmentedControl.Item>
              </SegmentedControl.Root>
            ) : null}
          </Flex>
          <Toolbar
            direction={store.direction}
            includeTests={store.includeTests}
            hasGraph={hasNodes}
            tableView={tableView}
            tableOnly={Boolean(quality?.tableOnly) || drawFailed}
            compact={narrow}
            onDirection={(direction: Direction) => void controller.applyFilters({ direction })}
            onIncludeTests={(includeTests) => void controller.applyFilters({ includeTests })}
            onFit={() => engine.current?.reveal()}
            onToggleView={() => setTableView((v) => !v)}
            codeControls={store.graphSource === 'code' && hasNodes}
          />
        </Flex>
        <Flex align="center" gap="1" style={narrow ? { order: 1 } : undefined}>
          {compact && !detailsOpen ? (
            <Tooltip content={detailsLabel}>
              <IconButton size="2" variant="ghost" color="gray" aria-label={detailsLabel} aria-pressed={detailsOpen} onClick={() => setDetailsOpen((v) => !v)}>
                <MaterialIcon name={detailsOpen ? 'right_panel_close' : 'right_panel_open'} size={18} />
              </IconButton>
            </Tooltip>
          ) : null}
          <Tooltip content={<Flex direction="column" gap="1" style={{ maxWidth: 320 }}>{helpLines.map((line) => <Text key={line} size="1">{line}</Text>)}</Flex>}>
            <IconButton size="2" variant="ghost" color="gray" aria-label={t('graph.ui.help')}>
              <MaterialIcon name="info" size={18} />
            </IconButton>
          </Tooltip>
        </Flex>
      </Flex>
      {store.graphSource === 'code' && hasNodes ? (
        <Flex align="center" gap={narrow ? '2' : '3'} px={narrow ? '3' : '4'} py="2" wrap="wrap" style={{ borderBottom: '1px solid var(--gray-a4)' }}>
          <Box style={{ flex: narrow ? '1 1 100%' : '1 1 360px', minWidth: 0 }}>
            <SearchBox includeTests={store.includeTests} initialRepo={repoScope} pinnedRepo={activeRepo} focusSignal={searchFocus} onPick={pickCode} />
          </Box>
          <FamilyChips enabled={shownFamilies} groups={centreGroups} disabled={loading && !hasNodes} onToggle={toggle} compact={narrow} />
        </Flex>
      ) : null}
      {store.pathFrom ? (
        <Box px="4" pt="2">
          <Callout.Root size="1" color="blue">
            <Flex gap="3" align="center" wrap="wrap">
              <Callout.Text>{t('graph.path.picking', { name: names[store.pathFrom] ?? store.pathFromName ?? '' })}</Callout.Text>
              <Button size="1" variant="soft" onClick={() => store.setPathFrom(null)}>{t('graph.path.cancel')}</Button>
            </Flex>
          </Callout.Root>
        </Box>
      ) : null}
      <Flex style={{ flex: 1, minHeight: 0, position: 'relative' }}>
        <Box ref={canvasBox} aria-label={t('graph.ui.canvas', { defaultValue: 'Graph' })} style={{ position: 'relative', flex: 1, minHeight: 0, minWidth: 0, overflow: tableOnly ? 'auto' : 'hidden', background: 'var(--color-background)' }} aria-busy={loading}>

          {/* Over the picture's top edge, so a message appearing or going never moves the picture under the pointer. */}
          {/* Above the start page (zIndex 4), so a failed first load can be read and retried. */}
          {/* On the start page the notices sit above its content instead (below), so they never cover it. */}
          {showStart ? null : (
            <div style={tableOnly ? { position: 'sticky', top: 0, zIndex: 5, pointerEvents: 'none' } : { position: 'absolute', top: tools ? 64 : 8, left: 12, right: 64, zIndex: 5, pointerEvents: 'none' }}>
              <div style={{ pointerEvents: 'auto', maxWidth: 420 }}>
                <Notices notices={visibleNotices} onAction={onAction} />
              </div>
            </div>
          )}
          {tableOnly ? (
            <TableTwin model={model} selection={store.selection} focus={model.centre ?? store.node} onSelect={select} onOpen={open} onExpand={expand} onShowMore={showMore} onSelectEdge={selectEdge} knowledge={store.graphSource === 'knowledge'} compact={narrow} />
          ) : (
            <>
              {/* The picture is for the eyes; this line is for everything else, and points at the way in. */}
              <span style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clip: 'rect(0 0 0 0)', whiteSpace: 'nowrap' }}>
                {t('graph.ui.canvasHint')}
              </span>
              <div
                ref={host}
                style={{ position: 'absolute', inset: 0, backgroundImage: 'radial-gradient(var(--gray-a4) 1px, transparent 1px)', backgroundSize: '22px 22px' }}
                aria-hidden="true"
                // The right button opens the node's menu (or nothing on the background); never the browser's.
                onContextMenu={(e) => e.preventDefault()}
              />
            </>
          )}
          {showStart && store.graphSource === 'knowledge' ? (
            <Flex direction="column" gap="3" p="4" style={{ position: 'absolute', inset: 0, zIndex: 4, overflow: 'auto', background: 'var(--color-background)' }}>
              {visibleNotices.length ? (
                <div style={{ maxWidth: 640, width: '100%', margin: '0 auto' }}>
                  <Notices notices={visibleNotices} onAction={onAction} />
                </div>
              ) : null}
              <KnowledgeStart
                onOpen={(id) => void controller.open(id)}
                onSearch={(query) => GraphApi.knowledgeSearch(query)}
                onApps={async () => (await GraphApi.expand({ source: 'knowledge', nodeIds: ['user:me'], limit: 100 })).nodes.filter((n) => n.kind === 'app')}
              />
            </Flex>
          ) : null}
          {showStart && store.graphSource === 'code' ? (
            <Flex direction="column" gap="3" p="4" style={{ position: 'absolute', inset: 0, zIndex: 4, overflow: 'auto', background: 'var(--color-background)' }}>
              {visibleNotices.length ? (
                <div style={{ maxWidth: 640, width: '100%', margin: '0 auto' }}>
                  <Notices notices={visibleNotices} onAction={onAction} />
                </div>
              ) : null}
              <CodeStart includeTests={store.includeTests} initialRepo={repoScope} focusSignal={searchFocus} onPick={pickCode} />
            </Flex>
          ) : null}
          {empty && hasNodes ? (
            <Flex direction="column" align="center" justify="center" gap="2" p="4" style={{ position: 'absolute', inset: 0, pointerEvents: 'none', textAlign: 'center', background: 'var(--color-background)' }}>
              <MaterialIcon name="scatter_plot" size={40} color="var(--gray-11)" />
              <Text size="3" color="gray" align="center">{t(empty)}</Text>
            </Flex>
          ) : null}
          {store.graphSource === 'knowledge' && !loading && !failure && emptyContainer ? (
            <Flex justify="center" p="4" style={{ position: 'absolute', left: 0, right: 0, bottom: 56, pointerEvents: 'none' }}>
              <Text color="gray" align="center">{t('graph.knowledge.emptyNode')}</Text>
            </Flex>
          ) : null}
          {loading ? (
            <Flex align="center" justify="center" style={{ position: 'absolute', inset: 0, pointerEvents: 'none', zIndex: 2 }}>
              <LottieLoader variant="loader" size={56} showLabel label={t('graph.ui.loading', { defaultValue: 'Loading the graph…' })} />
            </Flex>
          ) : null}

          {tools && findGraph ? (
            <Box style={{ position: 'absolute', left: 12, top: 12, right: 64, zIndex: 3 }}>
              <FindBar ref={findInput} graph={findGraph} version={synced} onFound={onFound} onGo={onGo} />
            </Box>
          ) : null}
          {tools ? (
            <Card size="1" style={{ position: 'absolute', right: 12, top: 12, padding: 4, zIndex: 3 }}>
              <Flex direction="column" gap="1">
                <CanvasTool icon="add" label={t('dataExplorer.canvas.zoomIn')} onClick={() => engine.current?.zoom?.(1)} />
                <CanvasTool icon="remove" label={t('dataExplorer.canvas.zoomOut')} onClick={() => engine.current?.zoom?.(-1)} />
                <CanvasTool icon="bubble_chart" label={t('dataExplorer.canvas.relayout')} onClick={() => engine.current?.relayout?.()} />
              </Flex>
            </Card>
          ) : null}
          {tools ? (
            <Flex align="end" justify="between" gap="2" wrap="wrap" style={{ position: 'absolute', left: 12, right: 12, bottom: 12, pointerEvents: 'none', zIndex: 3 }}>
              <CanvasLegend model={model} />
              <Card size="1" style={{ pointerEvents: 'auto' }}>
                <Flex align="center" gap="3">
                  {loading ? <Spinner size="1" /> : null}
                  <Text size="1" color="gray" style={{ fontVariantNumeric: 'tabular-nums' }}>
                    {t('dataExplorer.canvas.counts', { nodes: nodeCount.toLocaleString(i18n.language), edges: edgeCount.toLocaleString(i18n.language) })}
                  </Text>
                  <Tooltip content={<Flex direction="column" gap="1">
                    <Text size="1"><Kbd>2×click</Kbd> {t('dataExplorer.canvas.keys.toggle')}</Text>
                    <Text size="1"><Kbd>{t('graph.ui.rightClick', { defaultValue: 'Right click' })}</Kbd> {t('graph.ui.nodeMenu', { defaultValue: 'node menu' })}</Text>
                    <Text size="1"><Kbd>Enter</Kbd> {t('dataExplorer.canvas.keys.expand')}</Text>
                    <Text size="1"><Kbd>F</Kbd> {t('dataExplorer.canvas.keys.fit')}</Text>
                    <Text size="1"><Kbd>Ctrl F</Kbd> {t('dataExplorer.canvas.keys.find')}</Text>
                    <Text size="1"><Kbd>]</Kbd> {t('graph.ui.hideDetails')}</Text>
                    <Text size="1"><Kbd>Esc</Kbd> {t('dataExplorer.canvas.keys.clear')}</Text>
                  </Flex>}>
                    <IconButton size="1" variant="ghost" color="gray" aria-label={t('dataExplorer.canvas.keys.title')}>
                      <MaterialIcon name="keyboard" size={14} />
                    </IconButton>
                  </Tooltip>
                </Flex>
              </Card>
            </Flex>
          ) : null}

          {/* Tied to the node: both follow it through a drag, the zoom and a layout settling. */}
          {menu && menuItems.length > 0 && !tableOnly ? (
            <NodeMenu x={menu.x} y={menu.y} label={names[menu.id] ?? menu.id} items={menuItems} onClose={closeMenu} />
          ) : null}
          {hovered && hover && !menu && !tableOnly ? (
            <FollowCard id={hovered.id} getEngine={getEngine} from={{ x: hover.x, y: hover.y }} role="tooltip">
              <Flex direction="column" gap="1">
                <Flex align="center" gap="2">
                  <span aria-hidden="true" style={{ width: 9, height: 9, borderRadius: '50%', background: nodeColour(drawnKind(hovered)), flexShrink: 0 }} />
                  <Text size="1" color="gray">{kindWord(t, hovered) ?? ''}</Text>
                </Flex>
                <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere' }}>{names[hovered.id] ?? hovered.id}</Text>
                {hovered.file ? (
                  <Text size="1" color="gray" style={{ fontFamily: 'var(--code-font-family)', overflowWrap: 'anywhere' }}>
                    {hovered.file}{hovered.line ? `:${hovered.line}` : ''}
                  </Text>
                ) : null}
                {groupsOf(model, hovered.id).filter((g) => g.more).map((g) => (
                  <Text key={`${g.side}${g.family}`} size="1" color="gray">{moreText(g)}</Text>
                ))}
              </Flex>
            </FollowCard>
          ) : null}
          {hoveredEdge && hoverEdge && !tableOnly && model.nodes[hoveredEdge.from] && model.nodes[hoveredEdge.to] ? (
            <Card
              size="1"
              role="tooltip"
              style={{ position: 'absolute', left: hoverEdge.x, top: hoverEdge.y, pointerEvents: 'none', maxWidth: 360, zIndex: 4, boxShadow: 'var(--shadow-3)', padding: '8px 10px' }}
            >
              <Text size="2" as="div">
                {names[hoveredEdge.from]}{' '}
                <Text weight="bold" color={FAMILY_HUE[familyOf(hoveredEdge.type) ?? 'calls'] as 'violet'}>{linkWord(t, hoveredEdge.type, 'out')}</Text>{' '}
                {names[hoveredEdge.to]}
              </Text>
              {store.graphSource === 'code' ? (
                <Text size="1" color="gray" as="div">
                  {t(`graph.confidence.${hoveredEdge.confidence === 'EXTRACTED' || hoveredEdge.confidence === 'INFERRED' ? hoveredEdge.confidence : 'none'}`)}
                  {hoveredEdge.line ? ` · ${t('graph.ui.line', { n: hoveredEdge.line })}` : ''}
                </Text>
              ) : null}
            </Card>
          ) : null}
        </Box>
        {detailsOpen || detailsClosing ? (
          <Flex
            ref={panel}
            tabIndex={-1}
            direction="column"
            className={`graph-details${compact ? ' is-compact' : ''}${detailsClosing ? ' is-closing' : ''}`}
            onAnimationEnd={(e) => { if (e.target === e.currentTarget && detailsClosing) setDetailsClosing(false); }}
            inert={detailsClosing || undefined}
            style={{
              outline: 'none', width: compact ? 'min(360px, 100%)' : 340, flexShrink: 0, borderLeft: '1px solid var(--gray-a4)', background: 'var(--color-panel-solid)', minHeight: 0,
              ...(compact ? { position: 'absolute', top: 0, right: 0, bottom: 0, zIndex: 6, boxShadow: 'var(--shadow-5)' } : {}),
            }}
          >
            <Flex align="center" justify="between" gap="2" px="3" py="2" style={{ borderBottom: '1px solid var(--gray-a4)' }}>
              <Text size="2" weight="medium">{t('graph.ui.details')}</Text>
              <span ref={toggleWrap} style={{ display: 'inline-flex' }}>
                <FoldButton side="right" open label={t('graph.ui.hideDetails', { defaultValue: 'Hide details' })} onClick={() => { refocusToggle.current = true; setDetailsOpen(false); }} />
              </span>
            </Flex>
            <Flex direction="column" gap="2" p="3" style={{ flex: 1, minHeight: 0, overflow: 'auto' }}>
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
                knowledge={store.graphSource === 'knowledge'}
                // The knowledge graph has no path between two items to find.
                onStartPath={store.graphSource === 'code' ? (id) => store.setPathFrom(id, names[id]) : undefined}
                onPathTo={pathTo}
                path={path}
                onClosePath={() => void controller.closePath()}
                onPreview={openPreview}
                onWhy={store.graphSource === 'knowledge' ? async (id) => (await GraphApi.accessPath(id)).nodes : undefined}
              />
            </Flex>
          </Flex>
        ) : !compact ? (
          <Flex direction="column" align="center" gap="2" py="2" style={{ width: 40, flexShrink: 0, borderLeft: '1px solid var(--gray-a4)', background: 'var(--color-panel-solid)' }}>
            <span ref={toggleWrap} style={{ display: 'inline-flex' }}>
              <Tooltip content={<>{t('graph.ui.showDetails', { defaultValue: 'Show details' })} <Kbd>]</Kbd></>} side="left">
                <IconButton size="2" variant="ghost" color="gray" aria-label={t('graph.ui.showDetails', { defaultValue: 'Show details' })} onClick={() => { refocusToggle.current = true; setDetailsOpen(true); }}>
                  <MaterialIcon name="right_panel_open" size={18} />
                </IconButton>
              </Tooltip>
            </span>
            {store.selection || store.edgeSelection ? <span aria-hidden="true" style={{ width: 6, height: 6, borderRadius: '50%', background: 'var(--accent-9)' }} /> : null}
          </Flex>
        ) : null}
      </Flex>
      <RecordPreview record={preview} onClose={closePreview} />
    </Flex>
  );
}

function CanvasTool({ icon, label, onClick }: { icon: string; label: string; onClick: () => void }) {
  return (
    <Tooltip content={label} side="left">
      <IconButton size="2" variant="ghost" color="gray" aria-label={label} onClick={onClick}>
        <MaterialIcon name={icon} size={18} />
      </IconButton>
    </Tooltip>
  );
}
