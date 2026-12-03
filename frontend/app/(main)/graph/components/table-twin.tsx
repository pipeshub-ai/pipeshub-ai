'use client';

import { useState } from 'react';
import { Badge, Button, Flex, Table, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { FAMILY_HUE, FAMILIES, familyOf, groupTitleKey, linkWordKey, SIDES } from '../model/families';
import { groupOfMember, type GraphModel } from '../model/graph-model';
import { displayLabels } from '../model/labels';
import type { GraphEdge, NodeId } from '../types';

export interface TableTwinProps {
  model: GraphModel;
  selection: NodeId | null;
  /** The node the view is centred on: listed first and marked. */
  focus?: NodeId | null;
  onSelect: (id: NodeId) => void;
  onOpen: (id: NodeId) => void;
  onExpand: (id: NodeId) => void;
  /** Read the next page of a group, by group key. */
  onShowMore: (group: string) => void;
  /** Select a row's link to the centre, as clicking its line does: the panel then says how it was found and where. */
  onSelectEdge?: (edgeId: string) => void;
}

/** Rows drawn at a time; the rest come with "Show more rows", so a view of thousands stays quick. */
export const TABLE_PAGE = 200;

/** The link between the centre and `id`, read from `id`'s side: "calls Disposable", "called by Disposable". */
function linkToCentre(model: GraphModel, centre: NodeId, id: NodeId): { edge: GraphEdge; side: 'in' | 'out' } | null {
  const group = groupOfMember(model, centre, id);
  const edges = Object.values(model.edges);
  const toCentre = edges.find((e) => e.from === id && e.to === centre && (!group || familyOf(e.type) === group.family));
  if (toCentre) return { edge: toCentre, side: 'out' };
  const fromCentre = edges.find((e) => e.from === centre && e.to === id && (!group || familyOf(e.type) === group.family));
  return fromCentre ? { edge: fromCentre, side: 'in' } : null;
}

/**
 * The same nodes as the canvas, with the same actions, usable by keyboard and by a screen
 * reader. It is the accessible path, not a fallback: anything the canvas can do is here,
 * including reading a group's next page. Each row says what it is to the centre, in words.
 */
export function TableTwin({ model, selection, focus = null, onSelect, onOpen, onExpand, onShowMore, onSelectEdge }: TableTwinProps) {
  const { t, i18n } = useTranslation();
  const [shown, setShown] = useState(TABLE_PAGE);
  const names = displayLabels(model.nodes);
  const fmt = (n: number) => n.toLocaleString(i18n.language);
  const all = Object.values(model.nodes).sort(
    (a, b) => Number(b.id === focus) - Number(a.id === focus) || names[a.id].localeCompare(names[b.id]),
  );
  const rows = all.slice(0, shown);
  const more = Object.entries(model.groups)
    .filter(([, g]) => g.more && model.nodes[g.anchor])
    .sort(([, a], [, b]) => SIDES.indexOf(a.side) - SIDES.indexOf(b.side) || FAMILIES.indexOf(a.family) - FAMILIES.indexOf(b.family));

  return (
    <>
      <Table.Root size="1" variant="surface" aria-label={t('graph.ui.table.caption')}>
        <Table.Header>
          <Table.Row>
            <Table.ColumnHeaderCell>{t('graph.ui.table.name')}</Table.ColumnHeaderCell>
            <Table.ColumnHeaderCell>{t('graph.ui.table.relationship')}</Table.ColumnHeaderCell>
            <Table.ColumnHeaderCell>{t('graph.ui.table.kind')}</Table.ColumnHeaderCell>
            <Table.ColumnHeaderCell>{t('graph.ui.table.actions')}</Table.ColumnHeaderCell>
          </Table.Row>
        </Table.Header>
        <Table.Body>
          {rows.map((node) => {
            const link = focus && node.id !== focus ? linkToCentre(model, focus, node.id) : null;
            const family = link ? familyOf(link.edge.type) : null;
            return (
              <Table.Row
                key={node.id}
                aria-selected={selection === node.id}
                onClick={() => onSelect(node.id)}
                style={selection === node.id ? { background: 'var(--accent-3)' } : undefined}
              >
                <Table.RowHeaderCell>
                  <Flex direction="column" gap="1">
                    <Flex gap="2" align="center" wrap="wrap">
                      <Text weight={selection === node.id || focus === node.id ? 'bold' : 'regular'}>{names[node.id]}</Text>
                      {focus === node.id ? <Badge color="jade">{t('graph.ui.table.focus')}</Badge> : null}
                    </Flex>
                    {node.file ? (
                      <Text size="1" color="gray" style={{ fontFamily: 'var(--code-font-family)', overflowWrap: 'anywhere' }}>
                        {node.file}
                        {node.line ? `:${node.line}` : ''}
                      </Text>
                    ) : null}
                  </Flex>
                </Table.RowHeaderCell>
                <Table.Cell>
                  {link && family && focus ? (
                    <Button
                      size="1"
                      variant="ghost"
                      color="gray"
                      highContrast
                      onClick={(event) => {
                        event.stopPropagation();
                        onSelectEdge?.(link.edge.id);
                      }}
                      style={{ textAlign: 'start', height: 'auto' }}
                    >
                      <span aria-hidden="true" style={{ width: 14, flex: 'none', borderTop: `3px ${link.edge.confidence === 'INFERRED' ? 'dashed' : 'solid'} var(--${FAMILY_HUE[family]}-10)` }} />
                      {t(linkWordKey(link.edge.type, link.side))} {names[focus]}
                    </Button>
                  ) : null}
                </Table.Cell>
                <Table.Cell>{node.kind ? <Badge color="gray" highContrast>{node.kind}</Badge> : null}</Table.Cell>
                <Table.Cell>
                  <Flex gap="2" wrap="wrap">
                    {node.id !== focus ? (
                      <Button size="1" variant="soft" highContrast title={t('graph.ui.openHint')} onClick={() => onOpen(node.id)}>
                        {t('graph.ui.open')}
                      </Button>
                    ) : null}
                    {!model.expanded[node.id] ? (
                      <Button size="1" variant="soft" highContrast title={t('graph.ui.expandHint')} onClick={() => onExpand(node.id)}>
                        {t('graph.ui.expand')}
                      </Button>
                    ) : null}
                  </Flex>
                </Table.Cell>
              </Table.Row>
            );
          })}
        </Table.Body>
      </Table.Root>
      {all.length > shown ? (
        <Button size="2" variant="soft" onClick={() => setShown((n) => n + TABLE_PAGE)}>
          {t('graph.ui.table.moreRows')}
        </Button>
      ) : null}
      {more.length ? (
        <Flex gap="2" wrap="wrap" mt="2">
          {more.map(([key, g]) => (
            <Button key={key} size="2" variant="outline" highContrast onClick={() => onShowMore(key)}>
              {t('graph.ui.moreRow')}: {t(groupTitleKey(g.family, g.side))} ({names[g.anchor]}, {g.exact ? fmt(g.total) : t('graph.ui.countAtLeast', { n: fmt(g.total) })})
            </Button>
          ))}
        </Flex>
      ) : null}
    </>
  );
}
