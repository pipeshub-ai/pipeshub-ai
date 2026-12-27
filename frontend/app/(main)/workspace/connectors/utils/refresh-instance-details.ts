import { ConnectorsApi } from '../api';
import { useConnectorsStore } from '../store';
import type { ConnectorConfig, ConnectorInstance } from '../types';
import { fetchInstanceStatsIfPanelOpen } from './fetch-instance-stats';
import { failuresOf, ItemFailuresError } from './failure-messages';

export type AfterInstanceConfigRefreshed = (
  instance: ConnectorInstance,
  config: ConnectorConfig
) => void | Promise<void>;

/** Refetch instance row + config; refresh drawer stats when that instance is open. */
export async function refreshConnectorInstanceDetails(
  connectorId: string,
  options?: { afterConfig?: AfterInstanceConfigRefreshed }
): Promise<ConnectorInstance> {
  const { upsertConnectorInstance, setInstanceConfig } = useConnectorsStore.getState();

  const fresh = await ConnectorsApi.getConnectorInstance(connectorId);
  upsertConnectorInstance(fresh);

  if (fresh.isConfigured) {
    const config = await ConnectorsApi.getConnectorConfig(connectorId);
    setInstanceConfig(connectorId, config);
    await options?.afterConfig?.(fresh, config);
  }

  fetchInstanceStatsIfPanelOpen(connectorId);
  return fresh;
}

/** The instance's name as listed, for a message about it; its id when it is not listed. */
export function instanceNameOf(connectorId: string): string {
  const { activeConnectors, instances } = useConnectorsStore.getState();
  const row = activeConnectors.find((c) => c._key === connectorId) ?? instances.find((c) => c._key === connectorId);
  return row?.name || connectorId;
}

/** Run per-instance refresh in parallel; if any instance fails, throw `ItemFailuresError` with each one's error. */
export async function refreshAllConnectorInstances(
  instanceIds: string[],
  refreshOne: (connectorId: string) => Promise<unknown>
): Promise<void> {
  if (instanceIds.length === 0) return;
  const results = await Promise.allSettled(instanceIds.map(refreshOne));
  const failures = failuresOf(instanceIds, results);
  if (failures.length > 0) {
    throw new ItemFailuresError('One or more connector instances failed to refresh', failures);
  }
}
