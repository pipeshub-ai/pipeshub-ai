import React from 'react';
import { cleanup, render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useChatStore } from '../store';
import { SearchResultsView } from '../components/search-results/search-results-view';

const { searchResultsExtras } = vi.hoisted(() => ({
  searchResultsExtras: vi.fn(() => null),
}));

vi.mock('react-i18next', () => ({
  initReactI18next: { type: '3rdParty', init: () => undefined },
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string }) => options?.defaultValue ?? key,
  }),
}));

vi.mock('@/config', () => ({
  SearchResultsExtras: searchResultsExtras,
}));

vi.mock('../components/message-area/response-tabs/citations/use-citation-actions', () => ({
  useCitationActions: () => ({ onPreview: vi.fn() }),
}));

vi.mock('../components/search-results/search-result-card', () => ({
  SearchResultCard: () => null,
}));

describe('search response meta', () => {
  beforeEach(() => {
    searchResultsExtras.mockClear();
    useChatStore.setState({
      searchResults: [],
      searchId: null,
      searchQuery: '',
      searchResponseMeta: null,
      searchError: null,
      isSearching: false,
    });
  });

  afterEach(() => cleanup());

  it('clears successful-search metadata when a new search starts or fails', () => {
    const responseMeta = { extra: 42 };

    useChatStore.getState().setSearchResults([], 'search-1', 'first query', responseMeta);
    expect(useChatStore.getState().searchResponseMeta).toEqual(responseMeta);

    useChatStore.getState().setIsSearching(true);
    expect(useChatStore.getState().searchResponseMeta).toBeNull();

    useChatStore.getState().setIsSearching(false);
    useChatStore.getState().setSearchResults([], 'search-2', 'second query', responseMeta);
    useChatStore.getState().setSearchError('Search failed');
    expect(useChatStore.getState().searchResponseMeta).toBeNull();
  });

  it('does not render the extras slot while a search error is displayed', () => {
    useChatStore.setState({
      searchQuery: 'failed query',
      searchError: 'Search failed',
      searchResponseMeta: { extra: 42 },
      isSearching: false,
    });

    render(
      <Theme>
        <SearchResultsView />
      </Theme>,
    );

    expect(searchResultsExtras).not.toHaveBeenCalled();
  });

  it('says so when the search store answered with less than its full search', () => {
    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResponseMeta: { searchId: 's', searchResponse: { searchResults: [], searchDegraded: true } },
      isSearching: false,
    });

    const { getByRole } = render(<Theme><SearchResultsView /></Theme>);

    expect(getByRole('status').textContent).toContain('chat.searchDegraded');
  });

  it('shows no note for a complete search', () => {
    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResponseMeta: { searchId: 's', searchResponse: { searchResults: [] } },
      isSearching: false,
    });

    const { queryByRole } = render(<Theme><SearchResultsView /></Theme>);

    expect(queryByRole('status')).toBeNull();
  });

  it('renders searchIncomplete for both 200 results and 404 empty search responses', () => {
    const note = 'Title matching could not finish in time; results may be incomplete.';

    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResults: [{ metadata: { recordId: 'r1' }, block_index: 0 } as never],
      searchResponseMeta: {
        searchId: 's',
        searchResponse: { searchResults: [], searchIncomplete: note },
      },
      isSearching: false,
    });

    const okView = render(<Theme><SearchResultsView /></Theme>);
    expect(okView.getByRole('status').textContent).toContain(note);
    cleanup();

    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResults: [],
      searchResponseMeta: {
        message: `${note} No documents are available`,
        searchResponse: { searchResults: [], searchIncomplete: note },
      },
      isSearching: false,
    });

    const emptyView = render(<Theme><SearchResultsView /></Theme>);
    expect(emptyView.getByRole('status').textContent).toContain(note);
    expect(emptyView.getByText('No documents are available')).toBeTruthy();
  });

  it('lists name-only matches instead of the empty state', () => {
    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResponseMeta: {
        searchResponse: {
          searchResults: [],
          unindexedMatches: [{ recordId: 'r 1', recordName: 'Project Falcon', connector: 'Confluence' }],
        },
      },
      isSearching: false,
    });

    const { getByText, queryByText, container } = render(<Theme><SearchResultsView /></Theme>);

    expect(getByText('Project Falcon')).toBeTruthy();
    expect(getByText('chat.matchedByName')).toBeTruthy();
    expect(queryByText('chat.noResultsFor')).toBeNull();
    expect(container.querySelector('a')?.getAttribute('href')).toBe('/record/r%201/');
  });

  it('shows the localised notices from the search response', () => {
    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResponseMeta: { searchId: 's', searchResponse: { searchResults: [], accessNotices: [{ code: 'permissions_updating' }] } },
      isSearching: false,
    });
    const { getByRole } = render(<Theme><SearchResultsView /></Theme>);
    expect(getByRole('status').textContent).toContain('accessNotice.permissions_updating');
  });

  it('replaces "No results" with a syncing message when a source is still syncing', () => {
    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResults: [],
      searchResponseMeta: { searchResponse: { searchResults: [], accessNotices: [{ code: 'connector_syncing', connectorName: 'Jira', firstSync: true }] } },
      isSearching: false,
    });
    const { container } = render(<Theme><SearchResultsView /></Theme>);
    expect(container.textContent).toContain('accessNotice.emptySyncing');
    expect(container.textContent).toContain('accessNotice.noAccess.justGotAccess');
    expect(container.textContent).not.toContain('chat.noResultsFor');
    // Said once, in the empty state, not again in the notice above it.
    expect(container.textContent).not.toContain('accessNotice.connector_syncing');
  });

  it('on an empty search during a routine resync, says the usual no-match and shows the incomplete banner', () => {
    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResults: [],
      searchResponseMeta: { searchResponse: { searchResults: [], accessNotices: [{ code: 'connector_syncing', connectorName: 'Jira' }] } },
      isSearching: false,
    });
    const { container, getByRole } = render(<Theme><SearchResultsView /></Theme>);
    expect(container.textContent).toContain('chat.noResultsFor');
    expect(container.textContent).not.toContain('accessNotice.emptySyncing');
    expect(getByRole('status').textContent).toContain('accessNotice.connector_syncing');
  });

  it('keeps the syncing notice above results when the search found something', () => {
    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResults: [
        {
          score: 0.9,
          citationType: 'vectordb|document',
          content: 'text',
          metadata: { orgId: 'o', recordId: 'r1', virtualRecordId: 'v1', recordName: 'One', recordType: 'FILE', origin: 'CONNECTOR', connector: 'JIRA', connectorId: 'c1' },
        } as never,
      ],
      searchResponseMeta: { searchResponse: { searchResults: [], accessNotices: [{ code: 'connector_syncing', connectorName: 'Jira' }] } },
      isSearching: false,
    });
    const { getByRole } = render(<Theme><SearchResultsView /></Theme>);
    expect(getByRole('status').textContent).toContain('accessNotice.connector_syncing');
  });

  it('keeps the plain empty message when there is no notice', () => {
    useChatStore.setState({
      searchQuery: 'q',
      searchError: null,
      searchResults: [],
      searchResponseMeta: { searchResponse: { searchResults: [] } },
      isSearching: false,
    });
    const { container } = render(<Theme><SearchResultsView /></Theme>);
    expect(container.textContent).toContain('chat.noResultsFor');
    expect(container.textContent).not.toContain('accessNotice');
  });
});
