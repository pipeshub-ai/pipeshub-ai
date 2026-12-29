'use client';

import type { ReactNode } from 'react';
import { Flex, Kbd, Spinner, Text, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { Card } from '@/app/components/ui/card';
import { IconButton } from '@/app/components/ui/icon-button';

/** What stands over a graph's canvas: its tools, its legend and its count. The data explorer and the graph page share it. */

/** The column of canvas tools at the top right. */
export function CanvasTools({ children }: { children: ReactNode }) {
  return (
    <Card padding="none" style={{ position: 'absolute', right: 12, top: 12, zIndex: 3 }}>
      <Flex direction="column" gap="1" p="1">{children}</Flex>
    </Card>
  );
}

export function CanvasTool({ icon, label, onClick, disabled }: { icon: string; label: string; onClick: () => void; disabled?: boolean }) {
  return (
    <Tooltip content={label} side="left">
      <IconButton size="md" icon={icon} aria-label={label} onClick={onClick} disabled={disabled} />
    </Tooltip>
  );
}

/** The bottom edge of the canvas: the legend on the left, the count on the right. The picture between them stays reachable. */
export function CanvasFooter({ children }: { children: ReactNode }) {
  return (
    <Flex align="end" justify="between" gap="2" wrap="wrap" style={{ position: 'absolute', left: 12, right: 12, bottom: 12, pointerEvents: 'none', zIndex: 3 }}>
      {children}
    </Flex>
  );
}

export interface LegendItem {
  key: string;
  label: string;
  colour: string;
  count: number;
}

/** What is in view and the colour it is drawn in, quiet and small: it reads what the discs are. */
export function LegendCard({ items }: { items: LegendItem[] }) {
  const { i18n } = useTranslation();
  if (items.length === 0) return <span />;
  return (
    <Card padding="none" style={{ pointerEvents: 'auto', maxWidth: 'min(520px, 100%)' }}>
      <Flex gap="3" wrap="wrap" px="3" py="2">
        {items.map((item) => (
          <Flex key={item.key} align="center" gap="1">
            <span aria-hidden="true" style={{ width: 8, height: 8, borderRadius: '50%', background: item.colour }} />
            <Text size="1">{item.label}</Text>
            <Text size="1" color="gray" className="figures">{item.count.toLocaleString(i18n.language)}</Text>
          </Flex>
        ))}
      </Flex>
    </Card>
  );
}

/** How much is drawn, a mark while more is read, and the keys that work on the canvas. */
export function CanvasStatus({ busy, nodes, edges, note, keys }: {
  busy: boolean;
  nodes: number;
  edges: number;
  note?: ReactNode;
  keys: { keys: string[]; does: string }[];
}) {
  const { t, i18n } = useTranslation();
  return (
    <Card padding="none" style={{ pointerEvents: 'auto' }}>
      <Flex align="center" gap="3" pl="3" pr="1" py="1">
        {busy ? <Spinner size="1" /> : null}
        <Text size="1" color="gray" className="figures">
          {t('dataExplorer.canvas.counts', { nodes: nodes.toLocaleString(i18n.language), edges: edges.toLocaleString(i18n.language) })}
        </Text>
        {note}
        <Tooltip
          content={
            <Flex direction="column" gap="1">
              {keys.map((entry) => (
                <Text key={entry.does} size="1">{entry.keys.map((key) => <Kbd key={key} mr="1">{key}</Kbd>)}{entry.does}</Text>
              ))}
            </Flex>
          }
        >
          <IconButton icon="keyboard" aria-label={t('dataExplorer.canvas.keys.title')} />
        </Tooltip>
      </Flex>
    </Card>
  );
}
