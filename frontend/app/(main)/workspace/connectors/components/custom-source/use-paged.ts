import { useRef } from 'react';
import useSWR, { unstable_serialize, useSWRConfig } from 'swr';
import { SWR_NS } from '@/lib/api/swr-cache';
import type { Page } from './api';

/**
 * A list read page by page by cursor, as one SWR entry: an in-place account switch clears it, which it would not
 * do for `useSWRInfinite`. A failed read keeps what is already shown.
 */
export function usePaged<T>(kind: string, sourceId: string, read: (cursor: string | null) => Promise<Page<T>>) {
  const pages = useRef(1);
  const key = [SWR_NS.customSources, kind, sourceId];
  const { cache } = useSWRConfig();
  const { data, error, isValidating, mutate } = useSWR(
    key,
    async () => {
      // A list left and opened again is read as far as it had been.
      pages.current = Math.max(pages.current, cache.get(unstable_serialize(key))?.data?.depth ?? 1);
      const items: T[] = [];
      let cursor: string | null = null;
      for (let n = 0; n < pages.current; n += 1) {
        const page = await read(cursor);
        items.push(...page.items);
        cursor = page.nextCursor;
        if (!cursor) break;
      }
      return { items, hasMore: cursor !== null, depth: pages.current };
    },
    // A retry on a timer would repeat a refusal for ever; the screen has its own "Try again".
    { shouldRetryOnError: false },
  );
  return {
    items: data?.items,
    error,
    busy: isValidating,
    hasMore: data?.hasMore ?? false,
    more: () => {
      // After a failed read this asks for the same pages again.
      if (!error) pages.current = Math.max(pages.current, data?.depth ?? 1) + 1;
      void mutate();
    },
    reload: () => void mutate(),
  };
}
