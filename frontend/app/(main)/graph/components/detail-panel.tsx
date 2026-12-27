'use client';

import { useEffect, useState, useRef } from 'react';
import { Badge, Button, Flex, Heading, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import {
  FAMILY_HUE,
  familyLabelKey,
  familyOf,
  kindWord,
  FAMILIES,
  groupTitleKey,
  linkWord,
  SIDES,
  type Family,
  type Side,
} from '../model/families';
import type { PathView } from '../controller';
import { groupsOf, type GraphModel } from '../model/graph-model';
import { groupKey } from '../model/group-placement';
import { displayLabels } from '../model/labels';
import type { NodeId } from '../types';
import { CodePreview, type ReadLines } from './code-preview';
import { previewableRecord } from '../model/previewable';

/** The most lines a preview shows: a symbol's first lines, or the lines around where a link was found. */
const PREVIEW_LINES = 30;
const AROUND = 5;

export interface DetailPanelProps {
  /** The knowledge graph: its links are read as links in and out, not as code relationships. */
  knowledge?: boolean;
  /** Knowledge graph only: the chain of grants that lets the caller see a node. */
  onWhy?: (id: NodeId) => Promise<{ id: string; label?: string; kind?: string }[]>;
  model: GraphModel;
  selection: NodeId | null;
  /** A selected link takes the panel over from a node. */
  edgeSelection?: string | null;
  /** The view's centre: it has no "Center here". */
  focus?: NodeId | null;
  onOpen: (id: NodeId) => void;
  onExpand: (id: NodeId) => void;
  /** Read the next page of a group, by group key. */
  onShowMore: (group: string) => void;
  /** Show only one kind of link on one side of `id`. */
  onOnly?: (id: NodeId, side: Side, family: Family) => void;
  onSelect?: (id: NodeId) => void;
  /** The node that was selected has been taken away by an access re-check. */
  selectionGone?: boolean;
  /** Reads lines of code for the previews; without it the panel shows none. */
  readLines?: ReadLines;
  /** A path is being looked for from this node. */
  pathFrom?: NodeId | null;
  onStartPath?: (id: NodeId | null) => void;
  onPathTo?: (id: NodeId) => void;
  /** The path on screen, if the view is one. */
  path?: PathView | null;
  onClosePath?: () => void;
  /** Opens a record's file beside the graph. */
  onPreview?: (id: NodeId) => void;
}

const line = (hue: string, dashed = false) => (
  <span aria-hidden="true" style={{ display: 'inline-block', width: 22, flex: 'none', borderTop: `3px ${dashed ? 'dashed' : 'solid'} var(--${hue}-10)` }} />
);

/** What is known about the selected node or link. Something that left the model leaves the panel with it. */
export function DetailPanel(props: DetailPanelProps) {
  const { model, path = null, onClosePath } = props;
  const { t } = useTranslation();
  const names = displayLabels(model.nodes, model.edges);
  if (!path) return <Details {...props} />;
  // An end the picture does not hold (a searched symbol with no path to it) keeps the name it had when picked.
  const name = (id: NodeId) => names[id] ?? (id === path.from ? path.names?.from : id === path.to ? path.names?.to : undefined) ?? '';
  // A reversed path was walked from the other end: name it, and its steps, in the order it was walked.
  const ends = path.reversed ? { from: name(path.to), to: name(path.from) } : { from: name(path.from), to: name(path.to) };
  let at = path.reversed ? path.to : path.from;
  // Only the answer's own links, in its order: an Expand on the path view adds links to the picture, not to the path.
  const hops = (path.hops ?? Object.keys(model.edges)).map((id) => model.edges[id]).filter((e): e is NonNullable<typeof e> => Boolean(e));
  // The walk climbs from a symbol to its container against the link, so a step reads from the side it was reached.
  const steps: { id: string; type: string; here: NodeId; there: NodeId; side: Side }[] = [];
  for (const e of hops) {
    const forward = e.from === at;
    steps.push({ id: e.id, type: e.type, here: forward ? e.from : e.to, there: forward ? e.to : e.from, side: forward ? 'out' : 'in' });
    at = forward ? e.to : e.from;
  }
  return (
    <Flex direction="column" gap="4">
      <Flex direction="column" gap="2" role="region" aria-label={t('graph.path.title', ends)}>
        <Heading size="3" as="h2">{t('graph.path.title', ends)}</Heading>
        {!path.found ? <Text size="2" color="gray">{t(path.limited ? 'graph.path.limited' : 'graph.path.none')}</Text> : null}
        {path.found && path.reversed ? <Text size="2" color="gray">{t('graph.path.reversed', ends)}</Text> : null}
        {path.found ? (
          <ol style={{ margin: 0, paddingInlineStart: 20, display: 'grid', gap: 6 }}>
            {steps.map((s) => {
              const family = familyOf(s.type) ?? 'calls';
              return (
                <li key={s.id}>
                  <Text size="2">
                    {name(s.here)}{' '}
                    <Text weight="bold" color={FAMILY_HUE[family] as 'violet'}>{linkWord(t, s.type, s.side)}</Text>{' '}
                    {name(s.there)}
                  </Text>
                </li>
              );
            })}
          </ol>
        ) : null}
        <Button size="2" variant="soft" highContrast onClick={onClosePath} style={{ alignSelf: 'flex-start' }}>
          {t('graph.path.back')}
        </Button>
      </Flex>
      {path.found ? <Details {...props} /> : null}
    </Flex>
  );
}

function Details({ model, selection, edgeSelection = null, focus = null, onOpen, onExpand, onShowMore, onOnly, onSelect, selectionGone = false, readLines, pathFrom = null, onStartPath, onPathTo, path = null, onWhy, knowledge = false, onPreview }: DetailPanelProps) {
  const { t, i18n } = useTranslation();
  const [why, setWhy] = useState<{ id: string; label?: string; kind?: string }[] | null>(null);
  // An answer that arrives after the selection moved on belongs to another node.
  const whyFor = useRef<NodeId | null>(null);
  useEffect(() => { whyFor.current = null; setWhy(null); }, [selection]);
  const fmt = (n: number) => n.toLocaleString(i18n.language);
  const names = displayLabels(model.nodes, model.edges);
  const edge = edgeSelection ? model.edges[edgeSelection] : undefined;

  if (edge && model.nodes[edge.from] && model.nodes[edge.to]) {
    const family = familyOf(edge.type) ?? 'calls';
    const from = model.nodes[edge.from];
    const confidence = edge.confidence === 'EXTRACTED' || edge.confidence === 'INFERRED' ? edge.confidence : 'none';
    const where = from.file ? `${from.file}${edge.line ? `:${edge.line}` : ''}` : null;
    const end = (id: NodeId) => (
      <Button size="2" variant="soft" color="gray" highContrast onClick={() => onSelect?.(id)} style={{ justifyContent: 'flex-start', maxWidth: '100%' }}>
        {kindWord(t, model.nodes[id]) ? <Badge color="gray">{kindWord(t, model.nodes[id])}</Badge> : null}
        <Text truncate>{names[id]}</Text>
      </Button>
    );
    return (
      <Flex direction="column" gap="3" aria-label={t('graph.edge.title')} role="region">
        <Flex direction="column" gap="2">
          {end(edge.from)}
          <Flex align="center" gap="2" pl="3">
            {line(FAMILY_HUE[family], edge.confidence === 'INFERRED')}
            <Text size="2" weight="bold" color={FAMILY_HUE[family] as 'violet'}>
              {linkWord(t, edge.type, 'out')}
            </Text>
          </Flex>
          {end(edge.to)}
        </Flex>
        {/* How a link was found, and where in a file, are about code. */}
        {knowledge ? null : <dl style={{ display: 'grid', gridTemplateColumns: 'auto minmax(0, 1fr)', gap: '6px 12px', margin: 0 }}>
          <Text as="span" size="2" color="gray">{t('graph.edge.title')}</Text>
          <Text as="span" size="2">{t(familyLabelKey(family))}</Text>
          <Text as="span" size="2" color="gray">{t('graph.edge.found')}</Text>
          <Text as="span" size="2">{t(`graph.confidence.${confidence}`)}</Text>
          {where ? (
            <>
              <Text as="span" size="2" color="gray">{t('graph.edge.where')}</Text>
              <Text as="span" size="1" style={{ fontFamily: 'var(--code-font-family)', overflowWrap: 'anywhere' }}>{where}</Text>
            </>
          ) : null}
        </dl>}
        {edge.confidence === 'INFERRED' ? <Text size="1" color="gray">{t('graph.edge.inferredNote')}</Text> : null}
        {readLines && from.recordId && edge.line ? (
          <Flex direction="column" gap="1">
            <Text size="2" weight="medium" color="gray">{t('graph.code.atLine', { n: edge.line })}</Text>
            <CodePreview recordId={from.recordId} from={Math.max(1, edge.line - AROUND)} to={edge.line + AROUND} highlight={edge.line} read={readLines} />
          </Flex>
        ) : null}
      </Flex>
    );
  }

  const node = selection ? model.nodes[selection] : undefined;
  if (!node) return <Text size="2" color="gray">{selectionGone ? t('graph.ui.selectionGone') : t('graph.ui.nothingSelected')}</Text>;
  const groups = groupsOf(model, node.id).sort(
    (a, b) => SIDES.indexOf(a.side) - SIDES.indexOf(b.side) || FAMILIES.indexOf(a.family) - FAMILIES.indexOf(b.family),
  );
  return (
    <Flex direction="column" gap="3" aria-label={t('graph.ui.details')} role="region">
      <Flex direction="column" gap="1">
        {kindWord(t, node) ? <Badge color="gray" highContrast style={{ alignSelf: 'flex-start' }}>{kindWord(t, node)}</Badge> : null}
        <Heading size="4" as="h2" style={{ overflowWrap: 'anywhere' }}>{names[node.id]}</Heading>
        {node.file ? (
          <Text size="1" color="gray" style={{ fontFamily: 'var(--code-font-family)', overflowWrap: 'anywhere' }}>
            {node.file}
            {node.line ? `:${node.line}` : ''}
          </Text>
        ) : null}
      </Flex>
      <Flex gap="2" wrap="wrap">
        {onPreview && previewableRecord(node) ? (
          <Button size="2" highContrast onClick={() => onPreview(node.id)}>
            <MaterialIcon name="visibility" size={14} />
            {t('filePreview.preview')}
          </Button>
        ) : null}
        {node.id !== focus ? (
          <Button size="2" highContrast title={t('graph.ui.openHint')} onClick={() => onOpen(node.id)}>
            {t('graph.ui.open')}
          </Button>
        ) : null}
        {!model.expanded[node.id] ? (
          <Button size="2" variant="soft" highContrast title={t('graph.ui.expandHint')} onClick={() => onExpand(node.id)}>
            {t('graph.ui.expand')}
          </Button>
        ) : null}
        {onWhy ? (
          <Button size="2" variant="soft" onClick={() => {
            setWhy(null);
            whyFor.current = node.id;
            const keep = (steps: Awaited<ReturnType<typeof onWhy>> | null) => { if (whyFor.current === node.id) setWhy(steps); };
            void onWhy(node.id).then(keep).catch(() => keep(null));
          }}>
            {t('graph.knowledge.why', { defaultValue: 'Why can I see this?' })}
          </Button>
        ) : null}
        {onStartPath && !path && !pathFrom ? (
          <Button size="2" variant="soft" color="gray" highContrast title={t('graph.path.startHint')} onClick={() => onStartPath(node.id)}>
            {t('graph.path.start')}
          </Button>
        ) : null}
        {onPathTo && pathFrom && pathFrom !== node.id ? (
          <Button size="2" highContrast onClick={() => onPathTo(node.id)}>
            {t('graph.path.toHere')}
          </Button>
        ) : null}
      </Flex>
      {why ? <Text size="2">{why.map((step) => step.label || step.kind || t('graph.knowledge.step', { defaultValue: 'Step' })).join(' → ')}</Text> : null}
      {groups.length ? (
        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" color="gray">{t(knowledge ? 'graph.knowledge.links' : 'graph.ui.relationships')}</Text>
          {knowledge ? null : <Text size="1" color="gray">{t('graph.ui.relationshipsHint')}</Text>}
          {groups.map((g) => {
            const key = groupKey(g.anchor, g.side, g.family);
            const count = g.exact ? fmt(g.total) : t('graph.ui.countAtLeast', { n: fmt(g.total) });
            const row = (
              <>
                {line(FAMILY_HUE[g.family])}
                <Text size="2" style={{ flex: 1, textAlign: 'start' }}>{knowledge ? t(`graph.knowledge.group.${g.side}`) : t(groupTitleKey(g.family, g.side))}</Text>
                <Text size="2" weight="medium" style={{ fontVariantNumeric: 'tabular-nums' }}>{count}</Text>
              </>
            );
            return (
              <Flex key={key} align="center" gap="2">
                {/* The knowledge graph has no link families to filter by: its two rows only count. */}
                {knowledge ? (
                  <Flex align="center" gap="2" px="2" style={{ flex: 1 }}>{row}</Flex>
                ) : (
                  <Button size="2" variant="ghost" color="gray" highContrast onClick={() => onOnly?.(node.id, g.side, g.family)} style={{ flex: 1, justifyContent: 'flex-start' }}>
                    {row}
                  </Button>
                )}
                {g.more ? (
                  <Button size="1" variant="soft" color="gray" highContrast title={g.exact ? t('graph.ui.moreCount', { n: fmt(Math.max(0, g.total - g.members.length)) }) : undefined} onClick={() => onShowMore(key)}>
                    <MaterialIcon name="unfold_more" size={14} />
                    {t('graph.ui.loadMore', { defaultValue: 'Load more' })}
                  </Button>
                ) : null}
              </Flex>
            );
          })}
        </Flex>
      ) : null}
      {readLines && node.recordId && node.line ? (
        <Flex direction="column" gap="1">
          <Text size="2" weight="medium" color="gray">{t('graph.code.title')}</Text>
          <CodePreview
            recordId={node.recordId}
            from={node.line}
            to={Math.min(node.endLine ?? node.line + PREVIEW_LINES - 1, node.line + PREVIEW_LINES - 1)}
            read={readLines}
          />
        </Flex>
      ) : null}
    </Flex>
  );
}
