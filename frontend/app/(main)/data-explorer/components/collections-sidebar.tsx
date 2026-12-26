'use client';

import { useMemo, useState } from 'react';
import { Box, Flex, ScrollArea, Text, TextField } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { FoldButton } from './fold-button';
import { colourFor } from '../engine/palette';
import type { CollectionCount, GraphSchema } from '../types';

interface Props {
  schema: GraphSchema | null;
  loading: boolean;
  active: string | null;
  onOpen: (collection: string) => void;
  onRefresh: () => void;
  /** Folds the panel to its edge strip; absent where the panel cannot fold. */
  onFold?: () => void;
}

function formatCount(c: CollectionCount): string {
  return `${c.count.toLocaleString()}${c.capped ? '+' : ''}`;
}

/** The org's collections with their counts, like a database browser's tree: click one to load a sample of it. */
export function CollectionsSidebar({ schema, loading, active, onOpen, onRefresh, onFold }: Props) {
  const { t } = useTranslation();
  const [filter, setFilter] = useState('');
  const match = (c: CollectionCount) => c.name.toLowerCase().includes(filter.trim().toLowerCase());
  const nodes = useMemo(() => (schema?.nodeCollections ?? []).filter(match), [schema, filter]);
  const edges = useMemo(() => (schema?.edgeCollections ?? []).filter(match), [schema, filter]);

  return (
    <Flex direction="column" style={{ height: '100%', minHeight: 0 }}>
      <Flex align="center" justify="between" px="3" pt="3" pb="2">
        <Text size="1" weight="medium" color="gray">
          {t('dataExplorer.sidebar.title')}
        </Text>
        <Flex align="center" gap="1">
        {onFold ? <FoldButton side="left" open label={t('dataExplorer.panels.hideCollections')} onClick={onFold} /> : null}
        <button
          type="button"
          onClick={onRefresh}
          aria-label={t('dataExplorer.sidebar.refresh')}
          title={t('dataExplorer.sidebar.refresh')}
          style={{ all: 'unset', cursor: 'pointer', display: 'flex', padding: 4, borderRadius: 'var(--radius-2)' }}
        >
          <MaterialIcon name="refresh" size={16} color="var(--gray-11)" />
        </button>
        </Flex>
      </Flex>
      <Box px="3" pb="2">
        <TextField.Root
          size="1"
          placeholder={t('dataExplorer.sidebar.filter')}
          aria-label={t('dataExplorer.sidebar.filter')}
          value={filter}
          onChange={(e) => setFilter(e.target.value)}
        >
          <TextField.Slot><MaterialIcon name="filter_list" size={14} /></TextField.Slot>
        </TextField.Root>
      </Box>
      <ScrollArea type="auto" scrollbars="vertical" style={{ flex: 1, minHeight: 0 }}>
        <Box px="2" pb="3">
          <Section title={t('dataExplorer.sidebar.nodes')} icon="circle">
            {loading && !schema ? <Skeletons /> : null}
            {nodes.map((c) => (
              <Row key={c.name} c={c} active={active === c.name} swatch={colourFor(c.name)} onClick={() => onOpen(c.name)}
                   hint={t('dataExplorer.sidebar.openHint', { name: c.name })} />
            ))}
            {schema && !nodes.length ? <Text as="p" size="1" color="gray" ml="2">{t('dataExplorer.sidebar.none')}</Text> : null}
          </Section>
          <Section title={t('dataExplorer.sidebar.edges')} icon="trending_flat">
            {loading && !schema ? <Skeletons announce={false} /> : null}
            {edges.map((c) => <Row key={c.name} c={c} active={false} edge />)}
            {schema && !edges.length ? <Text as="p" size="1" color="gray" ml="2">{t('dataExplorer.sidebar.none')}</Text> : null}
          </Section>
        </Box>
      </ScrollArea>
    </Flex>
  );
}

function Section({ title, icon, children }: { title: string; icon: string; children: React.ReactNode }) {
  return (
    <Box mt="2">
      <Flex align="center" gap="1" px="2" py="1">
        <MaterialIcon name={icon} size={12} color="var(--gray-11)" />
        <Text size="1" weight="medium" color="gray">{title}</Text>
      </Flex>
      <Flex direction="column" gap="1">{children}</Flex>
    </Box>
  );
}

function Row({ c, active, swatch, edge, onClick, hint }: {
  c: CollectionCount; active: boolean; swatch?: string; edge?: boolean; onClick?: () => void; hint?: string;
}) {
  const [hover, setHover] = useState(false);
  const content = (
    <Flex align="center" justify="between" gap="2" style={{ width: '100%' }}>
      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
        {edge ? (
          <span aria-hidden style={{ width: 12, height: 2, background: 'var(--gray-8)', borderRadius: 1, flexShrink: 0 }} />
        ) : (
          <span aria-hidden style={{ width: 10, height: 10, borderRadius: '50%', background: swatch, flexShrink: 0, boxShadow: '0 0 0 2px var(--color-panel-solid)' }} />
        )}
        <Text size="2" truncate style={{ color: active ? 'var(--accent-11)' : 'var(--gray-12)' }}>{c.name}</Text>
      </Flex>
      <Text size="1" color="gray" style={{ fontVariantNumeric: 'tabular-nums', flexShrink: 0 }}>{formatCount(c)}</Text>
    </Flex>
  );
  const style: React.CSSProperties = {
    all: 'unset', boxSizing: 'border-box', display: 'flex', width: '100%', minHeight: 32, padding: '4px 8px',
    borderRadius: 'var(--radius-2)', transition: 'background 120ms ease',
    background: active ? 'var(--accent-a3)' : hover && onClick ? 'var(--gray-a3)' : 'transparent',
    cursor: onClick ? 'pointer' : 'default',
  };
  return onClick ? (
    <button type="button" style={style} onClick={onClick} title={hint} aria-pressed={active}
            onMouseEnter={() => setHover(true)} onMouseLeave={() => setHover(false)}>
      {content}
    </button>
  ) : (
    <div style={style}>{content}</div>
  );
}

/** Rows at the collection row's 32px height; the second list skips the status the first one gives. */
function Skeletons({ announce = true }: { announce?: boolean }) {
  return <ListSkeleton variant="menu-row" count={4} glyphSize={10} glyphShape="circle" announce={announce} />;
}
