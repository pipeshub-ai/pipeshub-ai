import { describe, expect, it } from 'vitest';
import { renderHook } from '@testing-library/react';
import { pillStripVisible, useHasExtraFilterChips } from '../hooks/use-extra-filter-chips';

/** The rule the composer had before the seam existed. */
const before = (inlineFilterPanelOpen: boolean, inlinePanelOpen: boolean, showRow: boolean, pasted: number) =>
  inlineFilterPanelOpen ? showRow : !inlinePanelOpen && (showRow || pasted > 0);

describe('extra filter chips seam: this build has none, and the pill strip is unchanged', () => {
  it('the default hook says there are no extra chips', () => {
    expect(renderHook(() => useHasExtraFilterChips()).result.current).toBe(false);
  });

  it('with no extra chips the strip shows in exactly the cases it always did (full truth table)', () => {
    for (const a of [false, true]) for (const b of [false, true]) for (const c of [false, true]) for (const n of [0, 2]) {
      expect(pillStripVisible({ inlineFilterPanelOpen: a, inlinePanelOpen: b, showSelectedCollectionsRow: c, hasExtraFilterChips: false, pastedTextCount: n }))
        .toBe(before(a, b, c, n));
    }
  });

  it('an extra chip shows the strip even with no source selected, but never while an inline panel hides it', () => {
    expect(pillStripVisible({ inlineFilterPanelOpen: false, inlinePanelOpen: false, showSelectedCollectionsRow: false, hasExtraFilterChips: true, pastedTextCount: 0 })).toBe(true);
    expect(pillStripVisible({ inlineFilterPanelOpen: false, inlinePanelOpen: true, showSelectedCollectionsRow: false, hasExtraFilterChips: true, pastedTextCount: 0 })).toBe(false);
  });
});
