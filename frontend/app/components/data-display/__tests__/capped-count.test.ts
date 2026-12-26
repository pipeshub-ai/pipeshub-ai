import { describe, expect, it } from 'vitest';
import { cappedFloor, formatCappedCount } from '../capped-count';

describe('a capped total is a stable floor', () => {
  it.each([[122, 100], [119, 100], [155, 100], [160, 100], [2400, 1000], [2500, 2500], [49, 49], [0, 0], [50, 50], [99, 50], [60000, 50000], [123456, 50000]])('%i gives %i', (n, want) => {
    expect(cappedFloor(n)).toBe(want);
  });

  it('formats in the reader\'s locale', () => {
    expect(formatCappedCount(2400, 'en-US')).toBe('1,000');
    expect(formatCappedCount(2400, 'de-DE')).toBe('1.000');
    expect(formatCappedCount(122, 'en-US')).toBe('100');
  });
});
