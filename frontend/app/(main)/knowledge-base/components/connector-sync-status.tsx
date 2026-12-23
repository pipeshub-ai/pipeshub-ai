'use client';

import { Box } from '@radix-ui/themes';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { ConnectorProgressLine } from '@/app/(main)/workspace/connectors/components/connector-progress-line';
import { useConnectorProgress } from '@/app/(main)/workspace/connectors/utils/use-connector-progress';

/**
 * The connector card's status line, above that connector's records in All Records,
 * so someone browsing a source sees it syncing or being made searchable.
 * Shows nothing until it has an answer, or when the viewer may not open the connector:
 * All Records lists team connectors to members, but only admins and the creator may
 * read a team connector's progress, so a refusal here is ordinary and stays silent.
 */
export function ConnectorSyncStatus({ connectorId, source }: { connectorId: string; source: string }) {
  const isMobile = useIsMobile();
  const view = useConnectorProgress(connectorId, 'summary', undefined, true);
  if (!view) return null;
  return (
    <Box style={{ padding: isMobile ? 'var(--space-1) var(--space-2)' : 'var(--space-1) var(--space-4) var(--space-2)' }}>
      <ConnectorProgressLine view={view} source={source} />
    </Box>
  );
}
