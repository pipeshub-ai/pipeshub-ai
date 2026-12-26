import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, renderHook } from '@testing-library/react';

// A config that has no pick-lock hook at all must behave exactly like one whose hook answers null.
vi.mock('@/config', async (importOriginal) => {
  const { useRecordPickLock: _hook, ...rest } = await importOriginal<typeof import('@/config')>();
  return rest;
});

import { useNodeSelection } from '../knowledge-tree';

const node = (nodeType: string, id = 'n1') => ({ id, name: 'Doc', nodeType, ancestorIds: [], hasChildren: false }) as never;
const filters = (records: string[] = []) => ({ apps: [], kb: [], recordGroups: [], records });
const run = (n: ReturnType<typeof node>, f = filters()) =>
  renderHook(() => useNodeSelection(n, { filters: f, onSelectionChange: () => {} } as never)).result.current;

afterEach(() => cleanup());

describe('a config with no pick-lock hook', () => {
  it('renders the selection for every node type, all selectable, nothing shown', () => {
    for (const type of ['record', 'folder', 'recordGroup', 'app', 'kb']) {
      const sel = run(node(type));
      expect(sel.locked).toBe(false);
      expect(sel.pickLockReason).toBeNull();
    }
  });

  it('leaves a picked file removable and an unpicked one pickable', () => {
    expect(run(node('record'), filters(['n1'])).locked).toBe(false);
    expect(run(node('record')).locked).toBe(false);
  });
});
