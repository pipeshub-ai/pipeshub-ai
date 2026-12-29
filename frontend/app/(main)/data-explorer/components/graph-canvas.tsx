'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Box, Flex, Text, Tooltip } from '@radix-ui/themes';
import { Button } from '@/app/components/ui/button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { FollowCard } from '@/app/(main)/graph/components/follow-card';
import { NodeMenu, type NodeMenuItem } from '@/app/(main)/graph/components/node-menu';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useThemeAppearance } from '@/app/components/theme-provider';
import type { ExplorerGraph } from '../engine/model';
import { hasWebgl2, LARGE_VIEW, Renderer, type Theme } from '../engine/renderer';
import type { EdgeCount } from '../types';
import { CanvasFooter, CanvasStatus, CanvasTool, CanvasTools, LegendCard } from './canvas-chrome';
import { FindBar, type Match } from './find-bar';

const THEMES: Record<'light' | 'dark', Theme> = {
  light: {
    label: '#1d211c', inside: '#ffffff', ring: '#ffffff', muted: '#e3e6e2', edge: '#a9b0a8', edgeLabel: '#5b6359',
    accent: '#1f8a5f', halo: 'rgba(31, 138, 95, 0.28)', background: '#fbfcfb',
  },
  dark: {
    label: '#eceeec', inside: '#ffffff', ring: '#111311', muted: '#2c312d', edge: '#5d665f', edgeLabel: '#aab3ab',
    accent: '#56c596', halo: 'rgba(86, 197, 150, 0.32)', background: '#111311',
  },
};

export interface CanvasApi {
  reveal: (id: string) => void;
  fit: () => void;
}

interface Props {
  graph: ExplorerGraph;
  version: number;
  moving: string[];
  /** The node `moving` came out of. */
  movingFrom: string | null;
  selected: string | null;
  selectedEdge: string | null;
  busy: boolean;
  counts: { nodes: number; edges: number; groups: number };
  edgeCounts: EdgeCount[] | null;
  onSelect: (id: string | null) => void;
  onSelectEdge: (id: string) => void;
  onExpand: (id: string) => void;
  onToggle: (id: string) => void;
  onExpandEdge: (id: string, c: EdgeCount) => void;
  onHide: (id: string) => void;
  /** No WebGL 2 here: the page offers the table instead. */
  onUnsupported: () => void;
  apiRef: React.MutableRefObject<CanvasApi | null>;
}

export function GraphCanvas(props: Props) {
  const { graph, version, moving, movingFrom, selected, selectedEdge, onSelectEdge, busy, counts, edgeCounts, onSelect, onExpand, onToggle, onExpandEdge, onHide, onUnsupported, apiRef } = props;
  const { t } = useTranslation();
  const { appearance } = useThemeAppearance();
  const host = useRef<HTMLDivElement>(null);
  const renderer = useRef<Renderer | null>(null);
  const [menu, setMenu] = useState<{ id: string; x: number; y: number } | null>(null);
  const [hover, setHover] = useState<{ id: string; x: number; y: number } | null>(null);
  const [supported] = useState(hasWebgl2);
  const findInput = useRef<HTMLInputElement>(null);
  const closeMenu = useCallback(() => setMenu(null), []);
  const getRenderer = useCallback(() => renderer.current, []);
  const onFound = useCallback((found: { nodes: string[]; edges: string[] } | null) => renderer.current?.setFound(found), []);
  const onGo = useCallback((m: Match) => {
    if (m.kind === 'node') {
      onSelect(m.id);
      renderer.current?.reveal(m.id);
    } else if (graph.hasEdge(m.id)) {
      onSelectEdge(m.id);
      renderer.current?.reveal(graph.source(m.id));
    }
  }, [graph, onSelect, onSelectEdge]);
  const handlers = useRef({ onSelect, onToggle, onSelectEdge });
  useEffect(() => {
    handlers.current = { onSelect, onToggle, onSelectEdge };
  }, [onSelect, onToggle, onSelectEdge]);

  useEffect(() => {
    if (!host.current || !supported) return undefined;
    const r = new Renderer(graph, THEMES[appearance]);
    try {
      r.mount(host.current, {
      onSelect: (id) => { setMenu(null); handlers.current.onSelect(id); },
      onToggle: (id) => { setMenu(null); handlers.current.onToggle(id); },
      onSelectEdge: (id) => { setMenu(null); handlers.current.onSelectEdge(id); },
      onContextMenu: (id, x, y) => { handlers.current.onSelect(id); setMenu({ id, x, y }); },
      onHover: (id, x, y) => setHover(id ? { id, x, y } : null),
      });
    } catch {
      // A GPU that reports WebGL 2 and then fails to give a context: the same as none.
      r.destroy();
      onUnsupported();
      return undefined;
    }
    renderer.current = r;
    apiRef.current = { reveal: (id) => r.reveal(id), fit: () => r.fit() };
    return () => {
      r.destroy();
      renderer.current = null;
      apiRef.current = null;
    };
    // The renderer lives as long as the page; theme and data changes are pushed into it below.
  }, [graph]);

  useEffect(() => renderer.current?.setTheme(THEMES[appearance]), [appearance]);
  useEffect(() => renderer.current?.changed(moving, movingFrom), [version, moving, movingFrom]);
  useEffect(() => renderer.current?.select(selected), [selected]);
  useEffect(() => renderer.current?.selectEdge(selectedEdge), [selectedEdge]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const mod = e.ctrlKey || e.metaKey;
      // Ctrl (Cmd) + F finds in the graph while the explorer is open: the page's own find cannot see a canvas.
      if (mod && e.key.toLowerCase() === 'f' && findInput.current) {
        e.preventDefault();
        findInput.current.focus();
        findInput.current.select();
        return;
      }
      if (target && (/^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName) || target.closest('[role="menu"]'))) return;
      if (e.key === '/' && findInput.current) {
        e.preventDefault();
        findInput.current.focus();
        return;
      }
      // Ctrl (Cmd) with plus, minus or 0 zooms the graph instead of the page while the explorer is open.
      if (mod && ['+', '=', '-', '0'].includes(e.key)) {
        e.preventDefault();
        if (e.key === '0') renderer.current?.fit();
        else renderer.current?.zoom(e.key === '-' ? -1 : 1);
        return;
      }
      if (mod || e.altKey) return;
      if (e.key === 'Escape') { setMenu(null); onSelect(null); }
      else if (e.key === 'f' || e.key === 'F') renderer.current?.fit();
      else if (e.key === 'Enter' && selected) onExpand(selected);
      else if ((e.key === 'Delete' || e.key === 'Backspace') && selected) onHide(selected);
      else if (e.key === '+' || e.key === '=') renderer.current?.zoom(1);
      else if (e.key === '-') renderer.current?.zoom(-1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [selected, onExpand, onHide, onSelect]);

  const legend = useMemo(() => {
    const seen = new Map<string, { colour: string; n: number }>();
    graph.forEachNode((_, a) => {
      if (a.kind !== 'node') return;
      const cur = seen.get(a.collection);
      seen.set(a.collection, { colour: a.color, n: (cur?.n ?? 0) + 1 });
    });
    return [...seen.entries()]
      .sort((x, y) => y[1].n - x[1].n)
      .slice(0, 10)
      .map(([name, { colour, n }]) => ({ key: name, label: name, colour, count: n }));
  }, [graph, version]);

  const empty = counts.nodes === 0;

  if (!supported) {
    return (
      <EmptyState
        icon={<MaterialIcon name="hide_image" size={40} color="var(--text-secondary)" />}
        title={t('dataExplorer.canvas.noWebglTitle')}
        description={t('dataExplorer.canvas.noWebglBody')}
        action={<Button onClick={onUnsupported}>{t('dataExplorer.canvas.openTable')}</Button>}
        style={{ height: '100%' }}
      />
    );
  }

  const menuItems = (id: string): NodeMenuItem[] => {
    const choose = (run: () => void) => () => { run(); setMenu(null); };
    const group = id.startsWith('group:');
    return [
      { key: 'expand', icon: 'unfold_more', label: t(group ? 'dataExplorer.inspector.loadMore' : 'dataExplorer.inspector.expandAll'), onClick: choose(() => onExpand(id)) },
      ...((selected === id && edgeCounts) || []).slice(0, 8).map((c) => ({
        key: `${c.edgeCollection}:${c.direction}`,
        icon: c.direction === 'out' ? 'arrow_forward' : 'arrow_back',
        label: `${c.edgeCollection} (${c.count.toLocaleString()}${c.capped ? '+' : ''})`,
        onClick: choose(() => onExpandEdge(id, c)),
        indent: true,
      })),
      ...(group ? [] : [{ key: 'focus', icon: 'center_focus_strong', label: t('dataExplorer.inspector.focus'), onClick: choose(() => renderer.current?.reveal(id)) }]),
      { key: 'hide', icon: 'visibility_off', label: t('dataExplorer.inspector.hide'), onClick: choose(() => onHide(id)) },
    ];
  };

  return (
    <Box style={{ position: 'relative', height: '100%', minHeight: 0, background: 'var(--color-background)' }}>
      <div
        ref={host}
        aria-label={t('dataExplorer.canvas.label', { nodes: counts.nodes, edges: counts.edges })}
        role="img"
        style={{
          position: 'absolute', inset: 0,
          backgroundImage: 'radial-gradient(var(--gray-a4) 1px, transparent 1px)', backgroundSize: '22px 22px',
        }}
        onContextMenu={(e) => e.preventDefault()}
      />

      {empty ? (
        <EmptyState
          icon={<MaterialIcon name="scatter_plot" size={40} color="var(--text-secondary)" />}
          title={t('dataExplorer.canvas.emptyTitle')}
          description={t('dataExplorer.canvas.emptyBody')}
          style={{ position: 'absolute', inset: 0, pointerEvents: 'none' }}
        />
      ) : null}

      {!empty ? (
        <Box style={{ position: 'absolute', left: 12, top: 12, right: 64 }}>
          <FindBar ref={findInput} graph={graph} version={version} onFound={onFound} onGo={onGo} />
        </Box>
      ) : null}

      <CanvasTools>
        <CanvasTool icon="add" label={t('dataExplorer.canvas.zoomIn')} onClick={() => renderer.current?.zoom(1)} />
        <CanvasTool icon="remove" label={t('dataExplorer.canvas.zoomOut')} onClick={() => renderer.current?.zoom(-1)} />
        <CanvasTool icon="fit_screen" label={t('dataExplorer.canvas.fit')} onClick={() => renderer.current?.fit()} />
        <CanvasTool icon="bubble_chart" label={t('dataExplorer.canvas.relayout')} onClick={() => renderer.current?.relayout()} disabled={empty} />
      </CanvasTools>

      <CanvasFooter>
        <LegendCard items={legend} />
        <CanvasStatus
          busy={busy}
          nodes={counts.nodes}
          edges={counts.edges}
          note={counts.nodes > LARGE_VIEW ? (
            <Tooltip content={t('dataExplorer.canvas.largeHint')}>
              <Text size="1" style={{ color: 'var(--amber-11)' }}>{t('dataExplorer.canvas.large')}</Text>
            </Tooltip>
          ) : null}
          keys={[
            { keys: ['2×click'], does: t('dataExplorer.canvas.keys.toggle') },
            { keys: ['Enter'], does: t('dataExplorer.canvas.keys.expand') },
            { keys: ['Del'], does: t('dataExplorer.canvas.keys.hide') },
            { keys: ['F'], does: t('dataExplorer.canvas.keys.fit') },
            { keys: ['Ctrl F', '/'], does: t('dataExplorer.canvas.keys.find') },
            { keys: ['[', ']'], does: t('dataExplorer.canvas.keys.panels') },
            { keys: ['Esc'], does: t('dataExplorer.canvas.keys.clear') },
          ]}
        />
      </CanvasFooter>

      {hover && !menu && graph.hasNode(hover.id) ? <HoverCard graph={graph} id={hover.id} x={hover.x} y={hover.y} getRenderer={getRenderer} /> : null}

      {menu && graph.hasNode(menu.id) ? (
        <NodeMenu x={menu.x} y={menu.y} label={graph.getNodeAttribute(menu.id, 'label')} items={menuItems(menu.id)} onClose={closeMenu} />
      ) : null}
    </Box>
  );
}

/** What the pointer is over, at a glance; the inspector has the rest. */
function HoverCard({ graph, id, x, y, getRenderer }: {
  graph: ExplorerGraph; id: string; x: number; y: number; getRenderer: () => Renderer | null;
}) {
  const { t } = useTranslation();
  const a = graph.getNodeAttributes(id);
  const group = a.kind === 'group';
  return (
    <FollowCard id={id} getEngine={getRenderer} from={{ x, y }}>
      <Flex align="center" gap="2">
        <span aria-hidden="true" style={{ width: 9, height: 9, borderRadius: '50%', background: a.color, flexShrink: 0 }} />
        <Text size="1" color="gray">{group ? t('dataExplorer.inspector.group') : a.collection}</Text>
      </Flex>
      <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere' }}>{a.label}</Text>
      {!group ? (
        <Text size="1" color="gray" style={{ fontFamily: 'var(--code-font-family)', overflowWrap: 'anywhere' }}>
          {id.slice(a.collection.length + 1)} · {t('dataExplorer.canvas.inView', { n: graph.degree(id) })}
        </Text>
      ) : null}
    </FollowCard>
  );
}
