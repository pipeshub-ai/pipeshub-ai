'use client';

import type React from 'react';

export interface SearchFilterRowExtras {
  /** More controls at the end of the results page's filter row. */
  controls: React.ReactNode;
  /** True while one of them holds a value: the row then stays, even when the search found nothing, so it can be cleared. */
  active: boolean;
  /** Empties them and searches again: the row's "Clear all" clears them with its own filters. */
  clear: () => void;
}

/**
 * Filters of the results page that change what the server is asked, rather than narrowing what it already returned:
 * a choice calls `searchAgain`, which runs the same query again. Builds plug in via config.ts; this one adds none.
 */
export function useSearchFilterRowExtras(_searchAgain: () => void): SearchFilterRowExtras {
  return { controls: null, active: false, clear: () => undefined };
}
