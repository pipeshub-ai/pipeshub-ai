'use client';

import { forwardRef, useDeferredValue, useEffect, useMemo, useState } from 'react';
import { Card, Flex, IconButton, Text, TextField, Tooltip } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { findInView, type ExplorerGraph } from '../engine/model';

export type Match = { kind: 'node' | 'edge'; id: string };

interface Props {
  graph: ExplorerGraph;
  version: number;
  /** The matches to highlight (null: no find, draw the view as usual). */
  onFound: (found: { nodes: string[]; edges: string[] } | null) => void;
  /** Step to a match: select it and bring it into view. */
  onGo: (match: Match) => void;
}

/**
 * Find in view: highlights the nodes and edges already drawn whose caption, id, collection or properties contain the
 * text, fades the rest, and steps through them (Enter, Shift+Enter). It reads nothing from the server; the query bar does.
 */
export const FindBar = forwardRef<HTMLInputElement, Props>(function FindBar({ graph, version, onFound, onGo }, ref) {
  const { t } = useTranslation();
  const [query, setQuery] = useState('');
  const [at, setAt] = useState(-1);
  // Matching runs over every item in view; typing stays smooth on a large view while it catches up.
  const deferred = useDeferredValue(query);
  const found = useMemo(() => findInView(graph, deferred), [graph, version, deferred]);
  const matches = useMemo<Match[]>(
    () => [...found.nodes.map((id) => ({ kind: 'node' as const, id })), ...found.edges.map((id) => ({ kind: 'edge' as const, id }))],
    [found],
  );
  const active = deferred.trim() !== '';

  useEffect(() => {
    onFound(active ? found : null);
  }, [active, found, onFound]);
  useEffect(() => setAt(-1), [deferred]);
  // Leaving (the view emptied) must not leave the graph faded.
  useEffect(() => () => onFound(null), [onFound]);

  const go = (step: 1 | -1) => {
    if (!matches.length) return;
    const next = (at + step + matches.length) % matches.length;
    setAt(next);
    onGo(matches[next]);
  };
  const clear = () => {
    setQuery('');
    setAt(-1);
  };

  return (
    <Card size="1" style={{ padding: 4, width: '100%', maxWidth: 360 }}>
      <Flex align="center" gap="1">
        <TextField.Root
          ref={ref}
          size="2"
          variant="soft"
          color="gray"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') { e.preventDefault(); go(e.shiftKey ? -1 : 1); }
            else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); clear(); e.currentTarget.blur(); }
          }}
          placeholder={t('dataExplorer.find.placeholder')}
          aria-label={t('dataExplorer.find.placeholder')}
          style={{ flex: 1, minWidth: 0 }}
        >
          <TextField.Slot><MaterialIcon name="manage_search" size={16} /></TextField.Slot>
          {active ? (
            <TextField.Slot side="right">
              <Text size="1" color={matches.length ? 'gray' : 'red'} style={{ fontVariantNumeric: 'tabular-nums', whiteSpace: 'nowrap' }} aria-live="polite">
                {matches.length
                  ? t('dataExplorer.find.count', { at: at >= 0 ? at + 1 : '–', total: matches.length.toLocaleString(), nodes: found.nodes.length.toLocaleString(), edges: found.edges.length.toLocaleString() })
                  : t('dataExplorer.find.none')}
              </Text>
            </TextField.Slot>
          ) : null}
        </TextField.Root>
        <Tooltip content={t('dataExplorer.find.previous')}>
          <IconButton size="2" variant="ghost" color="gray" aria-label={t('dataExplorer.find.previous')} disabled={!matches.length} onClick={() => go(-1)}>
            <MaterialIcon name="keyboard_arrow_up" size={18} />
          </IconButton>
        </Tooltip>
        <Tooltip content={t('dataExplorer.find.next')}>
          <IconButton size="2" variant="ghost" color="gray" aria-label={t('dataExplorer.find.next')} disabled={!matches.length} onClick={() => go(1)}>
            <MaterialIcon name="keyboard_arrow_down" size={18} />
          </IconButton>
        </Tooltip>
        {active ? (
          <Tooltip content={t('dataExplorer.find.clear')}>
            <IconButton size="2" variant="ghost" color="gray" aria-label={t('dataExplorer.find.clear')} onClick={clear}>
              <MaterialIcon name="close" size={16} />
            </IconButton>
          </Tooltip>
        ) : null}
      </Flex>
    </Card>
  );
});
