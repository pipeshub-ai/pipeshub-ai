'use client';

import { useState, type ReactNode } from 'react';
import { Box, Code, Flex, ScrollArea, Text } from '@radix-ui/themes';
import { Badge } from '@/app/components/ui/badge';
import { Button } from '@/app/components/ui/button';
import { Card } from '@/app/components/ui/card';
import { CopyButton } from '@/app/components/ui/copy-button';
import { EmptyState } from '@/app/components/ui/empty-state';
import { IconButton } from '@/app/components/ui/icon-button';
import { ListSkeleton } from '@/app/components/ui/list-skeleton';
import { Fold } from '@/app/components/ui/fold';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { FoldButton } from './fold-button';
import { colourFor } from '../engine/palette';
import type { EdgeInfo } from '../controller';
import { REDACTED, type EdgeCount, type NeighbourGroup, type NodeDetail } from '../types';

interface Props {
  /** A selected edge: shown instead of a node. */
  edge: EdgeInfo | null;
  onSelectNode: (id: string) => void;
  selected: string | null;
  detail: NodeDetail | null;
  group: NeighbourGroup | null;
  /** The selected node's neighbour groups still to load. */
  pending: NeighbourGroup[];
  busy: boolean;
  onExpandEdge: (c: EdgeCount) => void;
  onExpandAll: () => void;
  onLoadGroup: (id?: string) => void;
  onHide: () => void;
  onFocus: () => void;
  onClose: () => void;
  /** Folds the panel to its edge strip; absent where the panel cannot fold. */
  onFold?: () => void;
}

/** The selected node: its stored document (secrets masked by the server), and its edges per collection to expand. */
export function Inspector(props: Props) {
  const { edge, onSelectNode, selected, detail, group, pending, busy, onExpandEdge, onExpandAll, onLoadGroup, onHide, onFocus, onClose, onFold } = props;
  const { t } = useTranslation();
  if (edge) return <EdgeView edge={edge} onSelectNode={onSelectNode} onClose={onClose} onFold={onFold} />;
  if (!selected) {
    return (
      <Flex direction="column" style={{ height: '100%', position: 'relative' }}>
        {onFold ? (
          <Box style={{ position: 'absolute', top: 12, right: 12 }}>
            <FoldButton side="right" open label={t('dataExplorer.panels.hideDetails')} onClick={onFold} />
          </Box>
        ) : null}
        <EmptyState icon={<MaterialIcon name="touch_app" size={28} color="var(--text-secondary)" />} title={t('dataExplorer.inspector.empty')} />
      </Flex>
    );
  }
  const node = detail?.node.id === selected ? detail.node : null;
  return (
    <Flex direction="column" style={{ height: '100%', minHeight: 0 }}>
      <Flex align="start" justify="between" gap="2" p="3" style={{ borderBottom: '1px solid var(--gray-a4)' }}>
        <Box style={{ minWidth: 0 }}>
          <Flex align="center" gap="2" mb="1">
            {group ? (
              <Badge>{t('dataExplorer.inspector.group')}</Badge>
            ) : (
              <Badge tone="accent" style={{ background: `${colourFor(selected.split('/')[0])}26`, color: 'var(--text-primary)' }}>
                {selected.split('/')[0]}
              </Badge>
            )}
            {node?.missing ? <Badge tone="warning">{t('dataExplorer.inspector.missing')}</Badge> : null}
          </Flex>
          <Text as="div" size="3" weight="bold" style={{ overflowWrap: 'anywhere' }}>{group ? group.edgeCollection : (node?.label ?? selected)}</Text>
          {!group ? <CopyId id={selected} /> : null}
        </Box>
        <HeaderActions onClose={onClose} onFold={onFold} />
      </Flex>

      <ScrollArea type="auto" scrollbars="vertical" style={{ flex: 1, minHeight: 0 }}>
        <Box p="3">
          {group ? (
            <Flex direction="column" gap="3">
              <Text size="2" color="gray">
                {t('dataExplorer.inspector.groupBody', {
                  loaded: group.loaded.toLocaleString(), total: `${group.total.toLocaleString()}${group.capped ? '+' : ''}`,
                  edge: group.edgeCollection,
                })}
              </Text>
              <Button onClick={() => onLoadGroup()} loading={busy}>{t('dataExplorer.inspector.loadMore')}</Button>
            </Flex>
          ) : (
            <Flex direction="column" gap="4">
              <Flex gap="2" wrap="wrap">
                <Button size="sm" icon="unfold_more" onClick={onExpandAll} loading={busy} disabled={!detail?.edgeCounts.length}>
                  {t('dataExplorer.inspector.expandAll')}
                </Button>
                <Button intent="secondary" size="sm" icon="center_focus_strong" onClick={onFocus}>
                  {t('dataExplorer.inspector.focus')}
                </Button>
                <Button intent="secondary" size="sm" icon="visibility_off" onClick={onHide}>
                  {t('dataExplorer.inspector.hide')}
                </Button>
              </Flex>

              <Box>
                <Text as="div" size="1" weight="medium" color="gray" mb="2">
                  {t('dataExplorer.inspector.edges')}
                </Text>
                {!detail ? <ListSkeleton variant="menu-row" count={2} rowHeight={28} /> : null}
                {detail && !detail.edgeCounts.length ? <Text size="2" color="gray">{t('dataExplorer.inspector.noEdges')}</Text> : null}
                <Flex direction="column" gap="1">
                  {detail?.edgeCounts.map((c) => (
                    <CountRow
                      key={`${c.edgeCollection}:${c.direction}`}
                      icon={<MaterialIcon name={c.direction === 'out' ? 'arrow_forward' : 'arrow_back'} size={14} color="var(--text-secondary)" label={t(`dataExplorer.inspector.${c.direction}`)} />}
                      name={c.edgeCollection}
                      count={`${c.count.toLocaleString()}${c.capped ? '+' : ''}`}
                      action={<Button intent="link" size="sm" onClick={() => onExpandEdge(c)}>{t('dataExplorer.inspector.expand')}</Button>}
                    />
                  ))}
                </Flex>
              </Box>

              {pending.length ? (
                <Box>
                  <Text as="div" size="1" weight="medium" color="gray" mb="2">
                    {t('dataExplorer.inspector.pending')}
                  </Text>
                  <Flex direction="column" gap="1">
                    {pending.map((g) => (
                      <CountRow
                        key={g.id}
                        tone="warning"
                        icon={<MaterialIcon name="workspaces" size={14} color="var(--amber-11)" />}
                        name={g.edgeCollection}
                        count={t('dataExplorer.inspector.pendingCount', { loaded: g.loaded.toLocaleString(), total: `${g.total.toLocaleString()}${g.capped ? '+' : ''}` })}
                        action={<Button intent="link" size="sm" onClick={() => onLoadGroup(g.id)} disabled={busy}>{t('dataExplorer.inspector.loadMore')}</Button>}
                      />
                    ))}
                  </Flex>
                </Box>
              ) : null}

              <Box>
                <Text as="div" size="1" weight="medium" color="gray" mb="2">
                  {t('dataExplorer.inspector.properties')}
                </Text>
                {!node ? <ListSkeleton variant="menu-row" count={5} rowHeight={24} glyphSize={0} /> : node.props ? <Props value={node.props} /> : <Text size="2" color="gray">{t('dataExplorer.inspector.noProps')}</Text>}
              </Box>
            </Flex>
          )}
        </Box>
      </ScrollArea>
    </Flex>
  );
}

/** Fold (to the edge strip) and close (clear the selection), top right of the details. */
function HeaderActions({ onClose, onFold }: { onClose: () => void; onFold?: () => void }) {
  const { t } = useTranslation();
  return (
    <Flex align="center" gap="1" style={{ flexShrink: 0 }}>
      {onFold ? <FoldButton side="right" open label={t('dataExplorer.panels.hideDetails')} onClick={onFold} /> : null}
      <IconButton icon="close" onClick={onClose} aria-label={t('dataExplorer.inspector.close')} />
    </Flex>
  );
}

/** A selected edge: its type, the two nodes it joins (each opens), and its stored properties. */
function EdgeView({ edge, onSelectNode, onClose, onFold }: {
  edge: EdgeInfo; onSelectNode: (id: string) => void; onClose: () => void; onFold?: () => void;
}) {
  const { t } = useTranslation();
  const keys = Object.keys(edge.props).filter((k) => !['_key', '_from', '_to', '_id', '_rev'].includes(k));
  return (
    <Flex direction="column" style={{ height: '100%', minHeight: 0 }}>
      <Flex align="start" justify="between" gap="2" p="3" style={{ borderBottom: '1px solid var(--gray-a4)' }}>
        <Box style={{ minWidth: 0 }}>
          <Flex align="center" gap="2" mb="1">
            <Badge>{t('dataExplorer.inspector.edgeBadge')}</Badge>
          </Flex>
          <Flex align="center" gap="2">
            <MaterialIcon name="trending_flat" size={18} color="var(--accent-11)" />
            <Text as="div" size="3" weight="bold" style={{ overflowWrap: 'anywhere' }}>{edge.collection}</Text>
          </Flex>
        </Box>
        <HeaderActions onClose={onClose} onFold={onFold} />
      </Flex>
      <ScrollArea type="auto" scrollbars="vertical" style={{ flex: 1, minHeight: 0 }}>
        <Flex direction="column" gap="4" p="3">
          <Flex direction="column" gap="2">
            <EndChip title={t('dataExplorer.inspector.from')} id={edge.from} label={edge.fromLabel} onOpen={onSelectNode} />
            <Flex justify="center"><MaterialIcon name="south" size={16} color="var(--text-secondary)" /></Flex>
            <EndChip title={t('dataExplorer.inspector.to')} id={edge.to} label={edge.toLabel} onOpen={onSelectNode} />
          </Flex>
          <Box>
            <Text as="div" size="1" weight="medium" color="gray" mb="2">
              {t('dataExplorer.inspector.properties')}
            </Text>
            {keys.length
              ? <Props value={Object.fromEntries(keys.map((k) => [k, edge.props[k]]))} />
              : <Text size="2" color="gray">{t('dataExplorer.inspector.noProps')}</Text>}
          </Box>
        </Flex>
      </ScrollArea>
    </Flex>
  );
}

function EndChip({ title, id, label, onOpen }: { title: string; id: string; label: string; onOpen: (id: string) => void }) {
  const collection = id.split('/')[0];
  return (
    <Card padding="none" onPress={() => onOpen(id)}>
      <Flex align="center" gap="3" px="3" py="2">
        <span aria-hidden="true" style={{ width: 14, height: 14, borderRadius: '50%', background: colourFor(collection), flexShrink: 0, boxShadow: '0 0 0 2px var(--gray-a4)' }} />
        <Flex direction="column" flexGrow="1" style={{ minWidth: 0 }}>
          <Text size="1" color="gray">{title} · {collection}</Text>
          <Text size="2" weight="medium" truncate>{label}</Text>
        </Flex>
        <MaterialIcon name="chevron_right" size={16} color="var(--text-secondary)" />
      </Flex>
    </Card>
  );
}

function CopyId({ id }: { id: string }) {
  const { t } = useTranslation();
  return (
    <Flex align="center" gap="1" mt="1">
      <Code size="1" variant="ghost" style={{ overflowWrap: 'anywhere' }}>{id}</Code>
      <CopyButton text={id} label={t('dataExplorer.inspector.copyId')} tooltip />
    </Flex>
  );
}

/** One kind of edge, how many there are, and the button that reads them. */
function CountRow({ icon, name, count, action, tone }: { icon: ReactNode; name: string; count: string; action: ReactNode; tone?: 'warning' }) {
  return (
    <Flex align="center" justify="between" gap="2" px="2" py="1"
          style={{ borderRadius: 'var(--radius-2)', background: tone ? 'var(--amber-a2)' : 'var(--gray-a2)' }}>
      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
        {icon}
        <Text size="2" truncate>{name}</Text>
        <Text size="1" color="gray" className="figures" style={{ whiteSpace: 'nowrap' }}>{count}</Text>
      </Flex>
      {action}
    </Flex>
  );
}

/** A stored document as a key/value tree; nested objects fold. */
function Props({ value, depth = 0 }: { value: Record<string, unknown>; depth?: number }) {
  const keys = Object.keys(value).sort();
  return (
    <Flex direction="column" gap="1" style={{ fontSize: 'var(--font-size-1)' }}>
      {keys.map((k) => <Prop key={k} name={k} value={value[k]} depth={depth} />)}
    </Flex>
  );
}

function Prop({ name, value, depth }: { name: string; value: unknown; depth: number }) {
  const { t } = useTranslation();
  const nested = value !== null && typeof value === 'object' && !Array.isArray(value) && !vectorSummary(value);
  const [open, setOpen] = useState(depth < 1);
  if (nested) {
    const obj = value as Record<string, unknown>;
    return (
      <Box>
        <Button type="button" intent="quiet" size="sm" icon={open ? 'expand_more' : 'chevron_right'} onClick={() => setOpen(!open)} aria-expanded={open} style={{ paddingInline: 0 }}>
          {name}
          <Text size="1" color="gray" className="figures">{`{${Object.keys(obj).length}}`}</Text>
        </Button>
        <Fold open={open}><Box pl="4" style={{ borderLeft: '1px solid var(--gray-a4)', marginLeft: 6 }}><Props value={obj} depth={depth + 1} /></Box></Fold>
      </Box>
    );
  }
  return (
    <Flex gap="2" align="start" style={{ minHeight: 20 }}>
      <Text size="1" style={{ color: 'var(--text-secondary)', flex: '0 0 38%', overflowWrap: 'anywhere' }}>{name}</Text>
      <Box style={{ flex: 1, minWidth: 0 }}><Value value={value} redactedLabel={t('dataExplorer.inspector.redacted')} /></Box>
    </Flex>
  );
}

/** The server's summary of an embedding; a stored field that merely happens to be called `vector` is not one. */
function vectorSummary(value: unknown): { dims: number; preview: number[] } | null {
  const v = typeof value === 'object' && value ? (value as { vector?: { dims?: unknown; preview?: unknown } }).vector : undefined;
  return v && typeof v.dims === 'number' && Array.isArray(v.preview) ? (v as { dims: number; preview: number[] }) : null;
}

function Value({ value, redactedLabel }: { value: unknown; redactedLabel: string }) {
  if (value === REDACTED) {
    return (
      <Flex align="center" gap="1">
        <MaterialIcon name="lock" size={12} color="var(--amber-11)" />
        <Text size="1" style={{ color: 'var(--amber-11)' }}>{redactedLabel}</Text>
      </Flex>
    );
  }
  if (value === null || value === undefined) return <Text size="1" color="gray">null</Text>;
  if (typeof value === 'boolean') return <Code size="1" color={value ? 'jade' : 'gray'} variant="soft">{String(value)}</Code>;
  if (typeof value === 'number') {
    const asDate = value > 1e12 && value < 1e13 ? new Date(value).toISOString() : null;
    return (
      <Text size="1" className="figures" title={asDate ?? undefined}>
        {value}{asDate ? <Text color="gray"> · {asDate.slice(0, 19).replace('T', ' ')}</Text> : null}
      </Text>
    );
  }
  const v = vectorSummary(value);
  if (v) {
    return <Text size="1" color="gray">{`vector[${v.dims}] (${v.preview.join(', ')}, …)`}</Text>;
  }
  if (Array.isArray(value)) return <Code size="1" variant="ghost" style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{JSON.stringify(value)}</Code>;
  return <Text size="1" style={{ overflowWrap: 'anywhere', whiteSpace: 'pre-wrap' }}>{String(value)}</Text>;
}
