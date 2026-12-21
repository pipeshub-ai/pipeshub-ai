import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import * as XLSX from 'xlsx';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));

import { SpreadsheetRenderer, citedSheet } from '../spreadsheet-renderer';
import type { PreviewCitation } from '../../types';

// Both sheets have a row 3; only the citation's sheet says which one it cites.
function workbook(): ArrayBuffer {
  const wb = XLSX.utils.book_new();
  for (const name of ['Summary', 'Stock']) {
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
