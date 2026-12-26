import { describe, expect, it } from 'vitest';
import { idsInRange, isPlainRowClick, nextSelection } from '../table-selection';

const ids = ['a', 'b', 'c', 'd', 'e'];

describe('shift-click selects a range', () => {
  it('takes every row between anchor and target, in either direction', () => {
    expect(idsInRange(ids, 'b', 'd')).toEqual(['b', 'c', 'd']);
    expect(idsInRange(ids, 'd', 'b')).toEqual(['b', 'c', 'd']);
  });

  it('falls back to the clicked row when the anchor is gone', () => {
    expect(idsInRange(ids, null, 'c')).toEqual(['c']);
    expect(idsInRange(ids, 'zz', 'c')).toEqual(['c']);
    expect(idsInRange(ids, 'a', 'zz')).toEqual([]);
  });

  it('sets the whole range to the clicked row\'s new state', () => {
    expect([...nextSelection(new Set(['a']), ids, 'a', 'c', true)].sort()).toEqual(['a', 'b', 'c']);
    // d was selected, so the range b..d is cleared, a stays
    expect([...nextSelection(new Set(['a', 'b', 'c', 'd']), ids, 'b', 'd', true)].sort()).toEqual(['a']);
  });

  it('a plain click toggles one row', () => {
    expect([...nextSelection(new Set(['a']), ids, 'a', 'd', false)].sort()).toEqual(['a', 'd']);
    expect([...nextSelection(new Set(['a', 'd']), ids, 'a', 'd', false)]).toEqual(['a']);
  });
});

describe('a row click leaves text selection and drags alone', () => {
  it('opens on a still click', () => {
    expect(isPlainRowClick({ x: 10, y: 10 }, { clientX: 12, clientY: 9 }, '')).toBe(true);
    expect(isPlainRowClick(null, { clientX: 0, clientY: 0 }, '')).toBe(true);
  });

  it('does not open when text is selected or the pointer travelled', () => {
    expect(isPlainRowClick({ x: 10, y: 10 }, { clientX: 10, clientY: 10 }, 'ada@example.com')).toBe(false);
    expect(isPlainRowClick({ x: 10, y: 10 }, { clientX: 30, clientY: 10 }, '')).toBe(false);
  });
});
