'use client';

import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Flex, Link, Text } from '@radix-ui/themes';
import type { Tone } from '@/app/components/ui/design-config';
import { Badge } from '@/app/components/ui/badge';
import { ConnectorsApi } from '../../api';
import type { CodeGraphRepo, CodeGraphStatus } from '../../types';
import { GRAPH_EXPLORER_ACTIVE } from '@/app/(main)/graph/active';
import { selectKnowledgeGraphEnabled, useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

const STATUS_TONE: Record<CodeGraphStatus, Tone> = {
  ready: 'success',
  stale: 'warning',
  building: 'info',
  waiting_on_indexing: 'info',
  never_built: 'neutral',
  retrying: 'warning',
  failed: 'danger',
  too_large: 'danger',
  partial: 'warning',
  waiting_on_memory: 'info',
  deferred_disk: 'info',
  unknown: 'neutral',
};

/**
 * Each repo's code-graph status (built, pending, failed) for one code
 * connector, read from GET /api/v1/code-graph/repos (O-3).
 */
export function CodeGraphStatus({ connectorId }: { connectorId: string }) {
  const { t } = useTranslation();
  const graphEnabled = useFeatureFlagsStore(selectKnowledgeGraphEnabled);
  const [repos, setRepos] = useState<CodeGraphRepo[] | null>(null);

  useEffect(() => {
    let live = true;
    ConnectorsApi.getCodeGraphRepos()
      .then((all) => {
        if (live) setRepos(all.filter((r) => r.connector_id === connectorId));
      })
      // The panel is advisory: no code graph service means no panel.
      .catch(() => {
        if (live) setRepos([]);
      });
    return () => {
      live = false;
    };
  }, [connectorId]);

  if (!repos || repos.length === 0) return null;

  return (
    <Flex direction="column" gap="2">
      <Text size="2" weight="medium">
        {t('workspace.connectors.overview.codeGraph.title')}
      </Text>
      {repos.map((repo) => (
        <Flex key={repo.repo} align="center" justify="between" gap="3">
          <Text size="2" style={{ overflowWrap: 'anywhere' }}>
            {repo.repo}
          </Text>
          {/* A repository with a graph (or one being built) can be explored: the page opens with search scoped to it. */}
          {GRAPH_EXPLORER_ACTIVE && graphEnabled && !['never_built', 'too_large'].includes(repo.graph_status) ? (
            <Link
              size="2"
              href={`/graph/?repo=${encodeURIComponent(repo.repo)}`}
              aria-label={t('graph.ui.viewGraphOf', { repo: repo.repo })}
            >
              {t('graph.ui.viewGraph')}
            </Link>
          ) : null}
          <Badge
            tone={STATUS_TONE[repo.graph_status] ?? 'neutral'}
            dot={repo.graph_status === 'building'}
            title={repo.last_error}
          >
            {t(`workspace.connectors.overview.codeGraph.status.${repo.graph_status}`)}
          </Badge>
        </Flex>
      ))}
    </Flex>
  );
}
