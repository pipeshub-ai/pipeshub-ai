import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';

vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { KbPaginationFooter } from '../kb-pagination';

afterEach(() => cleanup());

const base = { limit: 50, totalItems: 120, hasNext: true, hasPrev: true, nextCursor: 'n', prevCursor: 'p' };

function setup(p: Parameters<typeof KbPaginationFooter>[0]['pagination']) {
  const onCursorChange = vi.fn();
  render(
    <Theme>
      <KbPaginationFooter pagination={p} onCursorChange={onCursorChange} />
    </Theme>,
  );
  return onCursorChange;
}

describe('KbPaginationFooter', () => {
  it('Collections: Prev stays enabled when startIndex is not page-aligned and the range comes from start/end', () => {
    const onCursor = setup({ ...base, startIndex: 31, endIndex: 80 });
    expect(screen.getByText('Showing 31-80 of 120')).toBeTruthy();
    const prev = screen.getByRole('button', { name: /Previous/ });
    expect((prev as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(prev);
    expect(onCursor).toHaveBeenCalledWith('p', 'prev');
  });

  it('All Records: Prev follows hasPrev even with the fallback startIndex of 1; Next is disabled at the end', () => {
    setup({ ...base, startIndex: 1, endIndex: 7, hasNext: false, totalItems: 7 });
    expect((screen.getByRole('button', { name: /Previous/ }) as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByRole('button', { name: /Next/ }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText('Showing 1-7 of 7')).toBeTruthy();
  });

  it('All Records: a capped total reads as a lower bound, and so does the page count', () => {
    setup({ ...base, startIndex: 151, endIndex: 200, totalItems: 120, totalCapped: true });
    // The floor (100) is never below what the page already shows (to 200).
    expect(screen.getByText('Showing 151-200 of at least 200')).toBeTruthy();
    expect(screen.getByText('4 / 4+')).toBeTruthy();
  });

  it('All Records: a capped total is a stable floor, the same whatever the partial count says', () => {
    for (const partial of [155, 160, 122, 119]) {
      cleanup();
      setup({ ...base, startIndex: 1, endIndex: 50, totalItems: partial, totalCapped: true });
      expect(screen.getByText('Showing 1-50 of at least 100'), String(partial)).toBeTruthy();
    }
    cleanup();
    setup({ ...base, startIndex: 1, endIndex: 50, totalItems: 2400, totalCapped: true });
    expect(screen.getByText('Showing 1-50 of at least 1,000')).toBeTruthy();
  });

  it('All Records: an exact total is unchanged', () => {
    setup({ ...base, startIndex: 1, endIndex: 50, totalItems: 122, totalCapped: false });
    expect(screen.getByText('Showing 1-50 of 122')).toBeTruthy();
  });

  it('writes long numbers with separators', () => {
    setup({ ...base, startIndex: 60_001, endIndex: 60_050, totalItems: 4_355_491 });
    expect(screen.getByText('Showing 60,001-60,050 of 4,355,491')).toBeTruthy();
    expect(screen.getByText('1,201 / 87,110')).toBeTruthy();
  });
});
