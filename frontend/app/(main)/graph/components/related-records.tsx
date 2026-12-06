'use client';

import { useEffect, useState } from 'react';
import { Flex, Link, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { GraphApi } from '../api';

interface Neighbour {
  id: string;
  label: string;
}

/** One hop of a record the caller can already open, inside the file preview. */
export function RelatedRecords({ recordId }: { recordId: string }) {
  const { t } = useTranslation();
  const [state, setState] = useState<'wait' | 'ready' | 'error'>('wait');
  const [neighbours, setNeighbours] = useState<Neighbour[]>([]);
  const nodeId = `record:${recordId}`;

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
  }, [nodeId]);

  return (
    <Flex direction="column" gap="1" align="start">
      <Text size="1" weight="bold" color="gray">{t('graph.knowledge.related', { defaultValue: 'Related' })}</Text>
      {state === 'wait' ? <Text size="1" color="gray">{t('graph.knowledge.relatedLoading', { defaultValue: 'Looking up neighbours…' })}</Text> : null}
      {state === 'error' ? <Text size="1" color="red">{t('graph.knowledge.relatedFailed', { defaultValue: 'Neighbours could not be loaded.' })}</Text> : null}
      {state === 'ready' && neighbours.length === 0 ? (
        <Text size="1" color="gray">{t('graph.knowledge.relatedEmpty', { defaultValue: 'Nothing else you can read is one step away.' })}</Text>
      ) : null}
      {neighbours.map((neighbour) => (
        <Link key={neighbour.id} href={`/graph/?tab=knowledge&node=${encodeURIComponent(neighbour.id)}`} size="1">
          {neighbour.label}
        </Link>
      ))}
      <Link href={`/graph/?tab=knowledge&node=${encodeURIComponent(nodeId)}`} size="1">
        {t('graph.knowledge.open', { defaultValue: 'Open in graph' })}
      </Link>
    </Flex>
  );
}
