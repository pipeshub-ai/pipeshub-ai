import { KnowledgeHubApi } from '../api';
import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import type { KnowledgeHubNode } from '../types';

/** Caps refresh pagination if the API returns a stuck `hasNext` (defensive). */
const MAX_KB_HUB_CHILD_PAGES = 200;

/**
 * Larger page size for bulk hub refresh only — fewer round-trips than sidebar
 * `load more` while still bounded by {@link MAX_KB_HUB_CHILD_PAGES}.
 */
const KB_HUB_BULK_FETCH_LIMIT = 100;

/**
 * Fetches every page of direct container children for the KB Collections hub app
 * (`parentType` app). Used so the Collections sidebar lists all knowledge bases,
 * not only the first page of items.
 */
export async function fetchAllKbAppContainerChildren(appId: string): Promise<KnowledgeHubNode[]> {
  const mergedItems: KnowledgeHubNode[] = [];
  let cursor: string | undefined;
  let pages = 0;
  for (;;) {
    pages += 1;
    if (pages > MAX_KB_HUB_CHILD_PAGES) {
      console.error('[fetchAllKbAppContainerChildren] stopped at max pages', {
        appId,
        maxPages: MAX_KB_HUB_CHILD_PAGES,
        itemsLoaded: mergedItems.length,
      });
      toast.error(i18n.t('kb.toasts.collectionsTruncated'), {
        description: i18n.t('kb.toasts.collectionsTruncatedDescription', { loaded: mergedItems.length }),
      });
      break;
    }
    const response = await KnowledgeHubApi.getNodeChildren('app', appId, {
      onlyContainers: true,
      cursor,
      limit: KB_HUB_BULK_FETCH_LIMIT,
      sortBy: 'name',
      sortOrder: 'asc',
    });
    mergedItems.push(...response.items);

    // The cursor, not the flag, decides: `hasNext` without one leaves nothing
    // to ask with, and looping on the flag alone would spin forever.
    const nextCursor = response.pagination?.nextCursor;
    if (!nextCursor) break;
    // An empty page is not the end: the server may have stopped looking for the moment and hands back where it got to. It is stuck only when the cursor did not move.
    if (response.items.length === 0 && nextCursor === cursor) {
      console.error('[fetchAllKbAppContainerChildren] empty page with the cursor it was asked with; stopping', { appId, pages });
      break;
    }
    cursor = nextCursor;
  }
  return mergedItems;
}
