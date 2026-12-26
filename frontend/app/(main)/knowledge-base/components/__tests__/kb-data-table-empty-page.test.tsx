import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/(main)/workspace/connectors/demo-data/components', () => ({ DemoSourceBadge: () => null, useDemoDataActive: () => false }));

const viewport = vi.hoisted(() => ({ mobile: false }));
vi.mock('@/lib/hooks/use-is-mobile', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/hooks/use-is-mobile')>()),
  useIsMobile: () => viewport.mobile,
  useIsBelowDesktop: () => viewport.mobile,
}));

import { KbDataTable } from '../kb-data-table';

const wrap = (ui: React.ReactElement) => render(<Theme>{ui}</Theme>);
const page = (hasNext: boolean, hasPrev = false) => ({ limit: 50, totalItems: 0, startIndex: 0, endIndex: 0, hasNext, hasPrev, nextCursor: hasNext ? 'c2' : null, prevCursor: hasPrev ? 'c0' : null });
const base = { items: [] as never[], pageViewMode: 'all-records' as const, onItemClick: vi.fn(), onCursorChange: vi.fn() };
const NOTE = 'No items on this page. More may follow.';

afterEach(() => {
  cleanup();
  viewport.mobile = false;
});

describe('an empty page with more behind it', () => {
  it('says so, in place of the "no records" heading, and keeps Next', () => {
    const onCursorChange = vi.fn();
    wrap(<KbDataTable {...base} onCursorChange={onCursorChange} pagination={page(true)} />);
    expect(screen.getByTestId('kb-empty-state').textContent).toContain(NOTE);
    expect(screen.queryByText('No records found')).toBeNull();
    const next = screen.getByRole('button', { name: /next/i });
    fireEvent.click(next);
    expect(onCursorChange).toHaveBeenCalledWith('c2', 'next');
  });

  it.each([[false, 'desktop'], [true, '375px']])('keeps the note and both pager buttons on %s (mobile=%s)', (mobile) => {
    viewport.mobile = mobile as boolean;
    wrap(<KbDataTable {...base} pagination={page(true, true)} />);
    expect(screen.getByTestId('kb-empty-state').textContent).toContain(NOTE);
    expect(screen.getByRole('button', { name: /next/i })).toBeTruthy();
    expect(screen.getByRole('button', { name: /prev/i })).toBeTruthy();
  });

  it('draws no "nothing here" mark and no hint line: the page is not empty-handed, it is only short', () => {
    wrap(<KbDataTable {...base} pagination={page(true)} />);
    const state = screen.getByTestId('kb-empty-state');
    expect(state.querySelector('svg')).toBeNull();
    expect(state.querySelectorAll('.rt-Text')).toHaveLength(1);
    cleanup();
    wrap(<KbDataTable {...base} pagination={page(false)} />);
    expect(screen.getByTestId('kb-empty-state').querySelector('svg')).not.toBeNull();
  });

  it('with filters on, it still says the page is empty rather than that nothing matched', () => {
    wrap(<KbDataTable {...base} hasActiveFilters pagination={page(true)} />);
    const state = screen.getByTestId('kb-empty-state');
    expect(state.textContent).toContain(NOTE);
    expect(state.textContent).not.toContain('No results found');
  });

  it('keeps Previous when the empty page is the last of several', () => {
    wrap(<KbDataTable {...base} pagination={page(false, true)} />);
    // No `hasNext`: nothing more may follow, so this is the ordinary empty state.
    expect(screen.getByTestId('kb-empty-state').textContent).not.toContain(NOTE);
    expect(screen.getByRole('button', { name: /prev/i })).toBeTruthy();
  });

  it('is the ordinary empty state when nothing follows', () => {
    wrap(<KbDataTable {...base} pagination={page(false)} />);
    const state = screen.getByTestId('kb-empty-state');
    expect(state.textContent).toContain('No records found');
    expect(state.textContent).not.toContain(NOTE);
  });

  it('is the ordinary empty state with no pager at all', () => {
    wrap(<KbDataTable {...base} />);
    expect(screen.getByTestId('kb-empty-state').textContent).toContain('No records found');
  });
});

describe('the string exists in every shared locale', () => {
  const dir = path.resolve(__dirname, '../../../../../lib/i18n/locales');
  const files = readdirSync(dir).filter((f) => f.endsWith('.json'));
  it('there are eleven locale files', () => expect(files).toHaveLength(11));
  it.each(files)('%s has kb.emptyPageMore, with no em dash', (f) => {
    const value = (JSON.parse(readFileSync(path.join(dir, f), 'utf8')).kb as Record<string, string>).emptyPageMore;
    expect(value, f).toBeTruthy();
    expect(value).not.toContain('—');
  });
});
