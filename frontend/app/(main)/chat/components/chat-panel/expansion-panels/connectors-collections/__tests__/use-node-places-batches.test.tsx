/**
 * The place lookup asks a batch at a time, and keeps going until every node it was given is placed: also for long
 * lists (a project may name 200 sources) and when the host renders again without changing anything.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/react';

const hub = vi.hoisted(() => ({ getNodeChildren: vi.fn() }));
vi.mock('@/app/(main)/knowledge-base/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/knowledge-base/api')>()),
  KnowledgeHubApi: hub,
}));

import { useNodePlaces } from '../knowledge-tree';
import { useChatStore } from '@/chat/store';
import { KnowledgeHubViewerContext } from '@/app/(main)/knowledge-base/knowledge-hub-viewer';

vi.setConfig({ testTimeout: 30_000 });

afterEach(() => {
  cleanup();
  hub.getNodeChildren.mockReset();
});

/** Calls the hook, and (with `bailOut`) makes React render it again and throw that render away. */
function Host({ nodes, bailOut }: { nodes: Array<{ id: string; nodeType: string }>; bailOut: boolean }) {
  const [, setTick] = React.useState(0);
  React.useEffect(() => {
    if (!bailOut) return undefined;
    // Set and reset in one batch: React renders the host, sees nothing changed, and bails out.
    const timers = [1, 2].map((ms) =>
      setTimeout(() => {
        setTick(1);
        setTick(0);
      }, ms)
    );
    return () => timers.forEach(clearTimeout);
  }, [bailOut]);
  useNodePlaces(nodes);
  // A second reader of the same store, as the @ menu is.
  useChatStore((s) => s.collectionMetaCache);
  return null;
}

let run = 0;
describe('useNodePlaces with a source the person cannot open', () => {
  it('looks up only the others, whatever type the caller gives it', async () => {
    useChatStore.setState({ collectionMetaCache: { 'hidden-1': { name: '', nodeType: 'hidden', connector: '' } } });
    hub.getNodeChildren.mockResolvedValue({ items: [], pagination: {}, breadcrumbs: [{ id: 'rg-1', name: 'Plans', nodeType: 'recordGroup' }] });
    const nodes = [
      { id: 'hidden-1', nodeType: 'record' },
      { id: 'hidden-2', nodeType: 'hidden' },
      { id: 'rg-1', nodeType: 'recordGroup' },
    ];
    render(<Host nodes={nodes} bailOut={false} />);
    await waitFor(() => expect(useChatStore.getState().collectionMetaCache['rg-1']?.ancestorIds).toEqual([]));
    expect(hub.getNodeChildren.mock.calls.map((call) => call[1])).toEqual(['rg-1']);
  });
});

describe('useNodePlaces with many nodes', () => {
  for (const count of [41, 100, 200]) {
    for (const bailOut of [false, true]) {
      it(`places every one of ${count} nodes${bailOut ? ', also after a render React throws away' : ''}`, async () => {
        run += 1;
        useChatStore.setState({ collectionMetaCache: {} });
        const asked = new Map<string, number>();
        hub.getNodeChildren.mockImplementation(
          (_type: string, id: string) =>
            new Promise((resolve) => {
              asked.set(id, (asked.get(id) ?? 0) + 1);
              setTimeout(() => resolve({ items: [], pagination: {}, breadcrumbs: [{ id: 'hub', name: 'Hub', nodeType: 'app' }, { id, name: id, nodeType: 'recordGroup' }] }), 50);
            })
        );
        const nodes = Array.from({ length: count }, (_, i) => ({ id: `batch${run}-${i}`, nodeType: 'recordGroup' }));
        render(<Host nodes={nodes} bailOut={bailOut} />);
        const placed = () => nodes.filter((node) => useChatStore.getState().collectionMetaCache[node.id]?.ancestorIds).length;
        await waitFor(() => expect(placed()).toBe(count), { timeout: 20_000 });
        // Each node was asked once, and nothing else was.
        expect([...asked.keys()].sort()).toEqual(nodes.map((node) => node.id).sort());
        expect([...asked.values()].every((times) => times === 1)).toBe(true);
      });
    }
  }

  it('keeps at most 20 lookups running at once, however many lists ask', async () => {
    run += 1;
    useChatStore.setState({ collectionMetaCache: {} });
    let open = 0;
    let peak = 0;
    let asked = 0;
    hub.getNodeChildren.mockImplementation(
      (_type: string, id: string) =>
        new Promise((resolve) => {
          asked += 1;
          open += 1;
          peak = Math.max(peak, open);
          setTimeout(() => {
            open -= 1;
            resolve({ items: [], pagination: {}, breadcrumbs: [{ id, name: id, nodeType: 'recordGroup' }] });
          }, 20 + (asked % 7) * 10);
        })
    );
    const nodes = Array.from({ length: 120 }, (_, i) => ({ id: `pool${run}-${i}`, nodeType: 'recordGroup' }));
    render(
      <>
        <Host nodes={nodes.slice(0, 60)} bailOut={false} />
        <Host nodes={nodes.slice(60)} bailOut={false} />
      </>
    );
    await waitFor(() => expect(nodes.every((node) => useChatStore.getState().collectionMetaCache[node.id]?.ancestorIds)).toBe(true), { timeout: 20_000 });
    expect(asked).toBe(120);
    expect(peak).toBeLessThanOrEqual(20);
  });

  it('goes on to the next nodes when lookups made as another viewer are refused', async () => {
    run += 1;
    useChatStore.setState({ collectionMetaCache: {} });
    const viewer = { id: `svc-${run}`, base: '/api/v1/other', params: { as: 'svc' } };
    const asked = new Set<string>();
    // Refused for the viewer: nothing is cached, so no place changes.
    hub.getNodeChildren.mockImplementation((_type: string, id: string) => {
      asked.add(id);
      return new Promise((_resolve, reject) => setTimeout(() => reject({ statusCode: 404 }), 10));
    });
    const nodes = Array.from({ length: 45 }, (_, i) => ({ id: `refused${run}-${i}`, nodeType: 'folder' }));
    render(
      <KnowledgeHubViewerContext.Provider value={viewer}>
        <Host nodes={nodes} bailOut={false} />
      </KnowledgeHubViewerContext.Provider>
    );
    await waitFor(() => expect(asked.size).toBe(45), { timeout: 20_000 });
    expect(nodes.some((node) => useChatStore.getState().collectionMetaCache[node.id]?.unavailable)).toBe(false);
  });
});
