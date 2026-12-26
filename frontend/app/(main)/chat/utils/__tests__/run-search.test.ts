/** A search answer with no saved search (history off, or a name-only answer storage left incomplete) stores no id. */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { useChatStore } from '@/chat/store';
import { runSearch } from '../run-search';

const { search } = vi.hoisted(() => ({ search: vi.fn() }));
vi.mock('@/chat/api', () => ({ ChatApi: { search } }));

beforeEach(() => {
  search.mockReset();
  useChatStore.setState({ searchResults: [], searchQuery: '', searchId: 's-old', isSearching: false, searchError: null });
});

describe('runSearch', () => {
  it('stores null, never undefined, when the answer carries no searchId', async () => {
    search.mockResolvedValueOnce({
      searchResponse: { searchResults: [], storageIncomplete: true, unindexedMatches: [{ recordId: 'r1', recordName: 'Runbook' }] },
    });
    await runSearch('pricing');
    expect(useChatStore.getState().searchId).toBeNull();
    expect(useChatStore.getState().searchResponseMeta).toMatchObject({ searchResponse: { storageIncomplete: true } });
  });
});
