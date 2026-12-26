import { ConnectorsApi } from '../api';
import type { Connector, ConnectorListResponse, ConnectorScope } from '../types';

const PAGE_SIZE = 100;

/** Every active connector of a scope: the server answers in pages, and a list cut at the first one hides the rest. */
export async function fetchAllActiveConnectors(
  scope: ConnectorScope,
  options?: { suppressErrorToast?: boolean }
): Promise<ConnectorListResponse> {
  // By id: a connector added between two reads moves another one onto the next page again.
  const all = new Map<string, Connector>();
  for (let page = 1; ; page += 1) {
    const response = await ConnectorsApi.getActiveConnectors(scope, page, PAGE_SIZE, options);
    const connectors = response.connectors ?? [];
    connectors.forEach((c, i) => all.set(c._key ?? `${page}:${i}`, c));
    if (!response.pagination?.hasNext || connectors.length === 0) {
      return { ...response, connectors: [...all.values()] };
    }
  }
}
