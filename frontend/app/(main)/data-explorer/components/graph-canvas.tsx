'use client';

import { type CSSProperties, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Box, Button, Card, Flex, IconButton, Kbd, Spinner, Text, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useThemeAppearance } from '@/app/components/theme-provider';
import type { ExplorerGraph } from '../engine/model';
import { hasWebgl2, LARGE_VIEW, Renderer, type Theme } from '../engine/renderer';
import type { EdgeCount } from '../types';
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
      if (target && /^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName)) return;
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
    return [...seen.entries()].sort((x, y) => y[1].n - x[1].n).slice(0, 10);
  }, [graph, version]);

  const empty = counts.nodes === 0;

  if (!supported) {
    return (
      <Flex direction="column" align="center" justify="center" gap="3" style={{ height: '100%', padding: 24, textAlign: 'center' }}>
        <MaterialIcon name="hide_image" size={36} color="var(--gray-11)" />
        <Text size="3" weight="medium">{t('dataExplorer.canvas.noWebglTitle')}</Text>
        <Text size="2" color="gray" style={{ maxWidth: 420 }}>{t('dataExplorer.canvas.noWebglBody')}</Text>
        <Button onClick={onUnsupported}>{t('dataExplorer.canvas.openTable')}</Button>
      </Flex>
    );
  }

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
        <Flex direction="column" align="center" justify="center" gap="2" style={{ position: 'absolute', inset: 0, pointerEvents: 'none', textAlign: 'center', padding: 24 }}>
          <MaterialIcon name="scatter_plot" size={40} color="var(--gray-11)" />
          <Text size="3" weight="medium">{t('dataExplorer.canvas.emptyTitle')}</Text>
          <Text size="2" color="gray" style={{ maxWidth: 380 }}>{t('dataExplorer.canvas.emptyBody')}</Text>
        </Flex>
      ) : null}

      {!empty ? (
        <Box style={{ position: 'absolute', left: 12, top: 12, right: 64 }}>
          <FindBar ref={findInput} graph={graph} version={version} onFound={onFound} onGo={onGo} />
        </Box>
      ) : null}

      <Flex direction="column" gap="1" style={{ position: 'absolute', right: 12, top: 12 }}>
        <Card size="1" style={{ padding: 4 }}>
          <Flex direction="column" gap="1">
            <Tool icon="add" label={t('dataExplorer.canvas.zoomIn')} onClick={() => renderer.current?.zoom(1)} />
            <Tool icon="remove" label={t('dataExplorer.canvas.zoomOut')} onClick={() => renderer.current?.zoom(-1)} />
            <Tool icon="fit_screen" label={t('dataExplorer.canvas.fit')} onClick={() => renderer.current?.fit()} />
            <Tool icon="bubble_chart" label={t('dataExplorer.canvas.relayout')} onClick={() => renderer.current?.relayout()} disabled={empty} />
          </Flex>
        </Card>
      </Flex>

      <Flex align="end" justify="between" gap="2" wrap="wrap" style={{ position: 'absolute', left: 12, right: 12, bottom: 12, pointerEvents: 'none' }}>
        {legend.length ? (
          <Card size="1" style={{ pointerEvents: 'auto', maxWidth: 'min(520px, 100%)' }}>
            <Flex gap="3" wrap="wrap">
              {legend.map(([name, { colour, n }]) => (
                <Flex key={name} align="center" gap="1">
                  <span aria-hidden style={{ width: 8, height: 8, borderRadius: '50%', background: colour }} />
                  <Text size="1">{name}</Text>
                  <Text size="1" color="gray">{n.toLocaleString()}</Text>
                </Flex>
              ))}
            </Flex>
          </Card>
        ) : <span />}
        <Card size="1" style={{ pointerEvents: 'auto' }}>
          <Flex align="center" gap="3">
            {busy ? <Spinner size="1" /> : null}
            <Text size="1" color="gray" style={{ fontVariantNumeric: 'tabular-nums' }}>
              {t('dataExplorer.canvas.counts', { nodes: counts.nodes.toLocaleString(), edges: counts.edges.toLocaleString() })}
            </Text>
            {counts.nodes > LARGE_VIEW ? (
              <Tooltip content={t('dataExplorer.canvas.largeHint')}>
                <Text size="1" style={{ color: 'var(--amber-11)' }}>{t('dataExplorer.canvas.large')}</Text>
              </Tooltip>
            ) : null}
            <Tooltip content={<Flex direction="column" gap="1">
              <Text size="1"><Kbd>2×click</Kbd> {t('dataExplorer.canvas.keys.toggle')}</Text>
              <Text size="1"><Kbd>Enter</Kbd> {t('dataExplorer.canvas.keys.expand')}</Text>
              <Text size="1"><Kbd>Del</Kbd> {t('dataExplorer.canvas.keys.hide')}</Text>
              <Text size="1"><Kbd>F</Kbd> {t('dataExplorer.canvas.keys.fit')}</Text>
              <Text size="1"><Kbd>Ctrl F</Kbd> <Kbd>/</Kbd> {t('dataExplorer.canvas.keys.find')}</Text>
              <Text size="1"><Kbd>[</Kbd> <Kbd>]</Kbd> {t('dataExplorer.canvas.keys.panels')}</Text>
              <Text size="1"><Kbd>Esc</Kbd> {t('dataExplorer.canvas.keys.clear')}</Text>
            </Flex>}>
              <IconButton size="1" variant="ghost" color="gray" aria-label={t('dataExplorer.canvas.keys.title')}>
                <MaterialIcon name="keyboard" size={14} />
              </IconButton>
            </Tooltip>
          </Flex>
        </Card>
      </Flex>

      {hover && !menu && graph.hasNode(hover.id) ? <HoverCard graph={graph} id={hover.id} x={hover.x} y={hover.y} getRenderer={getRenderer} /> : null}

      {menu ? (
        <ContextMenu
          x={menu.x}
          y={menu.y}
          group={menu.id.startsWith('group:')}
          edgeCounts={selected === menu.id ? edgeCounts : null}
          onClose={() => setMenu(null)}
          onExpand={() => { onExpand(menu.id); setMenu(null); }}
          onExpandEdge={(c) => { onExpandEdge(menu.id, c); setMenu(null); }}
          onHide={() => { onHide(menu.id); setMenu(null); }}
          onFocus={() => { renderer.current?.reveal(menu.id); setMenu(null); }}
        />
      ) : null}
    </Box>
  );
}

/**
 * What the pointer is over, at a glance; the inspector has the rest. It sits beside the node and follows it on every drawn
 * frame (a drag, the zoom, a settle), switching sides near the canvas edge; (x, y), the pointer, is only its first place.
 */
function HoverCard({ graph, id, x, y, getRenderer }: {
  graph: ExplorerGraph; id: string; x: number; y: number; getRenderer: () => Renderer | null;
}) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDivElement>(null);
  const a = graph.getNodeAttributes(id);
  const group = a.kind === 'group';
  useLayoutEffect(() => {
    const renderer = getRenderer();
    const place = () => {
      const el = ref.current;
      if (!el) return;
      const at = renderer?.screenPosition(id);
      if (!at) {
        el.style.transform = `translate(${x + 14}px, ${y + 14}px)`;
        return;
      }
      const w = el.offsetWidth;
      const h = el.offsetHeight;
      const width = el.parentElement?.clientWidth ?? Infinity;
      const height = el.parentElement?.clientHeight ?? Infinity;
      const gap = at.r + 10;
      let left = at.x + gap;
      if (left + w > width - 8) left = Math.max(8, at.x - gap - w);
      const top = Math.max(8, Math.min(at.y - h / 2, height - h - 8));
      el.style.transform = `translate(${Math.round(left)}px, ${Math.round(top)}px)`;
    };
    place();
    return renderer?.onFrame(place);
  }, [getRenderer, id, x, y]);
  return (
    <Card
      ref={ref}
      size="1"
      style={{
        // No transform here: the layout effect owns it, and a re-render must not put the card back at the pointer.
        position: 'absolute', left: 0, top: 0, zIndex: 4,
        pointerEvents: 'none', maxWidth: 280, boxShadow: 'var(--shadow-3)', padding: '8px 10px',
      }}
    >
      <Flex direction="column" gap="1">
        <Flex align="center" gap="2">
          <span aria-hidden style={{ width: 9, height: 9, borderRadius: '50%', background: a.color, flexShrink: 0 }} />
          <Text size="1" color="gray">{group ? t('dataExplorer.inspector.group') : a.collection}</Text>
        </Flex>
        <Text size="2" weight="medium" style={{ overflowWrap: 'anywhere' }}>{a.label}</Text>
        {!group ? (
          <Text size="1" color="gray" style={{ fontFamily: 'var(--code-font-family)', overflowWrap: 'anywhere' }}>
            {id.slice(a.collection.length + 1)} · {t('dataExplorer.canvas.inView', { n: graph.degree(id) })}
          </Text>
        ) : null}
      </Flex>
    </Card>
  );
}

function Tool({ icon, label, onClick, disabled }: { icon: string; label: string; onClick: () => void; disabled?: boolean }) {
  return (
    <Tooltip content={label} side="left">
      <IconButton size="2" variant="ghost" color="gray" aria-label={label} onClick={onClick} disabled={disabled}>
        <MaterialIcon name={icon} size={18} />
      </IconButton>
    </Tooltip>
  );
}

function ContextMenu({ x, y, group, edgeCounts, onClose, onExpand, onExpandEdge, onHide, onFocus }: {
  x: number; y: number; group: boolean; edgeCounts: EdgeCount[] | null; onClose: () => void; onExpand: () => void;
  onExpandEdge: (c: EdgeCount) => void; onHide: () => void; onFocus: () => void;
}) {
  const { t } = useTranslation();
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const away = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) onClose(); };
    window.addEventListener('mousedown', away);
    return () => window.removeEventListener('mousedown', away);
  }, [onClose]);
  return (
    <Card ref={ref} size="1" role="menu" className="menu-in" style={{ ...({ '--menu-origin': 'top left' } as CSSProperties), position: 'absolute', left: x, top: y, minWidth: 200, padding: 4, zIndex: 5, boxShadow: 'var(--shadow-4)' }}>
      <Flex direction="column">
        <MenuItem icon="unfold_more" label={group ? t('dataExplorer.inspector.loadMore') : t('dataExplorer.inspector.expandAll')} onClick={onExpand} />
        {(edgeCounts ?? []).slice(0, 8).map((c) => (
          <MenuItem key={`${c.edgeCollection}:${c.direction}`} icon={c.direction === 'out' ? 'arrow_forward' : 'arrow_back'}
                    label={`${c.edgeCollection} (${c.count.toLocaleString()}${c.capped ? '+' : ''})`} onClick={() => onExpandEdge(c)} indent />
        ))}
        {!group ? <MenuItem icon="center_focus_strong" label={t('dataExplorer.inspector.focus')} onClick={onFocus} /> : null}
        <MenuItem icon="visibility_off" label={t('dataExplorer.inspector.hide')} onClick={onHide} />
      </Flex>
    </Card>
  );
}

function MenuItem({ icon, label, onClick, indent }: { icon: string; label: string; onClick: () => void; indent?: boolean }) {
  const [hover, setHover] = useState(false);
  return (
    <button
      type="button"
      role="menuitem"
      onClick={onClick}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      style={{
        all: 'unset', boxSizing: 'border-box', display: 'flex', alignItems: 'center', gap: 8, minHeight: 32,
        padding: `4px 8px 4px ${indent ? 24 : 8}px`, borderRadius: 'var(--radius-2)', cursor: 'pointer',
        background: hover ? 'var(--accent-a3)' : 'transparent', fontSize: 'var(--font-size-2)', color: 'var(--gray-12)',
      }}
    >
      <MaterialIcon name={icon} size={16} color="var(--gray-11)" />
      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{label}</span>
    </button>
  );
}
