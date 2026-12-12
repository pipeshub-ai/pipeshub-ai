'use client';

import { useTranslation } from 'react-i18next';
import { Link } from '@radix-ui/themes';
import { GRAPH_EXPLORER_ACTIVE } from '@/app/(main)/graph/active';
import { selectKnowledgeGraphEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

/** Opens a record in the Knowledge graph; shown only while the graph is turned on in Labs. */
export function OpenInGraphLink({ recordId }: { recordId?: string }) {
  const { t } = useTranslation();
  const enabled = useFeatureFlagsStore(selectKnowledgeGraphEnabled) && GRAPH_EXPLORER_ACTIVE;
  if (!enabled || !recordId) return null;
  return (
    <Link href={`/graph/?tab=knowledge&node=${encodeURIComponent(`record:${recordId}`)}`} size="2">
      {t('graph.knowledge.open')}
    </Link>
  );
}
