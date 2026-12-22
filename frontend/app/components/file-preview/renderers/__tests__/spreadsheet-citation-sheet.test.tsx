import React from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, waitFor, fireEvent } from '@testing-library/react';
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

type RendererProps = React.ComponentProps<typeof SpreadsheetRenderer>;

function rendererElement(props: Partial<RendererProps>) {
  return (
    <Theme>
      <SpreadsheetRenderer
        fileUrl="blob:http://localhost/report.xlsx"
        fileName="report.xlsx"
        fileType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        activeCitationId="c1"
        {...props}
      />
    </Theme>
  );
}

function mount(citations: PreviewCitation[]) {
  return render(rendererElement({ citations }));
}

function mountInteractive(citations: PreviewCitation[]) {
  function Harness() {
    const [activeId, setActiveId] = React.useState<string | null>(null);
    return rendererElement({ citations, activeCitationId: activeId, onHighlightClick: setActiveId });
  }
  return render(<Harness />);
}

function highlightedRow(container: HTMLElement, row = 7): HTMLElement | null {
  return container.querySelector(`tr[data-row="${row}"]`);
}

function sheetTab(container: HTMLElement, name: string): HTMLElement {
  const tab = Array.from(container.querySelectorAll('div')).find(
    (el) => el.textContent === name && el.children.length === 0 && el.style.cursor === 'pointer',
  );
  if (!tab) throw new Error(`sheet tab not found: ${name}`);
  return tab;
}

async function expectSelectedSheet(container: HTMLElement, marker: string) {
  await waitFor(() => {
    expect(highlightedRow(container)?.textContent).toContain(marker);
  });
  // Let any citation effect settle before asserting the sheet stays selected.
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(highlightedRow(container)?.textContent).toContain(marker);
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
    ['an inherited constructor name', 'constructor'],
    ['an inherited toString name', 'toString'],
    ['an inherited __proto__ name', '__proto__'],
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

  it('clicks the citation for the displayed sheet when two sheets cite the same row', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c-jan', content: 'January reconciliation marker', paragraphNumbers: [7], sheetName: 'January' },
      { id: 'c-feb', content: 'February reconciliation marker', paragraphNumbers: [7], sheetName: 'February' },
    ];
    const view = mountInteractive(citations);

    await waitFor(() => {
      expect(highlightedRow(view.container)?.textContent).toContain('JAN-111');
    });
    fireEvent.click(highlightedRow(view.container)!);

    await waitFor(() => {
      const row = highlightedRow(view.container);
      expect(row?.textContent).toContain('JAN-111');
      expect(row?.style.backgroundColor).toBe('rgba(16, 185, 129, 0.25)');
    });
  });

  it('links the row to a citation whose sheet name is not in the workbook', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'March reconciliation marker', paragraphNumbers: [7], sheetName: 'March' },
    ];
    const onHighlightClick = vi.fn();
    const view = render(rendererElement({ citations, activeCitationId: null, onHighlightClick }));

    await waitFor(() => {
      expect(highlightedRow(view.container)?.textContent).toContain('JAN-111');
    });
    const row = highlightedRow(view.container)!;
    expect(row.getAttribute('data-citation-id')).toBe('c1');
    fireEvent.click(row);
    expect(onHighlightClick).toHaveBeenCalledWith('c1');
  });

  it('keeps a manually selected sheet after a citation jump', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'February reconciliation marker', paragraphNumbers: [7], sheetName: 'February' },
    ];
    const view = mount(citations);

    await waitFor(() => {
      expect(highlightedRow(view.container)?.textContent).toContain('FEB-222');
    });
    fireEvent.click(sheetTab(view.container, 'January'));
    await expectSelectedSheet(view.container, 'JAN-111');
  });

  it('does not highlight the same row on a manually selected sheet after a citation jump', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'February reconciliation marker', paragraphNumbers: [7], sheetName: 'February' },
    ];
    const view = mount(citations);

    await waitFor(() => {
      expect(highlightedRow(view.container)?.textContent).toContain('FEB-222');
    });
    fireEvent.click(sheetTab(view.container, 'January'));
    await waitFor(() => {
      const row = highlightedRow(view.container);
      expect(row?.textContent).toContain('JAN-111');
      expect(row?.style.backgroundColor).not.toBe('rgba(16, 185, 129, 0.25)');
    });

    fireEvent.click(sheetTab(view.container, 'February'));
    await waitFor(() => {
      const row = highlightedRow(view.container);
      expect(row?.textContent).toContain('FEB-222');
      expect(row?.style.backgroundColor).toBe('rgba(16, 185, 129, 0.25)');
    });
  });

  it('highlights the cited row again when the workbook reloads', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'February reconciliation marker', paragraphNumbers: [7], sheetName: 'February' },
    ];
    const view = mount(citations);

    await waitFor(() => {
      expect(highlightedRow(view.container)?.textContent).toContain('FEB-222');
    });
    fireEvent.click(sheetTab(view.container, 'January'));
    await expectSelectedSheet(view.container, 'JAN-111');

    view.rerender(rendererElement({ citations, fileUrl: 'blob:http://localhost/report-reloaded.xlsx' }));
    await waitFor(() => {
      const row = highlightedRow(view.container);
      expect(row?.textContent).toContain('FEB-222');
      expect(row?.style.backgroundColor).toBe('rgba(16, 185, 129, 0.25)');
    });
  });

  it('jumps back on a repeat citation click after manual sheet selection', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'February reconciliation marker', paragraphNumbers: [7], sheetName: 'February' },
    ];
    const view = mount(citations);

    await waitFor(() => {
      expect(highlightedRow(view.container)?.textContent).toContain('FEB-222');
    });
    fireEvent.click(sheetTab(view.container, 'January'));
    await expectSelectedSheet(view.container, 'JAN-111');

    view.rerender(rendererElement({ citations, activeCitationId: 'c1', citationClickVersion: 1 }));
    await expectSelectedSheet(view.container, 'FEB-222');
  });

  it('jumps to the cited sheet when a new citation is clicked', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'February reconciliation marker', paragraphNumbers: [7], sheetName: 'February' },
      { id: 'c2', content: 'February follow-up marker', paragraphNumbers: [7], sheetName: 'February' },
    ];
    const view = mount(citations);

    await waitFor(() => {
      expect(highlightedRow(view.container)?.textContent).toContain('FEB-222');
    });
    fireEvent.click(sheetTab(view.container, 'January'));
    await expectSelectedSheet(view.container, 'JAN-111');

    view.rerender(rendererElement({ citations, activeCitationId: 'c2' }));
    await expectSelectedSheet(view.container, 'FEB-222');
  });

  it('does not highlight or scroll again when a new equal citations array cites a missing row', async () => {
    const citations: PreviewCitation[] = [
      { id: 'c1', content: 'row beyond the workbook', paragraphNumbers: [999], sheetName: 'January' },
    ];
    const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout');
    // applyHighlight schedules the 700ms pulse dismiss; scrollToRow is called
    // from the same site, so no new highlight timer implies no new scroll either.
    const highlightTimers = () => setTimeoutSpy.mock.calls.filter(([, delay]) => delay === 700).length;

    try {
      const view = mount(citations);

      // The first navigation still highlights, even though the row is absent.
      await waitFor(() => {
        expect(highlightTimers()).toBe(1);
      });

      // A fresh array with the same content re-runs the citation effect.
      const nextCitations: PreviewCitation[] = [
        { id: 'c1', content: 'row beyond the workbook', paragraphNumbers: [999], sheetName: 'January' },
      ];
      view.rerender(rendererElement({ citations: nextCitations }));
      await new Promise((resolve) => setTimeout(resolve, 100));

      expect(highlightTimers()).toBe(1);
    } finally {
      setTimeoutSpy.mockRestore();
    }
  });
});
