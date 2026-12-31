import { describe, expect, it } from 'vitest';
import { everyNth, ticks } from '../scale';

describe('the axis of a chart', () => {
  it.each([
    [0, [0, 1]],
    [1, [0, 1]],
    [3, [0, 1, 2, 3]],
    [7, [0, 2, 4, 6, 8]],
    [40, [0, 10, 20, 30, 40]],
    [1210, [0, 500, 1000, 1500]],
  ])('%i: whole, round numbers from 0 that reach the largest', (max, expected) => {
    expect(ticks(max)).toEqual(expected);
  });

  it('labels a few of many months, always the last', () => {
    expect(everyNth(3, 4)).toEqual([0, 1, 2]);
    expect(everyNth(20, 4)).toEqual([4, 9, 14, 19]);
    expect(everyNth(1, 4)).toEqual([0]);
  });
});
