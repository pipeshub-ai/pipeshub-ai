import { create } from 'zustand';

/**
 * Which view of the Filters panel a chip asked for ("author", "editor", "date" or an extra kind's key). The panel can be
 * in the popover, the compact menu or the phone sheet, so the chip leaves the ask here instead of passing it through
 * every host. The panel takes it when it opens, or when it is already open.
 */
interface FiltersNavState {
  request: string | null;
  /** Set by an open panel that is not on its home view: steps back one view and says whether it did. */
  stepBack: (() => boolean) | null;
}

export const useFiltersNav = create<FiltersNavState>(() => ({ request: null, stepBack: null }));

export const requestFiltersView = (view: string | null): void => useFiltersNav.setState({ request: view });

/** Reads and clears the pending ask. */
export function takeFiltersViewRequest(): string | null {
  const { request } = useFiltersNav.getState();
  if (request !== null) useFiltersNav.setState({ request: null });
  return request;
}

/** The view a chip of this field opens. A chip with no view of its own (kept clauses) opens home. */
export function viewForChipField(field: string): string {
  if (field === 'people') return 'author';
  if (field === 'modifiers') return 'editor';
  if (field === 'date') return 'date';
  if (field === 'others') return 'home';
  return `group:${field}`;
}
