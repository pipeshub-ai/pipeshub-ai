import { ConnectorsApi } from '../api';
import { useConnectorsStore } from '../store';
import type { ConnectorStatsResponse } from '../types';

/** Load connector indexing stats into the store (skips if cached unless `force`). */
export async function fetchInstanceStats(
  connectorId: string,
  options?: { force?: boolean; suppressErrorToast?: boolean }
): Promise<void> {
  const state = useConnectorsStore.getState();
  if (!options?.force && state.instanceStats[connectorId]) {
    return;
  }
  const res = await ConnectorsApi.getConnectorStats(connectorId, { suppressErrorToast: options?.suppressErrorToast });
  state.setInstanceStats(connectorId, res.data);
}

/** Refetch stats when the instance management drawer is open for this connector. */
export function fetchInstanceStatsIfPanelOpen(connectorId: string): void {
  const { isInstancePanelOpen, selectedInstance } = useConnectorsStore.getState();
  if (!isInstancePanelOpen || selectedInstance?._key !== connectorId) {
    return;
  }
  void fetchInstanceStats(connectorId, { force: true }).catch(() => {});
}

/**
 * Whether the counts are still moving, so an open panel reads them again: AI enrichment in the queue, or any record
 * still to index. That takes in a record not started yet (stored that way until its event is acknowledged) and a
 * paused one, though the Overview counts both as "Not indexed": counting only queued and in-progress left the panel
 * on its first reading.
 */
export function statsInFlight(counts: ConnectorStatsResponse['data']['stats'] | undefined): boolean {
  const indexing: Partial<Record<string, number>> = { ...counts?.indexingStatus };
  if ((indexing.NOT_STARTED ?? 0) + (indexing.PAUSED ?? 0) > 0) return true;
  return [counts?.indexingStatus, counts?.extractionStatus, counts?.entitiesStatus].some(
    (c) => (c?.QUEUED ?? 0) + (c?.IN_PROGRESS ?? 0) > 0,
  );
}
