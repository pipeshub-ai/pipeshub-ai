import { beforeEach, describe, expect, it, vi } from 'vitest';

/**
 * The knowledge hub is browsed as the signed-in person, or as another viewer
 * through the route that viewer names.
 */

const get = vi.fn();
vi.mock('@/lib/api', () => ({
  apiClient: { get: (...args: unknown[]) => get(...args) },
  streamSSERequest: vi.fn(),
}));

import { KnowledgeHubApi } from '../api';
import { ChatApi } from '@/chat/api';
import { knowledgeHubBrowseRoute, type KnowledgeHubViewer } from '../knowledge-hub-viewer';

const VIEWER: KnowledgeHubViewer = { id: 'viewer-1', base: '/api/v1/other', params: { as: 'viewer-1' } };

beforeEach(() => {
  get.mockReset();
  get.mockResolvedValue({ data: { items: [], pagination: null } });
});

describe('knowledgeHubBrowseRoute', () => {
  it("is the person's own knowledge hub without a viewer", () => {
    expect(knowledgeHubBrowseRoute(null)).toEqual({ base: '/api/v1/knowledgeBase', params: {} });
    expect(knowledgeHubBrowseRoute(undefined)).toEqual({ base: '/api/v1/knowledgeBase', params: {} });
  });

  it("is the viewer's route and query with one", () => {
    expect(knowledgeHubBrowseRoute(VIEWER)).toEqual({ base: '/api/v1/other', params: { as: 'viewer-1' } });
  });
});

describe('browsing as another viewer', () => {
  it('lists the roots as the viewer', async () => {
    await ChatApi.listCollectionsForChat({ limit: 10, viewer: VIEWER });
    const [url, config] = get.mock.calls[0];
    expect(url).toBe('/api/v1/other/knowledge-hub/nodes');
    expect(config.params).toMatchObject({ as: 'viewer-1', limit: 10 });
  });

  it('lists the roots as yourself without one', async () => {
    await ChatApi.listCollectionsForChat({ limit: 10 });
    const [url, config] = get.mock.calls[0];
    expect(url).toBe('/api/v1/knowledgeBase/knowledge-hub/nodes');
    expect(config.params).not.toHaveProperty('as');
  });

  it('opens a node as the viewer', async () => {
    await KnowledgeHubApi.getNodeChildren('app', 'kb-1', { viewer: VIEWER });
    const [url, config] = get.mock.calls[0];
    expect(url).toBe('/api/v1/other/knowledge-hub/nodes/app/kb-1');
    expect(config.params).toMatchObject({ as: 'viewer-1' });
  });

  it('never shares a request in flight between you and the viewer', async () => {
    const pending: Array<(value: unknown) => void> = [];
    get.mockImplementation(() => new Promise((resolve) => pending.push(resolve)));
    const mine = KnowledgeHubApi.getNodeChildren('app', 'kb-2', {});
    const theirs = KnowledgeHubApi.getNodeChildren('app', 'kb-2', { viewer: VIEWER });

    expect(get.mock.calls.map(([url]) => url)).toEqual([
      '/api/v1/knowledgeBase/knowledge-hub/nodes/app/kb-2',
      '/api/v1/other/knowledge-hub/nodes/app/kb-2',
    ]);
    pending.forEach((resolve) => resolve({ data: { items: [] } }));
    await Promise.all([mine, theirs]);
  });

  it('searches as the viewer, under a node or everywhere', async () => {
    await KnowledgeHubApi.searchNodes({ q: 'budget', viewer: VIEWER });
    await KnowledgeHubApi.searchNodes({ q: 'budget', parent: { nodeType: 'app', id: 'kb-1' }, viewer: VIEWER });
    expect(get.mock.calls.map(([url, config]) => [url, config.params.as])).toEqual([
      ['/api/v1/other/knowledge-hub/nodes', 'viewer-1'],
      ['/api/v1/other/knowledge-hub/nodes/app/kb-1', 'viewer-1'],
    ]);
  });
});
