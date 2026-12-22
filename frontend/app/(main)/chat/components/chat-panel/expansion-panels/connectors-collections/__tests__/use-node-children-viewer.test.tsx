/**
 * A page of children belongs to the node and the viewer it was asked for. A
 * page asked before a change is dropped, even when the change comes back to
 * the same node and viewer (A, then B, then A).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import React from 'react';
import { act, cleanup, renderHook } from '@testing-library/react';

const hub = vi.hoisted(() => ({ getNodeChildren: vi.fn() }));
vi.mock('@/app/(main)/knowledge-base/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/knowledge-base/api')>()),
  KnowledgeHubApi: hub,
}));

import { useNodeChildren } from '../knowledge-tree';
import { KnowledgeHubViewerContext } from '@/app/(main)/knowledge-base/knowledge-hub-viewer';

const node = (id: string) => ({ id, name: id, nodeType: 'folder' });
const page = (ids: string[], nextCursor: string | null) => ({
  items: ids.map(node),
  pagination: { nextCursor },
});

afterEach(cleanup);
beforeEach(() => hub.getNodeChildren.mockReset());

// One object per id, as a memoised provider value would be.
const viewers = new Map<string, { id: string; base: string; params: Record<string, string> }>();
const viewerOf = (id: string) => {
  if (!viewers.has(id)) viewers.set(id, { id, base: '/api/v1/other', params: { as: id } });
  return viewers.get(id)!;
};

function renderAs(viewer: { current: string }) {
  return renderHook(() => useNodeChildren('kb', 'kb-1'), {
    wrapper: ({ children }: { children: React.ReactNode }) => (
      <KnowledgeHubViewerContext.Provider value={viewerOf(viewer.current)}>{children}</KnowledgeHubViewerContext.Provider>
    ),
  });
}

describe('children asked as a viewer that changed back', () => {
  for (const outcome of ['success', 'failure'] as const) {
    it(`drops a late page-two ${outcome} for A after A, B and A again`, async () => {
      let settleOld: { resolve: (v: unknown) => void; reject: (e: unknown) => void } | undefined;
      hub.getNodeChildren
        .mockResolvedValueOnce(page(['a-1'], 'cursor-2'))
        .mockImplementationOnce(() => new Promise((resolve, reject) => (settleOld = { resolve, reject })))
        .mockResolvedValueOnce(page(['b-1'], null))
        .mockResolvedValueOnce(page(['a-new'], null));
      const viewer = { current: 'svc-a' };
      const hook = renderAs(viewer);
      await act(async () => {});

      act(() => hook.result.current.loadMore());
      viewer.current = 'svc-b';
      hook.rerender();
      await act(async () => {});
      viewer.current = 'svc-a';
      hook.rerender();
      await act(async () => {});
      expect(hook.result.current.items.map((item) => item.id)).toEqual(['a-new']);

      await act(async () => {
        if (outcome === 'success') settleOld?.resolve(page(['stale'], 'cursor-3'));
        else settleOld?.reject(new Error('late failure'));
      });

      expect(hook.result.current.items.map((item) => item.id)).toEqual(['a-new']);
      expect(hook.result.current.nextCursor).toBeNull();
      expect(hook.result.current.status).toBe('ready');
    });
  }
});
