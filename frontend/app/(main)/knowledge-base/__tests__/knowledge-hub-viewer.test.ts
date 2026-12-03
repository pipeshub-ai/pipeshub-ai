import { beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * The knowledge hub is browsed as the signed-in person, or, for an
 * administrator picking what a service token may see, as that token's
 * service account through the service token routes.
 */

const get = vi.fn();
vi.mock('@/lib/api', () => ({
  apiClient: { get: (...args: unknown[]) => get(...args) },
  streamSSERequest: vi.fn(),
}));

import { KnowledgeHubApi } from '../api';
import { ChatApi } from '@/chat/api';
import { knowledgeHubBrowseRoute } from '../knowledge-hub-viewer';

const ACCOUNT = '507f1f77bcf86cd799439012';

beforeEach(() => {
  get.mockReset();
  get.mockResolvedValue({ data: { items: [], pagination: null } });
});

describe('knowledgeHubBrowseRoute', () => {
  it("is the person's own knowledge hub without an account", () => {
    expect(knowledgeHubBrowseRoute(null)).toEqual({ base: '/api/v1/knowledgeBase', params: {} });
    expect(knowledgeHubBrowseRoute(undefined)).toEqual({ base: '/api/v1/knowledgeBase', params: {} });
  });

  it("is the service token routes, naming the account, with one", () => {
    expect(knowledgeHubBrowseRoute(ACCOUNT)).toEqual({
      base: '/api/v1/service-tokens',
      params: { serviceAccountId: ACCOUNT },
    });
  });
});

describe('browsing as a service account', () => {
  it('lists the roots as the account', async () => {
    await ChatApi.listCollectionsForChat({ limit: 10, asServiceAccount: ACCOUNT });
    const [url, config] = get.mock.calls[0];
    expect(url).toBe('/api/v1/service-tokens/knowledge-hub/nodes');
    expect(config.params).toMatchObject({ serviceAccountId: ACCOUNT, limit: 10 });
  });

  it('lists the roots as yourself without one', async () => {
    await ChatApi.listCollectionsForChat({ limit: 10 });
    const [url, config] = get.mock.calls[0];
    expect(url).toBe('/api/v1/knowledgeBase/knowledge-hub/nodes');
    expect(config.params).not.toHaveProperty('serviceAccountId');
  });

  it("opens a node as the account", async () => {
    await KnowledgeHubApi.getNodeChildren('app', 'kb-1', { asServiceAccount: ACCOUNT });
    const [url, config] = get.mock.calls[0];
    expect(url).toBe('/api/v1/service-tokens/knowledge-hub/nodes/app/kb-1');
    expect(config.params).toMatchObject({ serviceAccountId: ACCOUNT });
  });

  it('never shares a request in flight between you and the account', async () => {
    const pending: Array<(value: unknown) => void> = [];
    get.mockImplementation(() => new Promise((resolve) => pending.push(resolve)));
    const mine = KnowledgeHubApi.getNodeChildren('app', 'kb-2', {});
    const theirs = KnowledgeHubApi.getNodeChildren('app', 'kb-2', { asServiceAccount: ACCOUNT });

    expect(get.mock.calls.map(([url]) => url)).toEqual([
      '/api/v1/knowledgeBase/knowledge-hub/nodes/app/kb-2',
      '/api/v1/service-tokens/knowledge-hub/nodes/app/kb-2',
    ]);
    pending.forEach((resolve) => resolve({ data: { items: [] } }));
    await Promise.all([mine, theirs]);
  });

  it('searches as the account, under a node or everywhere', async () => {
    await KnowledgeHubApi.searchNodes({ q: 'budget', asServiceAccount: ACCOUNT });
    await KnowledgeHubApi.searchNodes({ q: 'budget', parent: { nodeType: 'app', id: 'kb-1' }, asServiceAccount: ACCOUNT });
    expect(get.mock.calls.map(([url, config]) => [url, config.params.serviceAccountId])).toEqual([
      ['/api/v1/service-tokens/knowledge-hub/nodes', ACCOUNT],
      ['/api/v1/service-tokens/knowledge-hub/nodes/app/kb-1', ACCOUNT],
    ]);
  });
});
