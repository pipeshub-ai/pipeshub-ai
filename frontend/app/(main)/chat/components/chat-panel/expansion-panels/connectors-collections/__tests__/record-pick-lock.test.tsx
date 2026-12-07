import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, renderHook } from '@testing-library/react';

// What the build's hook returns; undefined runs the hook this build ships.
const lock = vi.hoisted(() => ({ reason: undefined as string | null | undefined }));
vi.mock('@/config', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/config')>();
  return { ...actual, useRecordPickLock: () => (lock.reason === undefined ? actual.useRecordPickLock() : lock.reason) };
});

import { useNodeSelection } from '../knowledge-tree';
import { useRecordPickLock } from '@/app/(main)/chat/hooks/use-extra-filter-chips';

const node = (nodeType: string, id = 'n1') => ({ id, name: 'Doc', nodeType, ancestorIds: [], hasChildren: false }) as never;
const filters = (records: string[] = []) => ({ apps: [], kb: [], recordGroups: [], records });
const run = (n: ReturnType<typeof node>, f = filters()) =>
  renderHook(() => useNodeSelection(n, { filters: f, onSelectionChange: () => {} } as never)).result.current;

afterEach(() => {
  cleanup();
  lock.reason = undefined;
});

describe('picking files and folders while a build\'s own filter forbids it', () => {
  it('the default hook says nothing locks a pick', () => {
    expect(renderHook(() => useRecordPickLock()).result.current).toBeNull();
  });

  it('with the default hook every node is selectable and no reason is shown (all node types)', () => {
    for (const type of ['record', 'folder', 'recordGroup', 'app', 'kb']) {
      const sel = run(node(type));
      expect(sel.locked).toBe(false);
      expect(sel.pickLockReason).toBeNull();
    }
  });

  it('locks a file and a folder, with the reason, but not a collection or app', () => {
    lock.reason = 'Picking files is off right now.';
    expect(run(node('record')).pickLockReason).toBe(lock.reason);
    expect(run(node('folder')).locked).toBe(true);
    expect(run(node('recordGroup')).locked).toBe(false);
    expect(run(node('app')).locked).toBe(false);
  });

  it('leaves an already picked file removable', () => {
    lock.reason = 'x';
    expect(run(node('record'), filters(['n1'])).locked).toBe(false);
  });

  it('locks a folder that has a pick under it, so the pick cannot be swapped for the folder', async () => {
    lock.reason = 'x';
    const { useChatStore } = await import('@/chat/store');
    useChatStore.getState().setCollectionMetaCache({ d1: { name: 'd', nodeType: 'record', connector: '', ancestorIds: ['n1'] } } as never);
    const sel = run(node('folder', 'n1'), filters(['d1']));
    expect(sel.state).toBe('indeterminate');
    expect(sel.locked).toBe(true);
    expect(sel.pickLockReason).toBe('x');
  });

  it('leaves a folder with a pick under it selectable when nothing locks picks', async () => {
    const { useChatStore } = await import('@/chat/store');
    useChatStore.getState().setCollectionMetaCache({ d1: { name: 'd', nodeType: 'record', connector: '', ancestorIds: ['n1'] } } as never);
    expect(run(node('folder', 'n1'), filters(['d1'])).locked).toBe(false);
  });
});
