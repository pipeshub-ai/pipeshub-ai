'use client';

import { Suspense } from 'react';
import { Box, Text } from '@radix-ui/themes';
import { useTranslation } from 'react-i18next';
import { selectFeatureFlagsLoaded, selectKnowledgeGraphEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { GRAPH_EXPLORER_ACTIVE } from './active';
import { GraphExplorer } from './components/graph-explorer';

/**
 * `/graph?node=block:<id>`: the focus node is in the query (no dynamic segments, the
 * desktop build is a static export). The URL holds ids and filters only.
 */
export default function GraphPage() {
  const { t } = useTranslation();
  // The explorer reads the address once, so it starts only when it knows whether the knowledge graph is on.
  const flagsLoaded = useFeatureFlagsStore(selectFeatureFlagsLoaded);
  const enabled = useFeatureFlagsStore(selectKnowledgeGraphEnabled);
  if (GRAPH_EXPLORER_ACTIVE && !flagsLoaded) return null;
  if (!GRAPH_EXPLORER_ACTIVE || !enabled) {
    return (
      <Box p="4">
        <Text color="gray">{t('graph.ui.disabled')}</Text>
      </Box>
    );
  }
  return (
    <Suspense fallback={null}>
      <GraphExplorer />
    </Suspense>
  );
}
