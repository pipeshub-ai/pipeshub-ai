import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import { FilterDropdown } from '../filter-dropdown';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));

afterEach(cleanup);

const ALPHA_BETA = [{ value: 'a', label: 'Alpha' }, { value: 'b', label: 'Beta' }];

function dropdown(props: { hasMore: boolean; onLoadMore: () => void; options?: typeof ALPHA_BETA }) {
  return (
    <Theme>
      <FilterDropdown label="Folders" options={ALPHA_BETA} selectedValues={[]} onSelectionChange={() => {}} {...props} />
    </Theme>
  );
}

function open(props: { hasMore: boolean; onLoadMore: () => void }) {
  const view = render(dropdown(props));
  fireEvent.click(screen.getByRole('button', { name: /Folders/ }));
  return view;
}

describe('FilterDropdown — the rest of a live list', () => {
  it('keeps "Load more" while more remain, though the list measured as scrolling when it opened', async () => {
    // Measured at the narrow height, the list overflows; at the tall one after a resize, it fits and never scrolls.
    const tall = vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(260);
    const box = vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(200);
    try {
      const onLoadMore = vi.fn();
      const view = open({ hasMore: true, onLoadMore });
      await screen.findByText('Alpha');
      // A page arrives while the list is open, so the list is measured with its rows in place.
      view.rerender(dropdown({ hasMore: true, onLoadMore, options: [...ALPHA_BETA, { value: 'c', label: 'Gamma' }] }));
      await screen.findByText('Gamma');

      fireEvent.click(await screen.findByRole('button', { name: 'Load more' }));
      expect(onLoadMore).toHaveBeenCalledTimes(1);
    } finally {
      tall.mockRestore();
      box.mockRestore();
    }
  });

  it('offers no "Load more" on the last page', async () => {
    open({ hasMore: false, onLoadMore: vi.fn() });
    await screen.findByText('Alpha');
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });
});
