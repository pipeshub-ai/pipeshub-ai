/**
 * The search filter row's limits: it offers no Type or date control (Author only in this release), and each
 * people filter stops at the 20 people the server takes per clause, saying so.
 */
import React from 'react';
import { describe, it, expect, afterEach, beforeAll, vi } from 'vitest';
import { render, screen, cleanup, fireEvent } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { i18n } from '@/lib/i18n';
import type { SearchResultItem } from '@/chat/types';
import { SearchFilterRow } from '../search-filter-row';
import { EMPTY_NARROWING, MAX_PEOPLE_PER_CLAUSE, type ResultNarrowing } from '../narrowing';

const pickerProps = vi.hoisted(() => [] as Array<Record<string, unknown>>);
vi.mock('@/app/components/ui/date-range-picker', () => ({
  DateRangePicker: (props: Record<string, unknown>) => {
    pickerProps.push(props);
    return null;
  },
}));

const people = Array.from({ length: 25 }, (_, i) => ({ id: `u-${i}`, name: `Person ${String(i).padStart(2, '0')}`, isCurrentUser: false }));
const results: SearchResultItem[] = people.map((p, i) => ({
  score: 0.5,
  citationType: 'vectordb|document',
  content: `c${i}`,
  metadata: {
    orgId: 'org-a',
    recordId: `r-${i}`,
    virtualRecordId: `v-${i}`,
    recordName: `Doc ${i}`,
    recordType: 'FILE',
    origin: 'CONNECTOR',
    connector: 'SHAREPOINT ONLINE',
    connectorId: 'sp-1',
    extension: 'pdf',
    mimeType: 'application/pdf',
    author: p,
  },
}));

beforeAll(async () => {
  globalThis.ResizeObserver ??= class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
  await i18n.changeLanguage('en-US');
});
afterEach(() => {
  cleanup();
  pickerProps.length = 0;
});

describe('SearchFilterRow limits', () => {
  it('offers no Type and no date control', () => {
    render(
      <Theme>
        <SearchFilterRow results={results} value={EMPTY_NARROWING} onChange={() => undefined} />
      </Theme>,
    );
    expect(pickerProps).toHaveLength(0);
    for (const control of ['Type', 'Date created', 'Last updated']) {
      expect(screen.queryAllByText(control)).toHaveLength(0);
    }
  });

  it('stops each people filter at 20 and says so', async () => {
    const onChange = vi.fn();
    const twenty: ResultNarrowing = { ...EMPTY_NARROWING, authorIds: people.slice(0, MAX_PEOPLE_PER_CLAUSE).map((p) => p.id) };
    render(
      <Theme>
        <SearchFilterRow results={results} value={twenty} onChange={onChange} />
      </Theme>,
    );
    expect(screen.getByRole('status').textContent).toBe('You can choose up to 20 people.');
    fireEvent.click(screen.getByRole('button', { name: /^Author/ }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Person 21' }));
    expect(onChange).toHaveBeenCalled();
    const next = onChange.mock.calls.at(-1)?.[0] as ResultNarrowing;
    expect(next.authorIds).toHaveLength(MAX_PEOPLE_PER_CLAUSE);
    expect(next.authorIds).not.toContain('u-21');
  });

  it('says nothing below the limit', () => {
    render(
      <Theme>
        <SearchFilterRow results={results} value={{ ...EMPTY_NARROWING, authorIds: ['u-1'] }} onChange={() => undefined} />
      </Theme>,
    );
    expect(screen.queryByRole('status')).toBeNull();
  });
});
