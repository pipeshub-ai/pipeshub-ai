import { describe, expect, it } from 'vitest';
import { FakeChatLists } from '../rail-probe.helper';

/** Reads of Your chats counted after a page load at 100, with the live connection up at `connects`. */
function counted(connects: number[], reads: number[]): number {
  const lists = new FakeChatLists({ owned: 1, pinned: 0, shared: 1 });
  const seen = lists as unknown as { loads: number[]; connects: number[] };
  seen.loads.push(100);
  seen.connects.push(...connects);
  lists.requests.push(...reads.map((t) => ({ t, kind: 'owned' as const, done: true })));
  return lists.count('owned', 100);
}

describe('the reads a rail measurement counts', () => {
  it('counts a repeat read that nothing explains', () => {
    expect(counted([], [110, 150])).toBe(2);
    expect(counted([155], [110, 150])).toBe(2);
  });

  it('leaves out one catch-up read once the live connection is up, and no more', () => {
    expect(counted([120], [110, 150])).toBe(1);
    expect(counted([105], [110, 900])).toBe(1);
    expect(counted([120], [110, 150, 160])).toBe(2);
  });
});
