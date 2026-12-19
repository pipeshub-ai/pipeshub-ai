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

const { search, rowExtras } = vi.hoisted(() => ({
  search: vi.fn(),
  rowExtras: { hook: null as null | ((searchAgain: () => void) => SearchFilterRowExtras) },
}));

vi.mock('@/chat/api', () => ({ ChatApi: { search } }));
vi.mock('@/config', async () => {
  const defaults = await import('../search-filter-row-extras');
  return {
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
    expect(useSearchFilterRowExtras(() => undefined)).toEqual({ controls: null, active: false });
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
});
