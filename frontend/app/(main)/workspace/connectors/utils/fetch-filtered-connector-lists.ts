import { ConnectorsApi } from '../api';
import type { Connector, ConnectorListResponse, ConnectorScope } from '../types';
import { fetchAllActiveConnectors } from './fetch-all-active-connectors';
import { filterConnectorsForScope } from './filter-connectors-by-scope';

/**
 * Refetch registry + active lists for a scope (with scope filter). Does not touch loading flags.
 * `activeResponse` is the active list as the server sent it, for callers that cache it.
 * `failure` is the first list request's rejection (undefined when both answered), so a caller
 * can apply the list that did load and still say why the other did not.
 */
export async function fetchFilteredConnectorLists(scope: ConnectorScope): Promise<{
  registry: Connector[] | null;
  active: Connector[] | null;
  activeResponse: ConnectorListResponse | null;
  failure: unknown;
}> {
  const [registryRes, activeRes] = await Promise.allSettled([
    ConnectorsApi.getRegistryConnectors(scope),
    fetchAllActiveConnectors(scope),
  ]);
  const registry =
    registryRes.status === 'fulfilled'
      ? filterConnectorsForScope(registryRes.value.connectors, scope)
      : null;
  const activeResponse = activeRes.status === 'fulfilled' ? activeRes.value : null;
  const active = activeResponse ? filterConnectorsForScope(activeResponse.connectors, scope) : null;
  const rejected = [registryRes, activeRes].find((r) => r.status === 'rejected');
  const failure = rejected?.status === 'rejected' ? rejected.reason : undefined;
  return { registry, active, activeResponse, failure };
}
