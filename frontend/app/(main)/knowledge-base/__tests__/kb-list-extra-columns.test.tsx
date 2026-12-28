import React from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react';
import axe from 'axe-core';
import { KbListView, type KbListExtraColumns } from '../components/kb-list-view';
import { hubNode, installBrowserShims, renderInTheme } from './kb-page-harness';

const viewport = vi.hoisted(() => ({ mobile: false, belowDesktop: false }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({
  useIsMobile: () => viewport.mobile,
  useIsBelowDesktop: () => viewport.belowDesktop,
}));

// jsdom computes no colours, and the list is mounted without the app's landmarks.
const AXE_OPTIONS: axe.RunOptions = { rules: { 'color-contrast': { enabled: false }, region: { enabled: false } } };

const OWNER_COLUMN: KbListExtraColumns = {
  columns: [{ id: 'owner', label: 'Owner', width: 90, minWidth: 90 }],
  cell: () => <span>Alice</span>,
};

function renderList() {
  renderInTheme(
    <KbListView
      items={[hubNode({ id: 'r1', name: 'Budget.xlsx' })]}
      selectedItems={new Set()}
      allSelected={false}
      sort={{ field: 'name', order: 'asc' }}
      onSelectAll={() => {}}
      onSelectItem={() => {}}
      onItemClick={() => {}}
      onSort={() => {}}
      extraColumns={OWNER_COLUMN}
    />,
  );
}

beforeAll(installBrowserShims);
afterEach(() => {
  cleanup();
  viewport.mobile = false;
  viewport.belowDesktop = false;
});

describe('records list with an extra column', () => {
  it("shows the extra column's header as one column header, not one nested in another", () => {
    renderList();

    expect(screen.getAllByRole('columnheader', { name: 'Owner' })).toHaveLength(1);
    expect(screen.getAllByRole('columnheader').filter((h) => h.querySelector('[role="columnheader"]'))).toEqual([]);
  });

  it('gives the extra column a resize handle like the built-in columns', () => {
    renderList();
    expect(screen.getAllByRole('separator', { hidden: true }).map((h) => h.getAttribute('aria-label'))).toEqual(
      expect.arrayContaining([expect.stringContaining('Owner')]),
    );
  });

  it('has no axe violations', async () => {
    renderList();
    await screen.findByRole('row', { name: 'Budget.xlsx' });

    const result = await axe.run(document.body, AXE_OPTIONS);
    expect(result.violations.map((v) => ({ rule: v.id, nodes: v.nodes.map((n) => n.target.join(' ')) }))).toEqual([]);
  });
});

function renderRows(items: ReturnType<typeof hubNode>[], showAuthorColumn?: boolean) {
  renderInTheme(
    <KbListView
      items={items}
      showAuthorColumn={showAuthorColumn}
      selectedItems={new Set()}
      allSelected={false}
      sort={{ field: 'name', order: 'asc' }}
      onSelectAll={() => {}}
      onSelectItem={() => {}}
      onItemClick={() => {}}
      onSort={() => {}}
    />,
  );
}

const authorCell = (rowName: string) => {
  const cells = within(screen.getByRole('row', { name: rowName })).getAllByRole('cell');
  const headers = screen.getAllByRole('columnheader').map((h) => h.textContent?.trim());
  const col = headers.indexOf('Author');
  expect(col).toBeGreaterThan(-1);
  // The header row has a selection column that rows also have, so indices line up.
  return cells[col];
};

describe('records list Author column', () => {
  it('shows the author with a mark and name', () => {
    renderRows([hubNode({ id: 'p1', name: 'P1.docx', author: { id: 'u-priya', name: 'Priya Shah' } })]);
    const cell = authorCell('P1.docx');
    expect(cell.textContent).toContain('Priya Shah');
    expect(cell.querySelector('[aria-hidden="true"]')?.textContent).toBe('PS');
  });

  it('a dash when no author', () => {
    renderRows([
      hubNode({ id: 'd1', name: 'D1.pdf', author: null }),
      hubNode({ id: 'd2', name: 'D2.pdf' }),
    ]);
    for (const name of ['D1.pdf', 'D2.pdf']) {
      const cell = authorCell(name);
      expect(cell.textContent).toBe('—');
      expect(cell.querySelector('[aria-hidden="true"]')).toBeNull();
    }
    expect(document.body.textContent).not.toMatch(/Unknown|Not recorded/);
  });

  it('shows no author on a folder row', () => {
    renderRows([hubNode({ id: 'f1', name: 'Folder', nodeType: 'folder', author: { id: 'u-priya', name: 'Priya Shah' } })]);
    expect(authorCell('Folder').textContent).toBe('—');
  });

  it('Last updated tooltip names modifier', async () => {
    renderRows([
      hubNode({ id: 'p1', name: 'P1.docx', updatedAt: Date.UTC(2026, 10, 3), lastModifiedBy: { id: 'u-arjun', name: 'Arjun Rao' } }),
    ]);
    const row = screen.getByRole('row', { name: 'P1.docx' });
    const date = within(row).getByText(/2026/);
    await act(async () => {
      fireEvent.focus(date);
    });
    expect((await screen.findAllByText('Last modified by Arjun Rao')).length).toBeGreaterThan(0);
  });

  it('F1: a nameless author or modifier shows a dash and adds no tooltip', async () => {
    renderRows([
      hubNode({
        id: 'n1',
        name: 'N1.docx',
        updatedAt: Date.UTC(2026, 10, 3),
        author: { id: 'p-nameless', name: null },
        lastModifiedBy: { id: 'p-nameless', name: null },
      }),
    ]);
    const cell = authorCell('N1.docx');
    expect(cell.textContent).toBe('—');
    expect(cell.querySelector('[aria-hidden="true"]')).toBeNull();
    const date = within(screen.getByRole('row', { name: 'N1.docx' })).getByText(/2026/);
    await act(async () => {
      fireEvent.focus(date);
    });
    expect(screen.queryByText(/Last modified by/)).toBeNull();
    expect(document.body.textContent).not.toContain('p-nameless');
  });

  it('Collections leave the column out, header and cells, and keep Size and Created', () => {
    renderRows([hubNode({ id: 'p1', name: 'P1.docx', author: { id: 'u-priya', name: 'Priya Shah' } })], false);
    expect(screen.queryByRole('columnheader', { name: 'Author' })).toBeNull();
    expect(screen.queryByText('Priya Shah')).toBeNull();
    expect(screen.getByRole('columnheader', { name: 'Size' })).toBeTruthy();
    expect(screen.getByRole('columnheader', { name: 'Created' })).toBeTruthy();
    const headers = screen.getAllByRole('columnheader').length;
    expect(within(screen.getByRole('row', { name: 'P1.docx' })).getAllByRole('cell').length).toBeLessThanOrEqual(headers);
  });

  it('column hidden below desktop', () => {
    viewport.belowDesktop = true;
    renderRows([hubNode({ id: 'p1', name: 'P1.docx', author: { id: 'u-priya', name: 'Priya Shah' } })]);
    expect(screen.queryByRole('columnheader', { name: 'Author' })).toBeNull();
    expect(screen.queryByText('Priya Shah')).toBeNull();
    expect(screen.queryByRole('columnheader', { name: 'Size' })).toBeNull();
  });
});

describe('records list on a narrow table', () => {
  // jsdom lays nothing out, so give every element the table width under test.
  const withTableWidth = (px: number) =>
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(px);
  const shown = (name: string) => screen.queryAllByRole('columnheader', { name: new RegExp(`^${name}`) }).length > 0;
  const renderNarrow = () =>
    renderInTheme(
      <KbListView
        items={[hubNode({ id: 'r1', name: 'Budget.xlsx' })]}
        selectedItems={new Set()}
        allSelected={false}
        sort={{ field: 'name', order: 'asc' }}
        onSelectAll={() => {}}
        onSelectItem={() => {}}
        onItemClick={() => {}}
        onSort={() => {}}
        extraColumns={OWNER_COLUMN}
      />,
    );
  afterEach(() => vi.restoreAllMocks());

  // Columns keep their width (the table scrolls rather than squeeze them), so they are judged at their default widths.
  // Without Author, Size and Created: selection 36 + name min(160, 15%) + status 56 + updated 116 + Owner 90 + actions 104;
  // those three need 136 + 84 + 112 = 332px more. At 870px name needs 130 (all fit, 864); at 700px 105 (details drop,
  // 507 + 332 > 700); at 400px 60 (462 > 400: Owner drops too).
  it('keeps every column when they fit', () => {
    withTableWidth(870);
    renderNarrow();
    expect(['Author', 'Size', 'Created', 'Owner'].filter(shown)).toEqual(['Author', 'Size', 'Created', 'Owner']);
  });

  it('drops Author, Size and Created first, then the extension columns, but never File name or Actions', () => {
    withTableWidth(700);
    renderNarrow();
    expect(['File name', 'Author', 'Size', 'Created', 'Owner', 'Actions'].filter(shown)).toEqual(['File name', 'Owner', 'Actions']);

    cleanup();
    withTableWidth(400);
    renderNarrow();
    expect(['File name', 'Owner', 'Actions'].filter(shown)).toEqual(['File name', 'Actions']);
  });
});
