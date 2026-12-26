import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import * as XLSX from 'xlsx';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/theme-provider', () => ({ useThemeAppearance: () => ({ appearance: 'light' }) }));

import { SpreadsheetRenderer, citedSheet } from '../spreadsheet-renderer';
import { TextRenderer } from '../text-renderer';
import { declaredUnpackedBytes } from '../zip-size';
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

describe('dates and times', () => {
  async function show(bytes: ArrayBuffer, fileName: string) {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => bytes })));
    const { container } = render(<Theme><SpreadsheetRenderer fileUrl="blob:x" fileName={fileName} /></Theme>);
    await waitFor(() => expect(screen.getByText('Order')).toBeTruthy());
    return Array.from(container.querySelectorAll('tbody td')).map((cell) => cell.textContent);
  }

  it('shows a workbook cell in its own format, a short date with the year first, and never machine text', async () => {
    const ws = XLSX.utils.aoa_to_sheet([['Order', 'Day', 'At', 'Share', 'Sent'], [46085, 46085, 0.385417, 0.12, 46085.5]]);
    Object.assign(ws.A2, { z: 'dd/mm/yyyy' });
    Object.assign(ws.B2, { z: 'm/d/yy' });
    Object.assign(ws.C2, { z: 'hh:mm' });
    Object.assign(ws.D2, { z: '0%' });
    Object.assign(ws.E2, { z: 'dd.mm.yyyy hh:mm' });
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, 'Orders');
    const noon = new Date(Date.UTC(2026, 2, 4, 12)).toLocaleString(undefined, { timeZone: 'UTC' });
    const cells = await show(XLSX.write(wb, { type: 'array', bookType: 'xlsx' }), 'orders.xlsx');
    expect(cells).toEqual(expect.arrayContaining(['04/03/2026', '2026-03-04', '09:15', '12%', noon]));
  });

  it('shows a CSV as it is written', async () => {
    const csv = 'Order,Day,At,Code\n2026-03-04,12/11/2026,09:15,007\n';
    const cells = await show(Uint8Array.from(new TextEncoder().encode(csv)).buffer, 'orders.csv');
    expect(cells).toEqual(expect.arrayContaining(['2026-03-04', '12/11/2026', '09:15', '007']));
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

describe('a workbook that unpacks to more than a tab can hold', () => {
  const HUGE = 5 * 1024 ** 3;

  /** The bytes of a real workbook whose directory says one entry unpacks to `size`; past 4 GB the size sits in the extra field. */
  function claiming(size: number): ArrayBuffer {
    const bytes = new Uint8Array(workbook());
    const end = bytes.length - 22;
    const view = new DataView(bytes.buffer);
    const at = view.getUint32(end + 16, true);
    if (size < 0xffffffff) {
      view.setUint32(at + 24, size, true);
      return bytes.buffer;
    }
    const extraAt = at + 46 + view.getUint16(at + 28, true);
    const out = new Uint8Array(bytes.length + 12);
    out.set(bytes.subarray(0, extraAt));
    out.set(bytes.subarray(extraAt), extraAt + 12);
    const grown = new DataView(out.buffer);
    grown.setUint32(at + 24, 0xffffffff, true);
    grown.setUint16(at + 30, view.getUint16(at + 30, true) + 12, true);
    grown.setUint16(extraAt, 1, true);
    grown.setUint16(extraAt + 2, 8, true);
    grown.setBigUint64(extraAt + 4, BigInt(size), true);
    grown.setUint32(end + 12 + 12, view.getUint32(end + 12, true) + 12, true);
    return out.buffer;
  }

  it('counts what every entry says, and nothing for a file that is no zip', () => {
    const plain = declaredUnpackedBytes(workbook());
    expect(plain).toBeGreaterThan(1000);
    expect(plain).toBeLessThan(200_000);
    expect(declaredUnpackedBytes(claiming(HUGE))).toBeGreaterThan(HUGE);
    expect(declaredUnpackedBytes(new TextEncoder().encode('Name,Qty\nAsha,4\n').buffer as ArrayBuffer)).toBe(0);
  });

  it.each([300 * 1024 ** 2, HUGE])('is not read: the page says to download it (%i bytes)', async (size) => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => claiming(size) })));
    render(<Theme><SpreadsheetRenderer fileUrl="blob:x" fileName="big.xlsx" /></Theme>);
    expect(await screen.findByText('This file is too large to preview. Download it to open it.')).toBeTruthy();
    expect(screen.queryByText('summary-1')).toBeNull();
  });
});

describe('a plain text file', () => {
  it('runs each line in the direction of its own first letter', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, text: async () => 'مرحبا PipesHub' })));
    render(<Theme><TextRenderer fileUrl="blob:x" fileName="note.txt" /></Theme>);
    const { style } = await screen.findByText('مرحبا PipesHub');
    expect(style.unicodeBidi).toBe('plaintext');
    expect(style.textAlign).toBe('start');
  });
});
