import { describe, it, expect } from 'vitest';
import type { Node } from '@xyflow/react';
import { resolvePremiumDropPosition } from '../drop-position';
import type { FlowNodeData } from '../types';

// The agent card as drawn: far taller than the estimate for its type.
const agent = {
  id: 'agent',
  type: 'flowNode',
  position: { x: 0, y: 0 },
  measured: { width: 340, height: 1200 },
  data: { id: 'agent', type: 'agent-core', label: 'Agent', config: {} } as unknown as FlowNodeData,
} as Node<FlowNodeData>;

describe('where a new block lands', () => {
  it('lands where it was dropped when nothing is there', () => {
    expect(resolvePremiumDropPosition({ x: 1000, y: 100 }, 'app-confluence', [agent])).toEqual({ x: 860, y: -20 });
  });

  it('dropped on the middle of a tall card, lands beside it, clear of its measured size', () => {
    const at = resolvePremiumDropPosition({ x: 170, y: 600 }, 'app-confluence', [agent]);
    const clear = at.x + 276 <= 0 || at.x >= 340 || at.y + 240 <= 0 || at.y >= 1200;
    expect(clear).toBe(true);
    // Beside it (left or right), not past either end of it: the nearest free spot.
    expect(at.y).toBeGreaterThan(0);
    expect(at.y).toBeLessThan(1200);
  });
});
