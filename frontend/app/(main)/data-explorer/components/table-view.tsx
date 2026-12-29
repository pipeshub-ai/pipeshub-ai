'use client';

import { useMemo, useRef, useState } from 'react';
import { Box, Flex, SegmentedControl, Text } from '@radix-ui/themes';
import { useVirtualizer } from '@tanstack/react-virtual';
import { useTranslation } from 'react-i18next';
import { EmptyState } from '@/app/components/ui/empty-state';
import { colourFor } from '../engine/palette';
import type { ExplorerGraph } from '../engine/model';

interface Props {
  graph: ExplorerGraph;
  version: number;
  selected: string | null;
  selectedEdge: string | null;
  onSelect: (id: string) => void;
  onSelectEdge: (id: string) => void;
}

interface Row {
  id: string;
  edge?: boolean;
  a: string;
  b: string;
  c: string;
  colour: string;
}

const ROW = 34;

/** Every node or edge in the view as rows; virtualised, so a view of 50,000 nodes scrolls as smoothly as one of 50. */
export function TableView({ graph, version, selected, selectedEdge, onSelect, onSelectEdge }: Props) {
  const { t } = useTranslation();
  const [kind, setKind] = useState<'nodes' | 'edges'>('nodes');
  const rows = useMemo<Row[]>(() => {
    const out: Row[] = [];
    if (kind === 'nodes') {
      graph.forEachNode((id, a) => {
        if (a.kind === 'node') out.push({ id, a: a.collection, b: a.label, c: id.slice(a.collection.length + 1), colour: a.color });
      });
    } else {
      graph.forEachEdge((id, a, from, to) => {
        if (!id.endsWith(':edge')) {
          out.push({ id, edge: true, a: a.collection, b: graph.getNodeAttribute(from, 'label'), c: graph.getNodeAttribute(to, 'label'), colour: colourFor(a.collection) });
        }
      });
    }
    return out;
    // version changes whenever the graph does
  }, [graph, kind, version]);

  const parent = useRef<HTMLDivElement>(null);
  const v = useVirtualizer({ count: rows.length, getScrollElement: () => parent.current, estimateSize: () => ROW, overscan: 12 });
  const head = kind === 'nodes'
    ? [t('dataExplorer.table.collection'), t('dataExplorer.table.label'), t('dataExplorer.table.key')]
    : [t('dataExplorer.table.edge'), t('dataExplorer.table.from'), t('dataExplorer.table.to')];

  return (
    <Flex direction="column" style={{ height: '100%', minHeight: 0 }}>
      <Flex align="center" justify="between" px="3" py="2" gap="3">
        <SegmentedControl.Root size="1" value={kind} onValueChange={(x) => setKind(x as 'nodes' | 'edges')}>
          <SegmentedControl.Item value="nodes">{t('dataExplorer.table.nodes')}</SegmentedControl.Item>
          <SegmentedControl.Item value="edges">{t('dataExplorer.table.edges')}</SegmentedControl.Item>
        </SegmentedControl.Root>
        <Text size="1" color="gray" className="figures">{t('dataExplorer.table.rows', { n: rows.length.toLocaleString() })}</Text>
      </Flex>
      <Grid head={head} />
      <Box ref={parent} style={{ flex: 1, minHeight: 0, overflow: 'auto' }} role="grid" aria-rowcount={rows.length}>
        {rows.length === 0 ? (
          <EmptyState title={t('dataExplorer.table.empty')} style={{ height: '100%' }} />
        ) : null}
        <div style={{ height: v.getTotalSize(), position: 'relative' }}>
          {v.getVirtualItems().map((item) => {
            const r = rows[item.index];
            const active = r.edge ? r.id === selectedEdge : r.id === selected;
            const open = () => (r.edge ? onSelectEdge(r.id) : onSelect(r.id));
            return (
              <div
                key={item.key}
                role="row"
                aria-selected={active}
                tabIndex={0}
                className="hover-fill focus-ring-inset"
                onClick={open}
                onKeyDown={(e) => { if (e.key === 'Enter') open(); }}
                style={{
                  position: 'absolute', top: 0, left: 0, right: 0, height: ROW, transform: `translateY(${item.start}px)`,
                  display: 'grid', gridTemplateColumns: '1fr 2fr 2fr', alignItems: 'center', gap: 12, padding: '0 12px',
                  cursor: 'pointer', borderBottom: '1px solid var(--gray-a3)',
                  background: active ? 'var(--accent-a3)' : item.index % 2 ? 'var(--gray-a2)' : 'transparent',
                }}
              >
                <Flex align="center" gap="2" style={{ minWidth: 0 }}>
                  <span aria-hidden style={{ width: 8, height: 8, borderRadius: '50%', background: r.colour, flexShrink: 0 }} />
                  <Text size="1" truncate>{r.a}</Text>
                </Flex>
                <Text size="1" truncate>{r.b}</Text>
                <Text size="1" color="gray" truncate style={{ fontFamily: 'var(--code-font-family)' }}>{r.c}</Text>
              </div>
            );
          })}
        </div>
      </Box>
    </Flex>
  );
}

function Grid({ head }: { head: string[] }) {
  return (
    <div role="row" style={{ display: 'grid', gridTemplateColumns: '1fr 2fr 2fr', gap: 12, padding: '6px 12px', borderBottom: '1px solid var(--gray-a5)', background: 'var(--gray-a2)' }}>
      {head.map((h) => <Text key={h} role="columnheader" size="1" weight="bold" color="gray">{h}</Text>)}
    </div>
  );
}
