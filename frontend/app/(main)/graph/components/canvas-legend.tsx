'use client';

import { useMemo } from 'react';
import { Badge, Card, Flex, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { drawnKind, nodeColour } from '../engine/colours';
import { kindWord } from '../model/families';
import type { GraphModel } from '../model/graph-model';
import type { GraphNode } from '../types';

/** The kinds in view and their colours, quiet and small, as the data explorer's legend is: it reads what the discs are. */
export function CanvasLegend({ model }: { model: GraphModel }) {
  const { t, i18n } = useTranslation();
  const kinds = useMemo(() => {
    // One entry per drawn kind; a knowledge item's kind is its type in its own system, so a space and a ticket are listed apart.
    const seen = new Map<string, { n: number; sample: GraphNode }>();
    for (const node of Object.values(model.nodes)) {
      const kind = drawnKind(node);
      const entry = seen.get(kind);
      if (entry) entry.n += 1;
      else seen.set(kind, { n: 1, sample: node });
    }
    return [...seen.entries()].sort((a, b) => b[1].n - a[1].n).slice(0, 8);
  }, [model.nodes]);
  if (kinds.length === 0) return null;
  return (
    <Card size="1" style={{ pointerEvents: 'auto', maxWidth: 'min(520px, 100%)' }}>
      <Flex gap="3" wrap="wrap">
        {kinds.map(([kind, { n, sample }]) => (
          <Flex key={kind} align="center" gap="1">
            <span aria-hidden="true" style={{ width: 8, height: 8, borderRadius: '50%', background: nodeColour(kind) }} />
            <Text size="1">{kindWord(t, sample) ?? kind}</Text>
            <Badge size="1" variant="soft" color="gray" style={{ fontVariantNumeric: 'tabular-nums' }}>{n.toLocaleString(i18n.language)}</Badge>
          </Flex>
        ))}
      </Flex>
    </Card>
  );
}
