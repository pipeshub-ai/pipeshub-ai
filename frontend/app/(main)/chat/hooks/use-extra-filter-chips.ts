/**
 * True while an edition's own filter chip is chosen, so the composer shows its pill strip even with no source selected.
 * This build has none. Editions plug in via config.ts.
 */
export function useHasExtraFilterChips(): boolean {
  return false;
}

/**
 * Why picking files is off right now, or null when it is on. A build whose own filter cannot combine with
 * a file pick returns the reason to show. This build has none. Builds plug in via config.ts.
 */
export function useRecordPickLock(): string | null {
  return null;
}

/**
 * Whether the composer shows its pill strip. With no extra chips this is exactly the rule the composer always had:
 * a source or tool is selected (or a text is pasted, while no panel is open inline).
 */
export function pillStripVisible(o: {
  inlineFilterPanelOpen: boolean;
  inlinePanelOpen: boolean;
  showSelectedCollectionsRow: boolean;
  hasExtraFilterChips: boolean;
  pastedTextCount: number;
}): boolean {
  const { inlineFilterPanelOpen, inlinePanelOpen, showSelectedCollectionsRow, hasExtraFilterChips, pastedTextCount } = o;
  return inlineFilterPanelOpen
    ? showSelectedCollectionsRow || hasExtraFilterChips
    : !inlinePanelOpen && (showSelectedCollectionsRow || hasExtraFilterChips || pastedTextCount > 0);
}
