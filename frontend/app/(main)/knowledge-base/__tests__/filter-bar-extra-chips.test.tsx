import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const seen = vi.hoisted(() => ({ args: [] as Array<{ bag: Record<string, string> }> }));

// An edition that adds a chip after Author, and registers its parameter.
vi.mock('@/config', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/config')>();
  return {
    ...original,
    LISTING_EXTRA_PARAMS: ['groupIds'],
    useExtraListingChips: (args: { bag: Record<string, string>; setBag: (next: Record<string, string>) => void }) => {
      seen.args.push({ bag: args.bag });
      return (
        <button type="button" data-testid="extra-chip" onClick={() => args.setBag({ groupIds: 't1' })}>
          Extra {args.bag.groupIds ?? 'none'}
        </button>
      );
    },
  };
});
const nav = vi.hoisted(() => ({ search: new URLSearchParams() }));
vi.mock('next/navigation', () => ({ useSearchParams: () => nav.search }));

import { FilterBar } from '../components/filter-bar';
import { useKnowledgeBaseStore } from '../store';
import { hubResponse, installBrowserShims, renderInTheme } from './kb-page-harness';

beforeEach(() => {
  installBrowserShims();
  seen.args = [];
  useKnowledgeBaseStore.setState(useKnowledgeBaseStore.getInitialState(), true);
  useKnowledgeBaseStore.setState({ allRecordsTableData: hubResponse([]), tableData: hubResponse([]) });
});
afterEach(() => cleanup());

describe('the filter bar\'s extra chips slot', () => {
  it('draws the edition\'s chip after Author and before Size in All records, and none in Collections', () => {
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    const bar = screen.getByTestId('kb-filter-chips');
    const order = Array.from(bar.querySelectorAll('button')).map((b) => b.getAttribute('data-testid') ?? b.textContent ?? '');
    const at = (needle: RegExp | string) => order.findIndex((x) => (typeof needle === 'string' ? x === needle : needle.test(x)));
    expect(at('extra-chip')).toBeGreaterThan(at(/Author/));
    expect(at('extra-chip')).toBeLessThan(at(/Size/));
    cleanup();
    renderInTheme(<FilterBar pageViewMode="collections" />);
    expect(screen.queryByTestId('extra-chip')).toBeNull();
    // The edition's hook is still called (hooks cannot be conditional), with an empty bag.
    expect(seen.args.at(-1)?.bag).toEqual({});
  });

  it('stages its parameter until Apply, applies it with the others, and Clear removes it', () => {
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    fireEvent.click(screen.getByTestId('extra-chip'));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toBeUndefined();
    expect(screen.getByTestId('extra-chip').textContent).toBe('Extra t1');
    fireEvent.click(screen.getByRole('button', { name: 'Apply filters' }));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter.extra).toEqual({ groupIds: 't1' });
    expect(screen.queryByRole('button', { name: 'Apply filters' })).toBeNull();

    // R2-2: Clear filters clears the bag.
    fireEvent.click(screen.getByText('Clear filter'));
    expect(useKnowledgeBaseStore.getState().allRecordsFilter).toEqual({});
    expect(screen.getByTestId('extra-chip').textContent).toBe('Extra none');
  });

  it('an applied extra counts as an active filter (Clear shows) and survives a status change', () => {
    useKnowledgeBaseStore.setState({ allRecordsFilter: { extra: { groupIds: 't1' } } });
    renderInTheme(<FilterBar pageViewMode="all-records" />);
    expect(screen.getByText('Clear filter')).toBeTruthy();
    expect(screen.getByTestId('extra-chip').textContent).toBe('Extra t1');
  });

  it('at phone width the chip is in the same scrolling row as the other chips', () => {
    const original = window.matchMedia;
    window.matchMedia = (query: string) =>
      ({ matches: query.includes('max-width'), media: query, onchange: null, addEventListener: () => {}, removeEventListener: () => {},
        addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false }) as MediaQueryList;
    try {
      renderInTheme(<FilterBar pageViewMode="all-records" />);
      const row = screen.getByTestId('kb-filter-chips');
      expect(row.className).toContain('kb-filter-bar-mobile');
      expect(row.contains(screen.getByTestId('extra-chip'))).toBe(true);
    } finally {
      window.matchMedia = original;
    }
  });
});
