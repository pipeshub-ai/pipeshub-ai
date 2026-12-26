import { beforeEach, describe, expect, it, vi } from 'vitest';

/** A search under several apps at once is one root request narrowed with `connectorIds`. */

const get = vi.fn();
vi.mock('@/lib/api', () => ({
  apiClient: { get: (...args: unknown[]) => get(...args) },
  streamSSERequest: vi.fn(),
}));

import { KnowledgeHubApi } from '../api';

beforeEach(() => {
  get.mockReset();
  get.mockResolvedValue({ data: { items: [], pagination: null } });
});

describe('searchNodes with connectorIds', () => {
  it('asks the root once, narrowed to the apps as one comma-separated value', async () => {
    await KnowledgeHubApi.searchNodes({ q: 'plan', connectorIds: ['app-1', 'kb-2', 'app-3'] });
    expect(get).toHaveBeenCalledTimes(1);
    const [url, config] = get.mock.calls[0];
    expect(url).toBe('/api/v1/knowledgeBase/knowledge-hub/nodes');
    expect(config.params).toMatchObject({ q: 'plan', connectorIds: 'app-1,kb-2,app-3', flattened: true });
  });

  it('sends nothing for an empty list, which would search every source', async () => {
    await expect(KnowledgeHubApi.searchNodes({ q: 'plan', connectorIds: [] })).rejects.toThrow();
    expect(get).not.toHaveBeenCalled();
  });

  it('leaves connectorIds out when none are given', async () => {
    await KnowledgeHubApi.searchNodes({ q: 'plan', parent: { nodeType: 'recordGroup', id: 'rg-1' } });
    expect(get.mock.calls[0][1].params).not.toHaveProperty('connectorIds');
  });
});
