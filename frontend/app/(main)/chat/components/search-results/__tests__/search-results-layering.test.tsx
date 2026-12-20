/**
 * The search results panel sits above the composer in the chat page, and the composer's inline panels (the model
 * picker, connectors & collections, a project's or agent's resources) grow up over it. The composer row has z-index 1
 * there, so nothing in the results panel may take a z-index of its own: with one, the results (and their loading
 * skeletons) painted over the top of those panels. The results' own filter menus open in a portal, so the
 * scrolling list cannot clip them.
 */
import React from 'react';
import { describe, it, expect, afterEach, beforeAll, beforeEach, vi } from 'vitest';
import { render, screen, cleanup, fireEvent, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import { useChatStore } from '@/chat/store';
import type { SearchResultItem } from '@/chat/types';
import { SearchResultsView } from '../search-results-view';

vi.mock('@/chat/api', () => ({ ChatApi: { search: vi.fn() } }));
vi.mock('@/config', () => ({ SearchResultsExtras: () => null, useSearchFilterRowExtras: () => ({ controls: null, active: false }) }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('../../message-area/response-tabs/citations/use-citation-actions', () => ({
  useCitationActions: () => ({ onPreview: vi.fn() }),
}));
vi.mock('@/app/(main)/workspace/connectors/demo-data/use-demo-data', () => ({
  useDemoDataActive: () => false,
  useIsDemoSource: () => false,
}));

const PRIYA = { id: 'u-priya', name: 'Priya Shah', isCurrentUser: false };

function hit(i: number): SearchResultItem {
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
      author: PRIYA,
      lastModifiedBy: PRIYA,
    },
  };
}

function renderView() {
  return render(
    <Theme>
      <SearchResultsView />
    </Theme>,
  );
}

/** Every element in the panel that sets a z-index, which would lift it over the composer row. */
function zIndexed(root: HTMLElement): string[] {
  return Array.from(root.querySelectorAll<HTMLElement>('*'))
    .filter((el) => el.style.zIndex !== '' && el.style.zIndex !== 'auto')
    .map((el) => `${el.tagName.toLowerCase()} z-index ${el.style.zIndex}: ${el.textContent?.slice(0, 40) ?? ''}`);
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
  useChatStore.setState({ searchResults: [], searchQuery: '', isSearching: false, searchError: null, searchResponseMeta: null });
});
afterEach(() => cleanup());

describe('SearchResultsView layering under the composer', () => {
  it('while loading, neither the panel nor its skeleton cards take a z-index', () => {
    act(() => {
      useChatStore.setState({ searchQuery: 'pricing', isSearching: true, searchResults: [] });
    });
    const { container } = renderView();
    const skeletonBars = Array.from(container.querySelectorAll<HTMLElement>('*')).filter((el) =>
      el.style.animation.includes('pulse'),
    );
    expect(skeletonBars.length).toBeGreaterThan(0);
    expect(zIndexed(container)).toEqual([]);
  });

  it('with results, neither the panel, its filter row nor its cards take a z-index', () => {
    act(() => {
      useChatStore.setState({
        searchQuery: 'pricing',
        searchId: 's-1',
        isSearching: false,
        searchResults: Array.from({ length: 12 }, (_, i) => hit(i)),
      });
    });
    const { container } = renderView();
    expect(screen.getAllByText(/^Doc \d+$/).length).toBeGreaterThan(0);
    expect(screen.getByRole('button', { name: 'Source' })).toBeTruthy();
    expect(zIndexed(container)).toEqual([]);
  });

  it.each(['Source', 'Author', 'Last modified by'])(
    'the %s filter opens outside the panel, so the scrolling list cannot clip it',
    async (name) => {
      act(() => {
        useChatStore.setState({
          searchQuery: 'pricing',
          searchId: 's-1',
          isSearching: false,
          searchResults: Array.from({ length: 12 }, (_, i) => hit(i)),
        });
      });
      const { container } = renderView();
      fireEvent.click(screen.getByRole('button', { name }));
      const option = await screen.findAllByRole('checkbox');
      expect(option.length).toBeGreaterThan(0);
      for (const el of option) expect(container.contains(el)).toBe(false);
    },
  );
});
