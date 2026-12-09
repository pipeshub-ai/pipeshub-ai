import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import * as XLSX from 'xlsx';
import { SpreadsheetRenderer } from '../spreadsheet-renderer';
import type { PreviewCitation } from '../../types';

const h = React.createElement;
const feb: PreviewCitation = { id: 'feb', content: 'FEB-222', sheetName: 'February', paragraphNumbers: [7] };
const jan: PreviewCitation = { id: 'jan', content: 'JAN-111', sheetName: 'January', paragraphNumbers: [7] };
const both = [jan, feb];
const scroll = vi.fn();
let oldScroll: typeof Element.prototype.scrollIntoView;

beforeEach(() => {
  const workbook = XLSX.utils.book_new();
  for (const [sheet, marker] of [['January', 'JAN-111'], ['February', 'FEB-222']]) {
    const rows = [['Marker'], ['2'], ['3'], ['4'], ['5'], ['6'], [marker]];
    XLSX.utils.book_append_sheet(workbook, XLSX.utils.aoa_to_sheet(rows), sheet);
  }
  const bytes = XLSX.write(workbook, { type: 'array', bookType: 'xlsx' });
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => bytes })));
  oldScroll = Element.prototype.scrollIntoView;
  Element.prototype.scrollIntoView = scroll;
  scroll.mockClear();
});

afterEach(() => {
  cleanup();
  Element.prototype.scrollIntoView = oldScroll;
  vi.unstubAllGlobals();
});

function mount(citations: PreviewCitation[], activeCitationId: string | null) {
  const onHighlightClick = vi.fn();
  const tree = (id: string | null, version: number) => h(Theme, null, h(SpreadsheetRenderer, {
    fileUrl: 'blob:workbook', fileName: 'markers.xlsx',
    fileType: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    citations, activeCitationId: id, citationClickVersion: version, onHighlightClick,
  }));
  const view = render(tree(activeCitationId, 1));
  const row = () => view.container.querySelector<HTMLTableRowElement>('tr[data-row="7"]');
  return { ...view, row, onHighlightClick, jump: (id: string | null, version: number) => view.rerender(tree(id, version)) };
}

describe('worksheet-scoped Excel citations (#7179)', () => {
  it('opens February row 7 rather than January row 7 and scrolls to it', async () => {
    const view = mount(both, 'feb');
    await waitFor(() => expect(view.row()?.textContent).toContain('FEB-222'));
    expect(view.row()?.dataset.citationId).toBe('feb');
    expect(view.row()?.style.backgroundColor).toBe('rgba(16, 185, 129, 0.25)');
    expect(scroll.mock.contexts).toContain(view.row());
    fireEvent.click(view.row()!);
    expect(view.onHighlightClick).toHaveBeenCalledWith('feb');
  });

  it('can switch between same-row citations and repeat the same citation', async () => {
    const view = mount(both, 'feb');
    await waitFor(() => expect(view.row()?.textContent).toContain('FEB-222'));
    view.jump('jan', 2);
    await waitFor(() => expect(view.row()?.textContent).toContain('JAN-111'));
    expect(view.row()?.dataset.citationId).toBe('jan');
    scroll.mockClear();
    view.jump('jan', 3);
    await waitFor(() => expect(scroll.mock.contexts).toContain(view.row()));
  });

  it('does not mark January when manually browsing away from a February citation', async () => {
    const view = mount([feb], 'feb');
    await waitFor(() => expect(view.row()?.textContent).toContain('FEB-222'));
    fireEvent.click(view.getByText('January'));
    expect(view.row()?.textContent).toContain('JAN-111');
    expect(view.row()?.dataset.citationId).toBeUndefined();
    expect(view.row()?.style.backgroundColor).toBe('');
    fireEvent.click(view.row()!);
    expect(view.onHighlightClick).not.toHaveBeenCalled();
    view.jump('feb', 2);
    await waitFor(() => expect(view.row()?.textContent).toContain('FEB-222'));
  });

  it('does not fall back to an unrelated worksheet when the explicit name is missing', async () => {
    const view = mount([feb, { ...feb, id: 'missing', sheetName: 'March' }], 'feb');
    await waitFor(() => expect(view.row()?.textContent).toContain('FEB-222'));
    scroll.mockClear();
    view.jump('missing', 2);
    await waitFor(() => expect(view.row()?.style.backgroundColor).toBe('rgba(16, 185, 129, 0.08)'));
    expect(view.row()?.dataset.citationId).toBe('feb');
    expect(scroll).not.toHaveBeenCalled();
  });

  it('preserves the legacy active-sheet fallback for citations without worksheet metadata', async () => {
    const view = mount([{ ...jan, sheetName: undefined }], 'jan');
    await waitFor(() => expect(view.row()?.textContent).toContain('JAN-111'));
    expect(view.row()?.dataset.citationId).toBe('jan');
    expect(view.row()?.style.backgroundColor).toBe('rgba(16, 185, 129, 0.25)');
  });
});
