import { useChatStore } from '@/chat/store';
import { ChatApi } from '@/chat/api';
import type { SearchRequest } from '@/chat/types';
import { nothingOpenIn, nothingOpenText } from '@/chat/utils/open-scope';
import { searchScopeOf } from '@/chat/utils/search-scope';
import { isRequestCancelledError, isSearchNoAccessibleDocumentsNotFound } from '@/lib/api';
import { i18n } from '@/lib/i18n';
import { readAccessNotices } from '@/app/components/feedback/access-notice';
import { SEARCH_FETCH_LIMIT } from '../components/search-results/narrowing';

// Module-level abort controller for cancelling in-flight searches
let currentSearchAbort: AbortController | null = null;
/** Increments on each submit so superseded requests never clear loading for a newer search. */
let searchSubmitGeneration = 0;
let latestRefines = false;

/**
 * Whether the latest search is `refine`: the same search asked again with other filters. The results page then keeps
 * the narrowing the person chose, and its filter row, through the new answer.
 */
export function latestSearchRefines(): boolean {
  return latestRefines;
}

/** The latest search's number: a callback that saved an older one must not start another search over a newer one. */
export function currentSearchGeneration(): number {
  return searchSubmitGeneration;
}

/**
 * Runs `query` on the search page and puts its answer in the chat store. `refine`: the same search asked again with
 * other filters, a refinement of the search already in history, not a new one.
 */
export async function runSearch(query: string, refine = false): Promise<void> {
  const store = useChatStore.getState();

  // Cancel any in-flight search
  if (currentSearchAbort) {
    currentSearchAbort.abort();
  }
  const myGeneration = ++searchSubmitGeneration;
  latestRefines = refine;
  const searchController = new AbortController();
  currentSearchAbort = searchController;

  const scope = searchScopeOf(store, null);
  // None of the picked sources can be opened any more: without them the search would run over everything.
  if (!scope.projectId && nothingOpenIn(store.settings.filters, store.collectionMetaCache)) {
    currentSearchAbort = null;
    store.setSearchResults([], null, query);
    store.setSearchError(nothingOpenText('picked'));
    store.setIsSearching(false);
    return;
  }

  store.setIsSearching(true);
  // The query first, so the heading shows while loading and a closed search can be told apart.
  store.setSearchResults([], null, query);

  const request: SearchRequest = {
    query,
    limit: SEARCH_FETCH_LIMIT,
    // Inside a project, the project's sources and its id, as a chat question there sends them. Search mode is off in
    // an agent's chat, so no agent applies.
    ...scope,
    ...(refine ? { saveHistory: false } : {}),
  };

  // Closing search (clearSearchResults) or a newer search makes this answer stale.
  const isStale = () =>
    myGeneration !== searchSubmitGeneration || useChatStore.getState().searchQuery !== query;

  try {
    const response = await ChatApi.search(request, searchController.signal);
    if (isStale()) return;
    store.setSearchResults(
      response.searchResponse.searchResults,
      response.searchId ?? null,
      query,
      response,
    );
  } catch (error: unknown) {
    if (isRequestCancelledError(error) || isStale()) return;
    if (isSearchNoAccessibleDocumentsNotFound(error)) {
      // Keep the server's reason ("No documents are available…") for the empty state.
      store.setSearchResults([], null, query, {
        message: (error as Error).message,
        // Codes say whether "nothing" is because a source is still syncing.
        searchResponse: { searchResults: [], accessNotices: (error as { details?: { accessNotices?: unknown } }).details?.accessNotices },
      });
      return;
    }
    // "We couldn't check which documents you have access to": said in the reader's language, not the server's.
    const noticed = readAccessNotices((error as { details?: { accessNotices?: unknown } }).details?.accessNotices);
    if (noticed.some((n) => n.code === 'check_unavailable')) {
      store.setSearchError(i18n.t('accessNotice.check_unavailable'));
      return;
    }
    store.setSearchError((error as Error)?.message || 'Search failed');
  } finally {
    if (currentSearchAbort === searchController) {
      currentSearchAbort = null;
    }
    if (myGeneration === searchSubmitGeneration) {
      store.setIsSearching(false);
    }
  }
}
