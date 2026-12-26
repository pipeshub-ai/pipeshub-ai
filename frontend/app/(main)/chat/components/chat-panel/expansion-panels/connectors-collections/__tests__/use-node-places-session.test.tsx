/**
 * Where a selected node sits in the tree is looked up once and kept with the
 * chat store. At session end both are forgotten, so the next person (maybe
 * sharing the same collections) looks the places up again.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import React from 'react';
import { act, cleanup, renderHook } from '@testing-library/react';

const hub = vi.hoisted(() => ({ getNodeChildren: vi.fn() }));
vi.mock('@/app/(main)/knowledge-base/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/knowledge-base/api')>()),
  KnowledgeHubApi: hub,
}));

import { clearSessionCache } from '@/lib/api/session-cache';
import { useNodePlaces } from '../knowledge-tree';
import { useChatStore } from '@/chat/store';
import { KnowledgeHubViewerContext } from '@/app/(main)/knowledge-base/knowledge-hub-viewer';

const node = [{ id: 'folder-1', nodeType: 'folder' }];

// A hook left mounted by an earlier test would ask again once the session cache is cleared.
afterEach(cleanup);

beforeEach(() => {
  clearSessionCache();
  hub.getNodeChildren.mockReset().mockResolvedValue({
    breadcrumbs: [
      { id: 'kb-1', name: 'Finance', nodeType: 'kb' },
      { id: 'folder-1', name: 'Q3', nodeType: 'folder' },
    ],
  });
});

describe('node places at session end', () => {
  it('a node looked up in the last session is looked up again in the next one', async () => {
    const first = renderHook(() => useNodePlaces(node));
    await act(async () => {});
    expect(hub.getNodeChildren).toHaveBeenCalledTimes(1);
    first.unmount();

    // Same session: the place is known, so no second lookup.
    renderHook(() => useNodePlaces(node)).unmount();
    await act(async () => {});
    expect(hub.getNodeChildren).toHaveBeenCalledTimes(1);

    clearSessionCache();
    renderHook(() => useNodePlaces(node));
    await act(async () => {});

    expect(hub.getNodeChildren).toHaveBeenCalledTimes(2);
  });
});

describe('node places while browsing as another viewer', () => {
  const VIEWER = { id: 'svc-1', base: '/api/v1/other', params: { as: 'svc-1' } };
  const asAccount = ({ children }: { children: React.ReactNode }) => (
    <KnowledgeHubViewerContext.Provider value={VIEWER}>{children}</KnowledgeHubViewerContext.Provider>
  );

  it('looks the place up as the viewer, even when it was already asked as yourself', async () => {
    // An answer that places nothing, so nothing is cached or retried.
    hub.getNodeChildren.mockResolvedValue({ breadcrumbs: [] });
    renderHook(() => useNodePlaces([{ id: 'folder-9', nodeType: 'folder' }]));
    await act(async () => {});
    renderHook(() => useNodePlaces([{ id: 'folder-9', nodeType: 'folder' }]), { wrapper: asAccount });
    await act(async () => {});

    expect(hub.getNodeChildren).toHaveBeenCalledTimes(2);
    expect(hub.getNodeChildren.mock.lastCall?.[2]).toMatchObject({ viewer: VIEWER });
  });

  it("does not mark a node the viewer cannot open as one you cannot open", async () => {
    // The mark is kept with the chat store, which your own chat reads.
    hub.getNodeChildren.mockRejectedValue({ statusCode: 404 });
    renderHook(() => useNodePlaces([{ id: 'folder-404', nodeType: 'folder' }]), { wrapper: asAccount });
    await act(async () => {});

    expect(hub.getNodeChildren).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState().collectionMetaCache['folder-404']?.unavailable).toBeUndefined();
  });

  it('looks up as the viewer a node you could not open yourself, and keeps your mark', async () => {
    hub.getNodeChildren.mockRejectedValueOnce({ statusCode: 404 });
    renderHook(() => useNodePlaces([{ id: 'folder-1', nodeType: 'folder' }]));
    await act(async () => {});
    expect(useChatStore.getState().collectionMetaCache['folder-1']).toMatchObject({ ancestorIds: [], unavailable: true });

    renderHook(() => useNodePlaces([{ id: 'folder-1', nodeType: 'folder' }]), { wrapper: asAccount });
    await act(async () => {});

    expect(hub.getNodeChildren).toHaveBeenCalledTimes(2);
    expect(hub.getNodeChildren.mock.lastCall?.[2]).toMatchObject({ viewer: VIEWER });
    expect(useChatStore.getState().collectionMetaCache['folder-1']).toMatchObject({ ancestorIds: ['kb-1'], unavailable: true });
  });

  it.each([400, 401, 408, 422, 429])('does not read %i as a refusal: the source may well open', async (statusCode) => {
    hub.getNodeChildren.mockRejectedValue({ statusCode });
    renderHook(() => useNodePlaces([{ id: `folder-${statusCode}`, nodeType: 'folder' }]));
    await act(async () => {});

    expect(useChatStore.getState().collectionMetaCache[`folder-${statusCode}`]?.unavailable).toBeUndefined();
  });

  it('asks for the place again once a source that was refused opens without one', async () => {
    hub.getNodeChildren.mockRejectedValueOnce({ statusCode: 404 });
    renderHook(() => useNodePlaces([{ id: 'folder-1', nodeType: 'folder' }]));
    await act(async () => {});
    expect(hub.getNodeChildren).toHaveBeenCalledTimes(1);

    // As `checkSources` leaves it when its own answer names no place.
    act(() =>
      useChatStore.setState({
        collectionMetaCache: { 'folder-1': { name: '', nodeType: 'folder', connector: '', unavailable: false } },
      }),
    );
    await act(async () => {});
    expect(hub.getNodeChildren).toHaveBeenCalledTimes(2);
    expect(useChatStore.getState().collectionMetaCache['folder-1'].ancestorIds).toEqual(['kb-1']);
  });

  it('still marks one you cannot open yourself', async () => {
    hub.getNodeChildren.mockRejectedValue({ statusCode: 404 });
    renderHook(() => useNodePlaces([{ id: 'folder-405', nodeType: 'folder' }]));
    await act(async () => {});

    expect(useChatStore.getState().collectionMetaCache['folder-405']?.unavailable).toBe(true);
  });
});
