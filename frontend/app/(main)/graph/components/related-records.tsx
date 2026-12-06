'use client';

import { useEffect, useState } from 'react';
import { Flex, Link, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { GraphApi } from '../api';

/** One hop of a record the caller can already open, inside the file preview. */
export function RelatedRecords({ recordId }: { recordId: string }) {
  const { t } = useTranslation();
  const [labels, setLabels] = useState<string[]>([]);
  const nodeId = `record:${recordId}`;

  useEffect(() => {
    let live = true;
    GraphApi.expand({ source: 'knowledge', nodeIds: [nodeId], limit: 8 })
      .then((page) => {
        if (!live) return;
        setLabels(page.nodes.filter((node) => node.id !== nodeId).map((node) => node.label || node.id).slice(0, 8));
      })
      .catch(() => { if (live) setLabels([]); });
    return () => { live = false; };
  }, [nodeId]);

  return (
    <Flex direction="column" gap="1">
      <Text size="1" weight="bold" color="gray">{t('graph.knowledge.related', { defaultValue: 'Related' })}</Text>
      {labels.length === 0 ? (
        <Text size="1" color="gray">{t('graph.knowledge.relatedEmpty', { defaultValue: 'Nothing else you can read is one step away.' })}</Text>
      ) : labels.map((label) => <Text key={label} size="1">{label}</Text>)}
      <Link href={`/graph/?tab=knowledge&node=${encodeURIComponent(nodeId)}`} size="1">
        {t('graph.knowledge.open', { defaultValue: 'Open in graph' })}
      </Link>
    </Flex>
  );
}
