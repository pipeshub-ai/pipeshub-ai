/**
 * The search page's narrowing (plan Task 7.2; TS-UIS-01 reset, TS-UIS-05, TS-UIS-06/07/09 at unit level, TS-FAIL-04):
 * filters narrow the fetched results with no request, say what they hide, keep their chips when nothing is left, and
 * "Search everything with these filters" sends one request with the same filters.
 */
import React from 'react';
import { describe, it, expect, afterEach, beforeAll, beforeEach, vi } from 'vitest';
import { render, screen, cleanup, fireEvent, act, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { useChatStore } from '@/chat/store';
import type { SearchResultItem, SearchResultMetadata } from '@/chat/types';
import { SearchResultsView } from '../search-results-view';

const { search, cardExtras } = vi.hoisted(() => ({ search: vi.fn(), cardExtras: vi.fn((_props: { recordId: string; response?: unknown }) => null) }));

vi.mock('@/chat/api', () => ({ ChatApi: { search } }));
vi.mock('@/config', () => ({ SearchResultCardExtras: cardExtras, SearchResultsExtras: () => null, useSearchFilterRowExtras: () => ({ controls: null, active: false }) }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('../../message-area/response-tabs/citations/use-citation-actions', () => ({
  useCitationActions: () => ({ onPreview: vi.fn() }),
}));
vi.mock('@/app/(main)/workspace/connectors/demo-data/use-demo-data', () => ({
  useDemoDataActive: () => false,
  useIsDemoSource: () => false,
}));

const PRIYA = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: false };
const ARJUN = { id: 'u-arjun', name: 'Arjun Rao', isCurrentUser: false };
const MEI = { id: 'u-mei', name: 'Mei Lin', isCurrentUser: true };
const DAY = 86_400_000;

function hit(i: number, meta: Partial<SearchResultMetadata> = {}): SearchResultItem {
  return {
    score: 0.9 - i / 100,
    citationType: 'vectordb|document',
    content: `passage ${i}`,
    metadata: {
      orgId: 'org-a',
      recordId: `rec-${i}`,
      virtualRecordId: `v-${i}`,
      recordName: `Doc ${i}`,
      recordType: 'FILE',
      origin: 'CONNECTOR',
      connector: 'SHAREPOINT ONLINE',
      connectorId: 'sp-1',
      extension: 'pdf',
      mimeType: 'application/pdf',
      sourceCreatedAtTimestamp: Date.now() - 60 * DAY,
      sourceLastModifiedTimestamp: Date.now() - 5 * DAY,
      ...meta,
    },
  };
}

/** 50 fetched: 12 by Priya, 8 by Arjun, 30 that record no author (half of them from Jira). */
function fifty(): SearchResultItem[] {
  return Array.from({ length: 50 }, (_, i) => {
    if (i < 12) return hit(i, { author: PRIYA, lastModifiedBy: ARJUN });
    if (i < 20) return hit(i, { author: ARJUN, lastModifiedBy: MEI });
    if (i < 35) return hit(i, { author: null, connector: 'JIRA', connectorId: 'jira-1', recordType: 'TICKET', extension: '', mimeType: '' });
    return hit(i, { author: null });
  });
}

function setResults(results: SearchResultItem[], query = 'pricing') {
  act(() => {
    useChatStore.setState({
      searchResults: results,
      searchQuery: query,
      searchId: 's-1',
      searchResponseMeta: null,
      searchError: null,
      isSearching: false,
    });
  });
}

const cards = () => screen.queryAllByText(/^Doc \d+$/);

function renderView() {
  return render(
    <Theme>
      <SearchResultsView />
    </Theme>,
  );
}

async function pickAuthor(name: string) {
  fireEvent.click(screen.getByRole('button', { name: 'Author' }));
  const option = await screen.findByRole('checkbox', { name: name });
  fireEvent.click(option);
  fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
}

beforeAll(async () => {
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  await i18n.changeLanguage('en-US');
});
beforeEach(() => {
  search.mockReset();
  useChatStore.setState({ searchResults: [], searchQuery: '', isSearching: false, searchError: null, searchResponseMeta: null });
});
afterEach(() => cleanup());

describe('SearchResultsView narrowing', () => {
  it('shows ten of the fifty fetched, and Show more adds ten', () => {
    setResults(fifty());
    renderView();
    expect(cards()).toHaveLength(10);
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    expect(cards()).toHaveLength(20);
  });

  it('narrows without a request', async () => {
    setResults(fifty());
    renderView();
    await pickAuthor('Priya Shah');
    expect(cards()).toHaveLength(10);
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }));
    expect(cards()).toHaveLength(12);
    expect(search).not.toHaveBeenCalled();
  });

  it('shows Showing X of Y', async () => {
    setResults(fifty());
    renderView();
    expect(screen.queryByTestId('narrowing-count')).toBeNull();
    await pickAuthor('Priya Shah');
    expect(screen.getByTestId('narrowing-count').textContent).toBe('Showing 12 of 50 results');
  });

  it('hidden-no-author note counts and names sources', async () => {
    setResults(fifty());
    renderView();
    await pickAuthor('Priya Shah');
    const note = screen.getByTestId('hidden-no-person');
    expect(note.textContent).toContain("30 results don't record an author, so they're hidden");
    // Text, not colour alone: the words say it, with an icon beside them.
    expect(note.textContent).toContain('info');
    await act(async () => {
      fireEvent.focus(note);
    });
    const tip = (await screen.findByRole('tooltip')).textContent ?? '';
    expect(tip).toContain('Jira');
    expect(tip).toContain('Sharepoint');
  });

  it('options only from fetched results', async () => {
    setResults(fifty());
    renderView();
    fireEvent.click(screen.getByRole('button', { name: 'Author' }));
    await screen.findAllByRole('checkbox');
    // Mei is named on results only as a last modifier, so the Author list does not offer her.
    const panel = screen.getByRole('dialog');
    expect(within(panel).getByText('Priya Shah')).toBeTruthy();
    expect(within(panel).getByText('Arjun Rao')).toBeTruthy();
    expect(within(panel).queryByText(/Mei Lin/)).toBeNull();
  });

  it('filtered empty state keeps chips', async () => {
    setResults(fifty());
    renderView();
    // Each filter offers only values the other filters leave, so nothing is left only after searching everything.
    search.mockResolvedValueOnce({ searchResponse: { searchResults: [] } });
    await pickAuthor('Priya Shah');
    fireEvent.click(screen.getAllByRole('button', { name: 'Show only items Arjun Rao last changed' })[0]);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(cards()).toHaveLength(0);
    expect(screen.getByText('No results match these filters')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Author is Priya Shah' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Last modified by is Arjun Rao' })).toBeTruthy();
    // Two filters set: Clear all appears and restores the list.
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(cards()).toHaveLength(10);
    expect(screen.queryByTestId('narrowing-count')).toBeNull();
  });

  it('a name on a card adds that person as the filter', () => {
    setResults(fifty());
    renderView();
    fireEvent.click(screen.getAllByRole('button', { name: 'Show only items by Priya Shah' })[0]);
    expect(screen.getByRole('button', { name: 'Author is Priya Shah' })).toBeTruthy();
    expect(screen.getByTestId('narrowing-count').textContent).toBe('Showing 12 of 50 results');
    fireEvent.click(screen.getAllByRole('button', { name: 'Show only items Arjun Rao last changed' })[0]);
    expect(screen.getByRole('button', { name: 'Last modified by is Arjun Rao' })).toBeTruthy();
  });

  it('Search everything sends one request with filters, saves no history, and shows exactly what the server returned', async () => {
    setResults(fifty());
    useChatStore.setState((s) => ({ settings: { ...s.settings, filters: { apps: [], kb: [] } } }));
    // The server matched both; the second came back without `author` (its read failed), and stays.
    const noAuthor = hit(101);
    delete (noAuthor.metadata as Partial<SearchResultMetadata>).author;
    const fromServer = [hit(100, { author: PRIYA }), noAuthor];
    search.mockResolvedValueOnce({ searchResponse: { searchResults: fromServer } });
    renderView();
    await pickAuthor('Priya Shah');
    expect(screen.getByText("Filters narrow the results above. They don't search again.")).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(search).toHaveBeenCalledTimes(1);
    const [body] = search.mock.calls[0];
    expect(body).toMatchObject({
      query: 'pricing',
      limit: 50,
      saveHistory: false,
      filters: { people: [{ roles: ['author'], ids: ['u-priya'] }] },
    });
    expect(body.filters).not.toHaveProperty('apps');
    expect(body.filters).not.toHaveProperty('kb');
    expect(body).not.toHaveProperty('strictDates');
    expect(cards().map((c) => c.textContent)).toEqual(['Doc 100', 'Doc 101']);
    expect(screen.getByTestId('narrowing-count').textContent).toBe('2 results from searching everything with these filters');
    expect(screen.queryByTestId('hidden-no-person')).toBeNull();
    expect(screen.getByRole('button', { name: 'Author is Priya Shah' })).toBeTruthy();
    // Clearing the filter goes back to the first search's results.
    fireEvent.click(screen.getByRole('button', { name: 'Clear Author filter' }));
    expect(cards()).toHaveLength(10);
    expect(cards()[0].textContent).toBe('Doc 0');
  });

  it("a card's extra line gets the card's record and the answer it came in, also after searching everything", async () => {
    setResults(fifty());
    const first = { searchResults: [] };
    act(() => {
      useChatStore.setState({ searchResponseMeta: { searchResponse: first } as never });
    });
    const everything = { searchResults: [hit(100, { author: PRIYA })] };
    search.mockResolvedValueOnce({ searchResponse: everything });
    renderView();
    expect(cardExtras.mock.lastCall?.[0]).toEqual({ recordId: 'rec-9', response: first });
    await pickAuthor('Priya Shah');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    const last = cardExtras.mock.lastCall?.[0];
    expect(last?.recordId).toBe('rec-100');
    expect(last?.response).toBe(everything);
  });

  it("the first search's notices give way to the answer from searching everything", async () => {
    setResults(fifty());
    act(() => {
      useChatStore.setState({ searchResponseMeta: { searchResponse: { searchResults: [], searchDegraded: true } } as never });
    });
    search.mockResolvedValueOnce({ searchResponse: { searchResults: [hit(100, { author: PRIYA })] } });
    renderView();
    const degraded = i18n.t('chat.searchDegraded');
    expect(screen.getByText(degraded)).toBeTruthy();
    await pickAuthor('Priya Shah');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(screen.queryByText(degraded)).toBeNull();
  });

  it('an answer with results storage left incomplete shows the incomplete note', () => {
    setResults(fifty());
    act(() => {
      useChatStore.setState({
        searchResponseMeta: { searchResponse: { searchResults: fifty(), storageIncomplete: true } } as never,
      });
    });
    renderView();
    expect(screen.getByText(i18n.t('chat.searchDegraded'))).toBeTruthy();
    expect(cards().length).toBeGreaterThan(0);
  });

  it('a source outside the search scope asks nothing and shows the empty result; the scope is never widened', async () => {
    setResults(fifty());
    useChatStore.setState((s) => ({ settings: { ...s.settings, filters: { apps: ['sp-1'], kb: [] } } }));
    renderView();
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Jira' }));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(search).not.toHaveBeenCalled();
    expect(screen.getByTestId('narrowing-count').textContent).toBe('0 results from searching everything with these filters');
    expect(screen.getByText('No results match these filters')).toBeTruthy();
  });

  it('with none of the picked sources left to open, asks nothing and says so', async () => {
    setResults(fifty());
    const { settings, collectionMetaCache } = useChatStore.getState();
    useChatStore.setState({
      settings: { ...settings, filters: { apps: ['lost'], kb: [] } },
      collectionMetaCache: { lost: { name: '', nodeType: 'app', connector: 'KB', unavailable: true } },
    });
    renderView();
    await pickAuthor('Priya Shah');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(search).not.toHaveBeenCalled();
    expect(screen.getByRole('alert').textContent).toContain("You can't open any of the sources this chat is limited to.");
    useChatStore.setState({ settings, collectionMetaCache });
  });

  it('when searching everything finds nothing, the count says 0 and the empty state no longer offers it', async () => {
    setResults(fifty());
    useChatStore.setState((s) => ({ settings: { ...s.settings, filters: { apps: [], kb: [] } } }));
    search.mockResolvedValueOnce({ searchResponse: { searchResults: [] } });
    renderView();
    expect(screen.getByTestId('results-count').textContent).toBe('50');
    await pickAuthor('Priya Shah');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(cards()).toHaveLength(0);
    expect(screen.getByTestId('results-count').textContent).toBe('0');
    expect(screen.getByTestId('narrowing-count').textContent).toBe('0 results from searching everything with these filters');
    expect(screen.getByText('No results match these filters')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Search everything with these filters' })).toBeNull();
    expect(screen.getByText('Searching everything found nothing either. Remove a filter to see more results.')).toBeTruthy();
    // Clearing the filter goes back to the first search, and its count.
    fireEvent.click(screen.getByRole('button', { name: 'Clear Author filter' }));
    expect(screen.getByTestId('results-count').textContent).toBe('50');
  });

  it('a source the request could not carry is narrowed in the browser, and only that', async () => {
    setResults(fifty());
    useChatStore.setState((s) => ({ settings: { ...s.settings, filters: { apps: [], kb: ['k-1'] } } }));
    const jiraNoAuthor = hit(201, { connector: 'JIRA', connectorId: 'jira-1' });
    delete (jiraNoAuthor.metadata as Partial<SearchResultMetadata>).author;
    search.mockResolvedValueOnce({
      searchResponse: {
        searchResults: [hit(200), jiraNoAuthor],
        unindexedMatches: [
          { recordId: 'n-1', recordName: 'Jira name match', connector: 'JIRA' },
          // Named by the app's own name: matched by its id.
          { recordId: 'n-3', recordName: 'Team Jira name match', connector: 'Team Jira', connectorId: 'jira-1' },
          { recordId: 'n-2', recordName: 'SharePoint name match', connector: 'SHAREPOINT ONLINE', connectorId: 'sp-1' },
        ],
      },
    });
    renderView();
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Jira' }));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(search.mock.calls[0][0].filters).toEqual({ kb: ['k-1'] });
    expect(cards().map((c) => c.textContent)).toEqual(['Doc 201']);
    // The name-only matches are narrowed by source too.
    expect(screen.getByText('Jira name match')).toBeTruthy();
    expect(screen.getByText('Team Jira name match')).toBeTruthy();
    expect(screen.queryByText('SharePoint name match')).toBeNull();
  });

  it('an error while searching everything shows the error and keeps the chips', async () => {
    setResults(fifty());
    search.mockRejectedValueOnce(Object.assign(new Error('boom'), { status: 500 }));
    renderView();
    await pickAuthor('Priya Shah');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(screen.getByRole('alert').textContent).toBe("Couldn't search with these filters. Try again.");
    expect(screen.getByRole('button', { name: 'Author is Priya Shah' })).toBeTruthy();
    expect(screen.getByTestId('narrowing-count').textContent).toBe('Showing 12 of 50 results');
  });

  it('new search resets narrowing', async () => {
    setResults(fifty());
    renderView();
    await pickAuthor('Priya Shah');
    expect(screen.getByTestId('narrowing-count')).toBeTruthy();
    setResults(fifty().slice(0, 30), 'pricing again');
    expect(screen.queryByTestId('narrowing-count')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Author is Priya Shah' })).toBeNull();
    expect(cards()).toHaveLength(10);
  });
});

// Searching everything again inside a project stays in the project: its id and its sources, never the global filters.
describe('SearchResultsView inside a project', () => {
  afterEach(() => {
    useChatStore.setState({ projectScope: null, projectKnowledgeScope: null });
  });

  // A project at the 200-source limit: copying its sources beside a person was refused by the server's id limit.
  it("Search everything sends the project's id and the person, not the project's sources or the composer's filters", async () => {
    setResults(fifty());
    useChatStore.setState((s) => ({
      settings: { ...s.settings, filters: { apps: ['elsewhere'], kb: [] } },
      projectScope: {
        projectId: 'p-alpha',
        connectors: [],
        knowledgeCollectionRows: [],
        knowledgeDefaults: { apps: Array.from({ length: 200 }, (_, i) => `sp-${i}`), kb: [] },
        linkedKnowledgeBaseId: 'kb-alpha-files',
        toolGroups: [],
        mcpGroups: [],
        toolCatalogFullNames: [],
      },
      projectKnowledgeScope: null,
    }));
    search.mockResolvedValueOnce({ searchResponse: { searchResults: [] } });
    renderView();
    await pickAuthor('Priya Shah');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(search).toHaveBeenCalledTimes(1);
    const [body] = search.mock.calls[0];
    expect(body).toMatchObject({ query: 'pricing', projectId: 'p-alpha', saveHistory: false });
    expect(body.filters).toEqual({ people: [{ roles: ['author'], ids: ['u-priya'] }] });
  });

  it("a Source the project reaches through one folder is searched as that folder, not the whole project", async () => {
    setResults(fifty());
    useChatStore.setState({
      projectScope: {
        projectId: 'p-alpha',
        connectors: [{ id: 'f-sp', label: 'Pricing', connectorKind: 'SharePoint Online', nodeType: 'folder' }],
        knowledgeCollectionRows: [],
        knowledgeDefaults: { apps: ['jira-1'], kb: [], records: ['f-sp'] },
        linkedKnowledgeBaseId: 'kb-alpha-files',
        toolGroups: [],
        mcpGroups: [],
        toolCatalogFullNames: [],
      },
      projectKnowledgeScope: null,
    });
    search.mockResolvedValueOnce({ searchResponse: { searchResults: [] } });
    renderView();
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Sharepoint Online' }));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    const [body] = search.mock.calls[0];
    expect(body).toMatchObject({ projectId: 'p-alpha' });
    expect(body.filters).toEqual({ records: ['f-sp'] });
  });
});
