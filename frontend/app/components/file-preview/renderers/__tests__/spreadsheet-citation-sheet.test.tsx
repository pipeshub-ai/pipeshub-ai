import React from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import * as XLSX from 'xlsx';
import { SpreadsheetRenderer } from '../spreadsheet-renderer';
import type { PreviewCitation } from '../../types';

function workbookWithSharedRow(): ArrayBuffer {
  const wb = XLSX.utils.book_new();
  for (const [sheet, marker] of [['January', 'JAN-111'], ['February', 'FEB-222']]) {
    const rows = [['Month', 'Marker']];
    for (let row = 2; row <= 10; row++) rows.push([sheet, row === 7 ? marker : `${sheet}-${row}`]);
    XLSX.utils.book_append_sheet(wb, XLSX.utils.aoa_to_sheet(rows), sheet);
  }
  return XLSX.write(wb, { type: 'array', bookType: 'xlsx' }) as ArrayBuffer;
}

function mount(citations: PreviewCitation[]) {
  return render(
    <Theme>
      <SpreadsheetRenderer
        fileUrl="blob:http://localhost/report.xlsx"
        fileName="report.xlsx"
        fileType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        citations={citations}
        activeCitationId="c1"
      />
    </Theme>,
  );
}

function highlightedRow(container: HTMLElement): HTMLElement | null {
  return container.querySelector('tr[data-row="7"]');
}

describe('spreadsheet citation sheet selection', () => {
  beforeEach(() => {
    const bytes = workbookWithSharedRow();
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, arrayBuffer: async () => bytes })));
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('selects and highlights the cited sheet when two sheets share the row number', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'February reconciliation marker', paragraphNumbers: [7], sheetName: 'February' },
    ];
    const view = mount(citations);

    await waitFor(() => {
      const row = highlightedRow(view.container);
      expect(row?.textContent).toContain('FEB-222');
      expect(row?.style.backgroundColor).toBe('rgba(16, 185, 129, 0.25)');
    });
  });

  it.each([
    ['no sheet name', undefined],
    ['a sheet name not in the workbook', 'March'],
  ])('keeps the active sheet when the citation has %s', async (_label, sheetName) => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'January reconciliation marker', paragraphNumbers: [7], sheetName },
    ];
    const view = mount(citations);

    await waitFor(() => {
      const row = highlightedRow(view.container);
      expect(row?.textContent).toContain('JAN-111');
      expect(row?.style.backgroundColor).toBe('rgba(16, 185, 129, 0.25)');
    });
  });
});
