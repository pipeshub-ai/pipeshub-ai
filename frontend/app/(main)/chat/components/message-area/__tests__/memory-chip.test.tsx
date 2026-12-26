/** ADR-MEM-03 D2: the answer says what its turn kept, whatever wrote it. */
import { describe, expect, it } from 'vitest';
import { memoryChipState } from '../memory-chip';
import type { MessagePart } from '../../../types';

const remembered: MessagePart[] = [
  { type: 'tool_call', status: 'completed', toolName: 'remember' } as MessagePart,
];
const counted = (saved: number, waiting: number, settling = 0) => ({ saved, waiting, settling });

describe('memoryChipState', () => {
  it('before Node counted the turn, a completed remember step says saved, nothing else says anything', () => {
    expect(memoryChipState(remembered, null)).toBe('saved');
    expect(memoryChipState([], null)).toBe(null);
    expect(memoryChipState(undefined, null)).toBe(null);
  });

  it('a fact kept by the after-turn pass, with no step in the answer, is said', () => {
    expect(memoryChipState([], counted(1, 0))).toBe('saved');
  });

  it('kept for review is told apart from saved; anything saved wins', () => {
    expect(memoryChipState(remembered, counted(0, 1))).toBe('waiting');
    expect(memoryChipState([], counted(1, 2))).toBe('saved');
  });

  it('once settled, the count decides: a discarded remember says nothing', () => {
    expect(memoryChipState(remembered, counted(0, 0))).toBe(null);
  });

  it('still settling, the answer\'s own step speaks for it', () => {
    expect(memoryChipState(remembered, counted(0, 0, 1))).toBe('saved');
    expect(memoryChipState([], counted(0, 0, 1))).toBe(null);
  });
});
