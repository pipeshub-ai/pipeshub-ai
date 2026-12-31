'use client';

import { useCallback, useEffect, useRef } from 'react';
import type { KnowledgeHubApiResponse, KnowledgeHubQueryParams } from '../types';

type Pagination = KnowledgeHubApiResponse['pagination'];
type Total = Pick<Pagination, 'totalItems' | 'totalCapped'>;

/** As long as the server keeps the total that a listing's cursors carry. */
const KEPT_MS = 5 * 60_000;

/** `pagination` with the total that was counted on its own. An "at least" is never less than what the page itself found. */
export function withTotal<T extends Total>(pagination: T, counted: Total): T {
  return { ...pagination, totalItems: counted.totalCapped ? Math.max(pagination.totalItems, counted.totalItems) : counted.totalItems, totalCapped: counted.totalCapped };
}

/**
 * A very long listing answers its rows at once, with a total of "at least 10,000" (`exactTotalAvailable`). The exact one is
 * then asked for beside the rows, so that they never wait for a long count, and kept for the listing's other pages, whose
 * cursors carry the first page's total.
 *
 * The function returned gives a page's pagination with the total known by now. `place` and `params` are the listing's own
 * request, `ask` sends it with other parameters, and `show` gets the total once it is counted, unless another listing was
 * answered meanwhile. The first page counts again (rows may have come or gone), except for a `quiet` refresh.
 */
export function useExactTotal() {
  const kept = useRef<(Total & { listing: string; at: number }) | null>(null);
  const asking = useRef<{ listing: string; controller: AbortController } | null>(null);
  useEffect(() => () => asking.current?.controller.abort(), []);

  return useCallback((
    place: unknown,
    params: Partial<KnowledgeHubQueryParams>,
    pagination: Pagination,
    ask: (params: Partial<KnowledgeHubQueryParams>, signal: AbortSignal) => Promise<KnowledgeHubApiResponse>,
    show: (counted: Total) => void,
    quiet = false,
  ): Pagination => {
    const asked = { ...params, cursor: undefined, page: undefined, limit: 1, include: 'exactTotal' };
    const listing = JSON.stringify([place, asked]);
    const exact = !!pagination && !pagination.totalCapped; // a count under way, or kept, has nothing to add, and could be older
    if (asking.current && (exact || asking.current.listing !== listing)) {
      asking.current.controller.abort();
      asking.current = null;
    }
    if (exact || kept.current?.listing !== listing || Date.now() - kept.current.at > KEPT_MS) kept.current = null;
    if (!pagination?.totalCapped || !pagination.exactTotalAvailable) return pagination;

    const first = !params.cursor && !params.page && !quiet;
    if (first || (!kept.current && !asking.current)) {
      asking.current?.controller.abort();
      const controller = new AbortController();
      asking.current = { listing, controller };
      ask(asked, controller.signal)
        .then(({ pagination: { totalItems, totalCapped } }): Total => ({ totalItems, totalCapped }))
        // Not told: the "at least" on screen stays, and the listing's other pages do not ask again.
        .catch((): Total => ({ totalItems: 0, totalCapped: true }))
        .then((counted) => {
          if (controller.signal.aborted) return;
          asking.current = null;
          kept.current = { ...counted, listing, at: Date.now() };
          show(counted);
        });
    }
    return kept.current ? withTotal(pagination, kept.current) : pagination;
  }, []);
}
