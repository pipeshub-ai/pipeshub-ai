import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import * as XLSX from 'xlsx';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));

import { SpreadsheetRenderer, citedSheet } from '../spreadsheet-renderer';
import type { PreviewCitation } from '../../types';

// Both sheets have a row 3; only the citation's sheet says which one it cites.
function workbook(names: string[] = ['Summary', 'Stock']): ArrayBuffer {
  const wb = XLSX.utils.book_new();
  for (const name of names) {
    const rows = [['Item', 'Value'], ...[1, 2, 3, 4].map((n) => [`${name.toLowerCase()}-${n}`, n])];
    XLSX.utils.book_append_sheet(wb, XLSX.utils.aoa_to_sheet(rows), name);
  }
  return XLSX.write(wb, { type: 'array', bookType: 'xlsx' });
}

Element.prototype.scrollIntoView = () => {};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function open(citation: PreviewCitation) {
  const bytes = workbook();
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => bytes })));
  render(
    <Theme>
      <SpreadsheetRenderer fileUrl="blob:x" fileName="stock.xlsx" citations={[citation]} activeCitationId={citation.id} />
    </Theme>,
  );
}

describe('a spreadsheet citation opens on its own sheet', () => {
  it('by the sheet it names, though the first sheet has the same row', async () => {
    await open({ id: 'c1', content: 'stock-2', paragraphNumbers: [3], sheetName: 'Stock', sheetNum: 2 });
    await waitFor(() => expect(screen.getByText('stock-2')).toBeTruthy());
    expect(screen.queryByText('summary-2')).toBeNull();
  });

  it('by its position when it names no sheet the workbook has', async () => {
    await open({ id: 'c1', content: 'stock-2', paragraphNumbers: [3], sheetName: 'Renamed', sheetNum: 2 });
    await waitFor(() => expect(screen.getByText('stock-2')).toBeTruthy());
  });

  it('as before when it says no sheet: the row on the shown sheet', async () => {
    await open({ id: 'c1', content: 'summary-2', paragraphNumbers: [3] });
    await waitFor(() => expect(screen.getByText('summary-2')).toBeTruthy());
  });
});

describe('a citation that names no place (a whole-file summary)', () => {
  it('opens the first sheet at the top and marks no row', async () => {
    const bytes = workbook();
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => bytes })));
    const citation = { id: 'c1', content: 'This workbook lists stock by lot.' };
    const { container } = render(
      <Theme>
        <SpreadsheetRenderer fileUrl="blob:x" fileName="s.xlsx" citations={[citation]} activeCitationId="c1" />
      </Theme>,
    );
    await waitFor(() => expect(screen.getByText('summary-2')).toBeTruthy());
    await new Promise((r) => setTimeout(r, 200));
    expect(screen.getByText('summary-2')).toBeTruthy();
    expect(container.querySelectorAll('tr[data-citation-id]').length).toBe(0);
  });
});

describe('the reader moves between sheets while a citation is active', () => {
  it('opens the cited sheet once, then another sheet stays open', async () => {
    await open({ id: 'c1', content: 'summary-2', paragraphNumbers: [3], sheetName: 'Summary', sheetNum: 1 });
    await waitFor(() => expect(screen.getByText('summary-2')).toBeTruthy());
    fireEvent.click(screen.getByText('Stock'));
    await waitFor(() => expect(screen.getByText('stock-2')).toBeTruthy());
    await new Promise((r) => setTimeout(r, 200));
    expect(screen.getByText('stock-2')).toBeTruthy();
    expect(screen.queryByText('summary-2')).toBeNull();
  });
});

describe('a sheet change while the cited row still pulses', () => {
  it('leaves the same row number on the newly opened sheet unmarked', async () => {
    const bytes = workbook();
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => bytes })));
    const citation = { id: 'c1', content: 'summary-2', paragraphNumbers: [3], sheetName: 'Summary', sheetNum: 1 };
    const { container } = render(
      <Theme>
        <SpreadsheetRenderer fileUrl="blob:x" fileName="s.xlsx" citations={[citation]} activeCitationId="c1" />
      </Theme>,
    );
    const lit = () => [...container.querySelectorAll('tr')].filter((r) => r.style.backgroundColor === 'rgba(16, 185, 129, 0.25)');
    await waitFor(() => expect(lit().map((r) => r.textContent)).toEqual([expect.stringContaining('summary-2')]));
    fireEvent.click(screen.getByText('Stock'));
    await waitFor(() => expect(screen.getByText('stock-2')).toBeTruthy());
    // Past the pulse's end (700 ms): its timer must not mark row 3 of the sheet the reader moved to.
    await new Promise((r) => setTimeout(r, 900));
    expect(lit()).toEqual([]);
  });
});

describe('the same row number on several sheets', () => {
  it('only the cited sheet marks its row', async () => {
    const bytes = workbook(['Summary', 'Stock', 'Archive']);
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => bytes })));
    const citation = { id: 'c1', content: 'stock-2', paragraphNumbers: [3], sheetName: 'Stock', sheetNum: 2 };
    const { container } = render(
      <Theme>
        <SpreadsheetRenderer fileUrl="blob:x" fileName="s.xlsx" citations={[citation]} activeCitationId={null} />
      </Theme>,
    );
    await waitFor(() => expect(screen.getByText('summary-2')).toBeTruthy());
    expect(container.querySelectorAll('tr[data-citation-id]').length).toBe(0);
    fireEvent.click(screen.getByText('Stock'));
    await waitFor(() => expect(screen.getByText('stock-2')).toBeTruthy());
    const marked = container.querySelectorAll('tr[data-citation-id="c1"]');
    expect(marked.length).toBe(1);
    expect(marked[0].textContent).toContain('stock-2');
    fireEvent.click(screen.getByText('Archive'));
    await waitFor(() => expect(screen.getByText('archive-2')).toBeTruthy());
    expect(container.querySelectorAll('tr[data-citation-id]').length).toBe(0);
  });

  it('two citations of the same row on two sheets: each sheet marks its own', async () => {
    const bytes = workbook();
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => bytes })));
    const a = { id: 'a', content: 'summary-2', paragraphNumbers: [3], sheetName: 'Summary', sheetNum: 1 };
    const b = { id: 'b', content: 'stock-2', paragraphNumbers: [3], sheetName: 'Stock', sheetNum: 2 };
    const { container } = render(
      <Theme>
        <SpreadsheetRenderer fileUrl="blob:x" fileName="s.xlsx" citations={[a, b]} activeCitationId={null} />
      </Theme>,
    );
    const ids = () => [...container.querySelectorAll('tr[data-citation-id]')].map((r) => r.getAttribute('data-citation-id'));
    await waitFor(() => expect(screen.getByText('summary-2')).toBeTruthy());
    expect(ids()).toEqual(['a']);
    fireEvent.click(screen.getByText('Stock'));
    await waitFor(() => expect(screen.getByText('stock-2')).toBeTruthy());
    expect(ids()).toEqual(['b']);
  });
});

describe('citedSheet', () => {
  const sheets = ['Summary', 'Stock'];
  it.each([
    [{ sheetName: 'Stock' }, 'Stock'],
    [{ sheetName: 'Nope', sheetNum: 1 }, 'Summary'],
    [{ sheetNum: 3 }, null],
    [{ sheetNum: 0 }, null],
    [{}, null],
  ])('%j -> %s', (c, expected) => expect(citedSheet(c, sheets)).toBe(expected));
});
