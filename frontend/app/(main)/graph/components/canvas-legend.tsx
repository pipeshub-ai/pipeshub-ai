'use client';

import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { LegendCard } from '@/app/(main)/data-explorer/components/canvas-chrome';
import { drawnKind, nodeColour } from '../engine/colours';
import { kindWord } from '../model/families';
import type { GraphModel } from '../model/graph-model';
import type { GraphNode } from '../types';

/** The kinds in view and their colours. */
export function CanvasLegend({ model }: { model: GraphModel }) {
  const { t } = useTranslation();
  const items = useMemo(() => {
    // One entry per drawn kind; a knowledge item's kind is its type in its own system, so a space and a ticket are listed apart.
    const seen = new Map<string, { n: number; sample: GraphNode }>();
    for (const node of Object.values(model.nodes)) {
      const kind = drawnKind(node);
      const entry = seen.get(kind);
      if (entry) entry.n += 1;
      else seen.set(kind, { n: 1, sample: node });
    }
    return [...seen.entries()]
      .sort((a, b) => b[1].n - a[1].n)
      .slice(0, 8)
      .map(([kind, { n, sample }]) => ({ key: kind, label: kindWord(t, sample) ?? kind, colour: nodeColour(kind), count: n }));
  }, [model.nodes, t]);
  return <LegendCard items={items} />;
}
