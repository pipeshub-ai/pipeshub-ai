'use client';

import { useEffect, useState } from 'react';
import { Button, Flex, Link, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { selectKnowledgeGraphEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { withCurrentOrgId } from '@/lib/navigation';
import { GRAPH_EXPLORER_ACTIVE } from '../active';
import { GraphApi } from '../api';

interface Neighbour {
  id: string;
  label: string;
}

/** A record opens its own page, with its preview; anything else opens at its place in the graph. */
function neighbourHref(id: string): string {
  return id.startsWith('record:')
    ? withCurrentOrgId(`/record/${encodeURIComponent(id.slice('record:'.length))}/`)
    : `/graph/?tab=knowledge&node=${encodeURIComponent(id)}`;
}

/** The knowledge graph's neighbours of a previewed record. Nothing while the knowledge graph is off. */
export function RelatedRecords({ recordId }: { recordId: string }) {
  const enabled = useFeatureFlagsStore(selectKnowledgeGraphEnabled);
  return enabled && GRAPH_EXPLORER_ACTIVE ? <Neighbours recordId={recordId} /> : null;
}

/** One hop of a record the caller can already open, inside the file preview. */
function Neighbours({ recordId }: { recordId: string }) {
  const { t } = useTranslation();
  const [state, setState] = useState<'wait' | 'ready' | 'error'>('wait');
  const [neighbours, setNeighbours] = useState<Neighbour[]>([]);
  const nodeId = `record:${recordId}`;
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let live = true;
    setState('wait');
    GraphApi.expand({ source: 'knowledge', nodeIds: [nodeId], limit: 8 })
      .then((page) => {
        if (!live) return;
        setNeighbours(page.nodes.filter((node) => node.id !== nodeId).slice(0, 8).map((node) => ({
          id: node.id,
          label: node.label || node.kind || node.id,
        })));
        setState('ready');
      })
      .catch(() => { if (live) setState('error'); });
    return () => { live = false; };
  }, [nodeId, attempt]);

  return (
    // Capped and scrolled: long titles must not squeeze the document out of the preview.
    <Flex direction="column" gap="1" align="start" style={{ maxHeight: '25vh', overflowY: 'auto', flexShrink: 0 }}>
      <Text size="1" weight="bold" color="gray">{t('graph.knowledge.related', { defaultValue: 'Related' })}</Text>
      {state === 'wait' ? <Text size="1" color="gray">{t('graph.knowledge.relatedLoading', { defaultValue: 'Looking up neighbours…' })}</Text> : null}
      {state === 'error' ? <Text size="1" color="red">{t('graph.knowledge.relatedFailed', { defaultValue: 'Neighbours could not be loaded.' })}</Text> : null}
      {state === 'error' ? (
        <Button size="1" variant="soft" onClick={() => setAttempt((n) => n + 1)}>{t('graph.knowledge.retry', { defaultValue: 'Try again' })}</Button>
      ) : null}
      {state === 'ready' && neighbours.length === 0 ? (
        <Text size="1" color="gray">{t('graph.knowledge.relatedEmpty', { defaultValue: 'Nothing else you can read is one step away.' })}</Text>
      ) : null}
      {neighbours.map((neighbour) => (
        <Link key={neighbour.id} href={neighbourHref(neighbour.id)} size="1">
          {neighbour.label}
        </Link>
      ))}
      <Link href={`/graph/?tab=knowledge&node=${encodeURIComponent(nodeId)}`} size="1">
        {t('graph.knowledge.open', { defaultValue: 'Open in graph' })}
      </Link>
    </Flex>
  );
}
