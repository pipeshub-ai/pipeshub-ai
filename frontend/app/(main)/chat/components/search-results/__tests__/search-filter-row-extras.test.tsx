/**
 * The results page's extra filters: by default there are none and the page is as it was; a build's filters sit in the
 * filter row, keep it while they hold a value, and search again with the same query.
 */
import React from 'react';
import { describe, it, expect, afterEach, beforeAll, beforeEach, vi } from 'vitest';
import { render, screen, cleanup, fireEvent, act, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { useChatStore } from '@/chat/store';
import type { SearchResultItem } from '@/chat/types';
import { useSearchFilterRowExtras, type SearchFilterRowExtras } from '../search-filter-row-extras';
import { SearchResultsView } from '../search-results-view';
import { runSearch } from '@/chat/utils/run-search';

const { search, rowExtras } = vi.hoisted(() => ({
  search: vi.fn(),
  rowExtras: { hook: null as null | ((searchAgain: () => void) => SearchFilterRowExtras) },
}));

vi.mock('@/chat/api', () => ({ ChatApi: { search } }));
vi.mock('@/config', async () => {
  const defaults = await import('../search-filter-row-extras');
  return {
    SearchResultCardExtras: () => null,
    SearchResultsExtras: () => null,
    useSearchFilterRowExtras: (searchAgain: () => void) =>
      (rowExtras.hook ?? defaults.useSearchFilterRowExtras)(searchAgain),
  };
});
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('../../message-area/response-tabs/citations/use-citation-actions', () => ({
  useCitationActions: () => ({ onPreview: vi.fn() }),
}));
vi.mock('@/app/(main)/workspace/connectors/demo-data/use-demo-data', () => ({
  useDemoDataActive: () => false,
  useIsDemoSource: () => false,
}));

function hit(i: number): SearchResultItem {
  return {
    score: 0.9,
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
    },
  } as SearchResultItem;
}

function setResults(results: SearchResultItem[], query = 'pricing') {
  act(() => {
    useChatStore.setState({ searchResults: results, searchQuery: query, searchError: null, isSearching: false, searchResponseMeta: null });
  });
}

const renderView = () => render(<Theme><SearchResultsView /></Theme>);
const filterRow = () => screen.queryByRole('group', { name: 'Narrow these results' });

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
  rowExtras.hook = null;
});
afterEach(() => cleanup());

describe('the results page filter row extension point', () => {
  it('adds nothing by default: the row holds its own three filters, and no row shows when nothing was found', () => {
    expect(useSearchFilterRowExtras(() => undefined)).toMatchObject({ controls: null, active: false });
    setResults([hit(1), hit(2)]);
    renderView();
    const row = filterRow();
    expect(row).toBeTruthy();
    const buttons = within(row as HTMLElement).getAllByRole('button');
    expect(buttons).toHaveLength(3);
    for (const name of ['Source', 'Author', 'Last modified by']) {
      expect(within(row as HTMLElement).getByRole('button', { name })).toBeTruthy();
    }
    cleanup();
    setResults([]);
    renderView();
    expect(filterRow()).toBeNull();
  });

  it('a held extra filter keeps the row when nothing was found, and searching again asks the same query as a refinement', async () => {
    rowExtras.hook = (searchAgain) => ({
      controls: <button type="button" onClick={searchAgain}>Extra filter</button>,
      active: true,
      clear: vi.fn(),
    });
    search.mockResolvedValueOnce({ searchId: 's-2', searchResponse: { searchResults: [hit(3)] } });
    setResults([]);
    renderView();
    const row = filterRow();
    expect(row).toBeTruthy();
    await act(async () => {
      fireEvent.click(within(row as HTMLElement).getByRole('button', { name: 'Extra filter' }));
    });
    expect(search).toHaveBeenCalledTimes(1);
    expect(search.mock.calls[0][0]).toMatchObject({ query: 'pricing', saveHistory: false });
    expect(useChatStore.getState().searchResults).toHaveLength(1);
  });

  it('a search-again kept from before a newer search does nothing, so it cannot cancel that search', async () => {
    const callbacks: Array<() => void> = [];
    rowExtras.hook = (searchAgain) => {
      callbacks.push(searchAgain);
      return { controls: null, active: true, clear: vi.fn() };
    };
    search.mockResolvedValue({ searchId: 's-2', searchResponse: { searchResults: [hit(3)] } });
    setResults([hit(1)]);
    renderView();
    const stale = callbacks[0];
    await act(async () => {
      await runSearch('pricing');
    });
    expect(search).toHaveBeenCalledTimes(1);
    await act(async () => {
      stale();
    });
    expect(search).toHaveBeenCalledTimes(1);
    await act(async () => {
      callbacks[callbacks.length - 1]();
    });
    expect(search).toHaveBeenCalledTimes(2);
  });

  it('a search-again kept from before search was closed does nothing, so the closed search does not come back', async () => {
    const callbacks: Array<() => void> = [];
    rowExtras.hook = (searchAgain) => {
      callbacks.push(searchAgain);
      return { controls: null, active: true, clear: vi.fn() };
    };
    setResults([hit(1)]);
    renderView();
    const kept = callbacks[callbacks.length - 1];
    act(() => {
      useChatStore.getState().clearSearchResults();
    });
    await act(async () => {
      kept();
    });
    expect(search).not.toHaveBeenCalled();
    expect(useChatStore.getState().searchQuery).toBe('');
  });

  it('a Source kept through a refinement still searches everything in every instance it stood for', async () => {
    rowExtras.hook = (searchAgain) => ({
      controls: <button type="button" onClick={searchAgain}>Extra filter</button>,
      active: true,
      clear: vi.fn(),
    });
    const other = { ...hit(2), metadata: { ...hit(2).metadata, connectorId: 'sp-2' } } as SearchResultItem;
    useChatStore.setState((s) => ({ settings: { ...s.settings, filters: { apps: [], kb: [] } } }));
    setResults([hit(1), other]);
    renderView();
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /sharepoint/i }));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    // The refined answer shows only one of the two SharePoint instances.
    search.mockResolvedValueOnce({ searchId: 's-2', searchResponse: { searchResults: [hit(3)] } });
    await act(async () => {
      fireEvent.click(within(filterRow() as HTMLElement).getByRole('button', { name: 'Extra filter' }));
    });
    search.mockResolvedValueOnce({ searchResponse: { searchResults: [] } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Search everything with these filters' }));
    });
    expect(search).toHaveBeenCalledTimes(2);
    expect([...search.mock.calls[1][0].filters.apps].sort()).toEqual(['sp-1', 'sp-2']);
  });

  it('Clear all counts and clears an extra filter with the row\'s own', async () => {
    const clear = vi.fn();
    rowExtras.hook = () => ({ controls: <span>Extra filter</span>, active: true, clear });
    setResults([hit(1), hit(2)]);
    renderView();
    // One filter of the row's own and the extra one: two filters, so Clear all is offered.
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Sharepoint Online' }));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    expect(screen.getByTestId('narrowing-count')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(clear).toHaveBeenCalledTimes(1);
    expect(screen.queryByTestId('narrowing-count')).toBeNull();
  });

  it('searching again with an extra filter keeps the person\'s own filters', async () => {
    rowExtras.hook = (searchAgain) => ({
      controls: <button type="button" onClick={searchAgain}>Extra filter</button>,
      active: true,
      clear: vi.fn(),
    });
    search.mockResolvedValueOnce({ searchId: 's-2', searchResponse: { searchResults: [hit(3)] } });
    setResults([hit(1), hit(2)]);
    renderView();
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Sharepoint Online' }));
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    await act(async () => {
      fireEvent.click(within(filterRow() as HTMLElement).getByRole('button', { name: 'Extra filter' }));
    });
    expect(useChatStore.getState().searchResults).toHaveLength(1);
    expect(screen.getByTestId('narrowing-count').textContent).toBe('Showing 1 of 1 result');
  });

  it('the row stays while clearing an extra filter searches again, so its control keeps focus', async () => {
    let held = true;
    let answer: (value: unknown) => void = () => undefined;
    search.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    rowExtras.hook = (searchAgain) => ({
      controls: (
        <button
          type="button"
          onClick={() => {
            held = false;
            searchAgain();
          }}
        >
          Extra filter
        </button>
      ),
      active: held,
      clear: vi.fn(),
    });
    setResults([]);
    renderView();
    const control = within(filterRow() as HTMLElement).getByRole('button', { name: 'Extra filter' });
    control.focus();
    await act(async () => {
      fireEvent.click(control);
    });
    expect(useChatStore.getState().isSearching).toBe(true);
    expect(control.isConnected).toBe(true);
    expect(document.activeElement).toBe(control);
    // The refinement found nothing and no filter is held: as before, no row.
    await act(async () => {
      answer({ searchId: 's-3', searchResponse: { searchResults: [] } });
    });
    expect(filterRow()).toBeNull();
  });
});
