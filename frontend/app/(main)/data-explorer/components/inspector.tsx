'use client';

import { useState } from 'react';
import { Badge, Box, Button, Code, Flex, IconButton, ScrollArea, Skeleton, Text, Tooltip } from '@radix-ui/themes';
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
      <Flex direction="column" align="center" justify="center" gap="2" style={{ height: '100%', padding: 'var(--space-5)', textAlign: 'center', position: 'relative' }}>
        {onFold ? (
          <Box style={{ position: 'absolute', top: 12, right: 12 }}>
            <FoldButton side="right" open label={t('dataExplorer.panels.hideDetails')} onClick={onFold} />
          </Box>
        ) : null}
        <MaterialIcon name="touch_app" size={28} color="var(--gray-11)" />
        <Text size="2" color="gray">{t('dataExplorer.inspector.empty')}</Text>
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
              <Badge color="gray" variant="soft">{t('dataExplorer.inspector.group')}</Badge>
            ) : (
              <Badge variant="soft" style={{ background: `${colourFor(selected.split('/')[0])}26`, color: 'var(--gray-12)' }}>
                {selected.split('/')[0]}
              </Badge>
            )}
            {node?.missing ? <Badge color="amber">{t('dataExplorer.inspector.missing')}</Badge> : null}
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
                <Button size="1" onClick={onExpandAll} loading={busy} disabled={!detail?.edgeCounts.length}>
                  <MaterialIcon name="unfold_more" size={14} />{t('dataExplorer.inspector.expandAll')}
                </Button>
                <Button size="1" variant="soft" color="gray" onClick={onFocus}>
                  <MaterialIcon name="center_focus_strong" size={14} />{t('dataExplorer.inspector.focus')}
                </Button>
                <Button size="1" variant="soft" color="gray" onClick={onHide}>
                  <MaterialIcon name="visibility_off" size={14} />{t('dataExplorer.inspector.hide')}
                </Button>
              </Flex>

              <Box>
                <Text as="div" size="1" weight="bold" color="gray" mb="2" style={{ textTransform: 'uppercase', letterSpacing: '0.05em' }}>
                  {t('dataExplorer.inspector.edges')}
                </Text>
                {!detail ? <Skeleton height="56px" /> : null}
                {detail && !detail.edgeCounts.length ? <Text size="2" color="gray">{t('dataExplorer.inspector.noEdges')}</Text> : null}
                <Flex direction="column" gap="1">
                  {detail?.edgeCounts.map((c) => (
                    <Flex key={`${c.edgeCollection}:${c.direction}`} align="center" justify="between" gap="2"
                          style={{ padding: '4px 6px', borderRadius: 'var(--radius-2)', background: 'var(--gray-a2)' }}>
                      <Flex align="center" gap="2" style={{ minWidth: 0 }}>
                        <MaterialIcon name={c.direction === 'out' ? 'arrow_forward' : 'arrow_back'} size={14} color="var(--gray-11)"
                                      label={t(`dataExplorer.inspector.${c.direction}`)} />
                        <Text size="2" truncate>{c.edgeCollection}</Text>
                        <Text size="1" color="gray" style={{ fontVariantNumeric: 'tabular-nums' }}>
                          {c.count.toLocaleString()}{c.capped ? '+' : ''}
                        </Text>
                      </Flex>
                      <Button size="1" variant="ghost" onClick={() => onExpandEdge(c)}>{t('dataExplorer.inspector.expand')}</Button>
                    </Flex>
                  ))}
                </Flex>
              </Box>

              {pending.length ? (
                <Box>
                  <Text as="div" size="1" weight="bold" color="gray" mb="2" style={{ textTransform: 'uppercase', letterSpacing: '0.05em' }}>
                    {t('dataExplorer.inspector.pending')}
                  </Text>
                  <Flex direction="column" gap="1">
                    {pending.map((g) => (
                      <Flex key={g.id} align="center" justify="between" gap="2"
                            style={{ padding: '4px 6px', borderRadius: 'var(--radius-2)', background: 'var(--amber-a2)' }}>
                        <Flex align="center" gap="2" style={{ minWidth: 0 }}>
                          <MaterialIcon name="workspaces" size={14} color="var(--amber-11)" />
                          <Text size="2" truncate>{g.edgeCollection}</Text>
                          <Text size="1" color="gray" style={{ fontVariantNumeric: 'tabular-nums' }}>
                            {t('dataExplorer.inspector.pendingCount', { loaded: g.loaded.toLocaleString(), total: `${g.total.toLocaleString()}${g.capped ? '+' : ''}` })}
                          </Text>
                        </Flex>
                        <Button size="1" variant="ghost" onClick={() => onLoadGroup(g.id)} disabled={busy}>{t('dataExplorer.inspector.loadMore')}</Button>
                      </Flex>
                    ))}
                  </Flex>
                </Box>
              ) : null}

              <Box>
                <Text as="div" size="1" weight="bold" color="gray" mb="2" style={{ textTransform: 'uppercase', letterSpacing: '0.05em' }}>
                  {t('dataExplorer.inspector.properties')}
                </Text>
                {!node ? <Skeleton height="120px" /> : node.props ? <Props value={node.props} /> : <Text size="2" color="gray">{t('dataExplorer.inspector.noProps')}</Text>}
              </Box>
            </Flex>
          )}
        </Box>
      </ScrollArea>
    </Flex>
  );
}

/** A selected edge: its type, the two nodes it joins (each opens), and its stored properties. */
/** Fold (to the edge strip) and close (clear the selection), top right of the details. */
function HeaderActions({ onClose, onFold }: { onClose: () => void; onFold?: () => void }) {
  const { t } = useTranslation();
  return (
    <Flex align="center" gap="1" style={{ flexShrink: 0 }}>
      {onFold ? <FoldButton side="right" open label={t('dataExplorer.panels.hideDetails')} onClick={onFold} /> : null}
      <IconButton size="1" variant="ghost" color="gray" onClick={onClose} aria-label={t('dataExplorer.inspector.close')}>
        <MaterialIcon name="close" size={16} />
      </IconButton>
    </Flex>
  );
}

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
            <Badge color="gray" variant="soft">{t('dataExplorer.inspector.edgeBadge')}</Badge>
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
            <Flex justify="center"><MaterialIcon name="south" size={16} color="var(--gray-11)" /></Flex>
            <EndChip title={t('dataExplorer.inspector.to')} id={edge.to} label={edge.toLabel} onOpen={onSelectNode} />
          </Flex>
          <Box>
            <Text as="div" size="1" weight="bold" color="gray" mb="2" style={{ textTransform: 'uppercase', letterSpacing: '0.05em' }}>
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
  const [hover, setHover] = useState(false);
  const collection = id.split('/')[0];
  return (
    <button
      type="button"
      onClick={() => onOpen(id)}
      onMouseEnter={() => setHover(true)}
      onMouseLeave={() => setHover(false)}
      style={{
        all: 'unset', boxSizing: 'border-box', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 10, width: '100%',
        padding: '8px 10px', borderRadius: 'var(--radius-3)', border: '1px solid var(--gray-a5)', minHeight: 44,
        background: hover ? 'var(--gray-a3)' : 'var(--color-panel-solid)', transition: 'background 120ms ease',
      }}
    >
      <span aria-hidden style={{ width: 14, height: 14, borderRadius: '50%', background: colourFor(collection), flexShrink: 0, boxShadow: '0 0 0 2px var(--gray-a4)' }} />
      <Flex direction="column" style={{ minWidth: 0 }}>
        <Text size="1" color="gray">{title} · {collection}</Text>
        <Text size="2" weight="medium" truncate>{label}</Text>
      </Flex>
      <MaterialIcon name="chevron_right" size={16} color="var(--gray-11)" style={{ marginLeft: 'auto' }} />
    </button>
  );
}

function CopyId({ id }: { id: string }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  return (
    <Flex align="center" gap="1" mt="1">
      <Code size="1" variant="ghost" style={{ overflowWrap: 'anywhere' }}>{id}</Code>
      <Tooltip content={copied ? t('dataExplorer.inspector.copied') : t('dataExplorer.inspector.copyId')}>
        <IconButton
          size="1"
          variant="ghost"
          color="gray"
          aria-label={t('dataExplorer.inspector.copyId')}
          onClick={() => {
            void navigator.clipboard?.writeText(id).then(() => {
              setCopied(true);
              setTimeout(() => setCopied(false), 1200);
            });
          }}
        >
          <MaterialIcon name={copied ? 'check' : 'content_copy'} size={12} />
        </IconButton>
      </Tooltip>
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
        <button type="button" onClick={() => setOpen(!open)} aria-expanded={open}
                style={{ all: 'unset', cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4, minHeight: 44 }}>
          <MaterialIcon name={open ? 'expand_more' : 'chevron_right'} size={14} color="var(--gray-11)" />
          <Text size="1" weight="medium" style={{ color: 'var(--gray-11)' }}>{name}</Text>
          <Text size="1" color="gray">{`{${Object.keys(obj).length}}`}</Text>
        </button>
        {open ? <Box pl="4" style={{ borderLeft: '1px solid var(--gray-a4)', marginLeft: 6 }}><Props value={obj} depth={depth + 1} /></Box> : null}
      </Box>
    );
  }
  return (
    <Flex gap="2" align="start" style={{ minHeight: 20 }}>
      <Text size="1" style={{ color: 'var(--gray-11)', flex: '0 0 38%', overflowWrap: 'anywhere' }}>{name}</Text>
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
      <Text size="1" style={{ fontVariantNumeric: 'tabular-nums' }} title={asDate ?? undefined}>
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
