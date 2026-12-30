/**
 * PHONETABLES: at phone width EntityDataTable is a list of cards, so no column is cut off.
 * PT-1 every field is present with its label; PT-2 selection, row click and the action menu still work, and a
 * row checkbox is named by the name alone (the avatar initials are hidden);
 * PT-3 loading with no rows is an empty list; PT-4 desktop keeps the row layout.
 */
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import { EntityDataTable, type ColumnConfig } from '../entity-data-table';
import { AvatarCell } from '../avatar-cell';

type Row = { id: string; name: string; role: string; joined: string };

const rows: Row[] = [
  { id: 'u1', name: 'Ada Lovelace', role: 'Admin', joined: '1 Jan 2026' },
  { id: 'u2', name: 'Alan Turing', role: 'Member', joined: '2 Feb 2026' },
];
const columns: ColumnConfig<Row>[] = [
  { key: 'name', label: 'User', minWidth: '220px', render: (r) => <AvatarCell name={r.name} /> },
  { key: 'role', label: 'Role', width: '112px', render: (r) => <span>{r.role}</span> },
  { key: 'joined', label: 'Date Joined', width: '130px', render: (r) => <span>{r.joined}</span> },
];

function mockWidth(mobile: boolean) {
  window.matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches: mobile,
    media: query,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })) as unknown as typeof window.matchMedia;
}

function renderTable(props: Partial<React.ComponentProps<typeof EntityDataTable<Row>>> = {}) {
  const onSelectionChange = vi.fn();
  const onRowClick = vi.fn();
  const onAction = vi.fn();
  render(
    <Theme>
      <EntityDataTable<Row>
        columns={columns}
        data={rows}
        getItemId={(r) => r.id}
        selectedIds={new Set()}
        onSelectionChange={onSelectionChange}
        onRowClick={onRowClick}
        renderRowActions={(r) => (
          <button type="button" aria-label={`Actions for ${r.name}`} onClick={() => onAction(r.id)} />
        )}
        ariaLabel="Users"
        {...props}
      />
    </Theme>
  );
  return { onSelectionChange, onRowClick, onAction };
}

afterEach(cleanup);

describe('EntityDataTable at phone width', () => {
  it('PT-1 lists each row as a card with every field and its label', () => {
    mockWidth(true);
    renderTable();
    const list = screen.getByRole('list', { name: 'Users' });
    const cards = within(list).getAllByRole('listitem');
    expect(cards).toHaveLength(2);
    expect(screen.queryByRole('row')).toBeNull();
    const first = within(cards[0]);
    expect(first.getByText('Ada Lovelace')).toBeTruthy();
    expect(first.getAllByRole('definition').map((d) => d.textContent)).toEqual(['Admin', '1 Jan 2026']);
    expect(first.getAllByRole('term').map((d) => d.textContent)).toEqual(['Role', 'Date Joined']);
  });

  it('PT-2 selection, row click and the action menu still work', () => {
    mockWidth(true);
    const { onSelectionChange, onRowClick, onAction } = renderTable();
    // Exact name: AvatarCell's initials ("AT") must not be read before it.
    fireEvent.click(screen.getByRole('checkbox', { name: 'Alan Turing' }));
    expect(onSelectionChange).toHaveBeenLastCalledWith(new Set(['u2']));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select all' }));
    expect(onSelectionChange).toHaveBeenLastCalledWith(new Set(['u1', 'u2']));
    expect(onRowClick).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Actions for Ada Lovelace' }));
    expect(onAction).toHaveBeenCalledWith('u1');
    expect(onRowClick).not.toHaveBeenCalled();

    const card = screen.getAllByRole('listitem')[1];
    fireEvent.keyDown(card, { key: 'Enter' });
    expect(onRowClick).toHaveBeenCalledWith(rows[1]);
    fireEvent.click(screen.getByText('Ada Lovelace'));
    expect(onRowClick).toHaveBeenLastCalledWith(rows[0]);
  });

  it('PT-3 loading with no rows renders an empty list and an unchecked select-all', () => {
    mockWidth(true);
    renderTable({ data: [], isLoading: true });
    expect(screen.getByRole('list', { name: 'Users' }).children).toHaveLength(0);
    expect(screen.getByRole('checkbox', { name: 'Select all' }).getAttribute('data-state')).toBe('unchecked');
  });

  it('PT-4 desktop keeps the row layout', () => {
    mockWidth(false);
    renderTable();
    expect(screen.queryByRole('list')).toBeNull();
    const [header, ...tableRows] = screen.getAllByRole('row');
    expect(tableRows).toHaveLength(2);
    expect(within(header).getAllByRole('columnheader').map((c) => c.textContent)).toEqual(
      expect.arrayContaining(['User', 'Role', 'Date Joined']),
    );
    expect(within(tableRows[0]).getByText('1 Jan 2026')).toBeTruthy();
  });
});

/**
 * TABLEBEHAV: desktop rows behave like a product table.
 * TB-1 shift-click selects a range; TB-2 Escape clears; TB-3 a reload keeps the rows on screen;
 * TB-4 select-all is indeterminate when some rows are selected; TB-5 a click that ends a text selection
 * does not open the row.
 */
describe('EntityDataTable behaviours', () => {
  const three: Row[] = [...rows, { id: 'u3', name: 'Grace Hopper', role: 'Member', joined: '3 Mar 2026' }];

  it('TB-1 shift-click selects every row from the last clicked box', () => {
    mockWidth(false);
    const { onSelectionChange } = renderTable({ data: three });
    fireEvent.click(screen.getByRole('checkbox', { name: 'Ada Lovelace' }));
    expect(onSelectionChange).toHaveBeenLastCalledWith(new Set(['u1']));
    fireEvent.click(screen.getByRole('checkbox', { name: 'Grace Hopper' }), { shiftKey: true });
    // selectedIds is controlled and still empty here, so the range is anchor..target set to "selected"
    expect(onSelectionChange).toHaveBeenLastCalledWith(new Set(['u1', 'u2', 'u3']));
  });

  it('TB-2 Escape inside the table clears the selection', () => {
    mockWidth(false);
    const { onSelectionChange } = renderTable({ selectedIds: new Set(['u1']) });
    fireEvent.keyDown(screen.getAllByRole('row')[1], { key: 'Escape' });
    expect(onSelectionChange).toHaveBeenLastCalledWith(new Set());
  });

  it('TB-3 a reload keeps the rows on screen, marked busy; a load with no rows shows the skeleton', () => {
    mockWidth(false);
    renderTable({ isLoading: true });
    expect(screen.getByText('Ada Lovelace')).toBeTruthy();
    expect(document.querySelector('.skeleton-shimmer')).toBeNull();
    expect(screen.getByRole('table').getAttribute('aria-busy')).toBe('true');
    cleanup();
    renderTable({ isLoading: true, data: [] });
    expect(document.querySelector('.skeleton-shimmer')).toBeTruthy();
  });

  it('TB-4 select-all shows "some" when part of the page is selected', () => {
    mockWidth(false);
    renderTable({ selectedIds: new Set(['u1']) });
    expect(screen.getByRole('checkbox', { name: 'Select all' }).getAttribute('data-state')).toBe('indeterminate');
  });

  it('TB-5 a click that ends a text selection does not open the row', () => {
    mockWidth(false);
    const { onRowClick } = renderTable();
    const spy = vi.spyOn(window, 'getSelection').mockReturnValue({ toString: () => 'Admin' } as Selection);
    fireEvent.click(screen.getByText('Admin'));
    expect(onRowClick).not.toHaveBeenCalled();
    spy.mockRestore();
    fireEvent.click(screen.getByText('Admin'));
    expect(onRowClick).toHaveBeenCalledWith(rows[0]);
  });
});

describe('column resizing', () => {
  // jsdom has no PointerEvent; without it the pointer events below carry no button or clientX
  if (typeof window.PointerEvent === 'undefined') {
    (window as unknown as { PointerEvent: typeof MouseEvent }).PointerEvent = class extends MouseEvent {};
  }
  afterEach(() => window.localStorage.clear());

  it('trades width between the two columns either side of an edge, stops at the minimum, saves it, and double-click resets', () => {
    mockWidth(false);
    // jsdom lays nothing out: the columns' widths on screen are given
    const onScreen: Record<string, number> = { name: 400, role: 112, joined: 130 };
    const spy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return { width: onScreen[this.dataset.colKey ?? ''] ?? 0 } as DOMRect;
    });
    renderTable();
    const cell = (key: string) => document.querySelector<HTMLElement>(`[data-col-key="${key}"]`)!;
    const edges = screen.getAllByRole('separator', { hidden: true });
    // An edge between each pair of columns; none after the last, whose neighbour is the actions column
    expect(edges).toHaveLength(2);
    const drag = (dx: number) => {
      fireEvent.pointerDown(edges[0], { button: 0, clientX: 100 });
      act(() => {
        window.dispatchEvent(new PointerEvent('pointermove', { clientX: 100 + dx }));
        window.dispatchEvent(new PointerEvent('pointerup'));
      });
    };

    drag(50);
    expect(cell('name').style.flex).toBe('1 1 450px');
    expect(cell('role').style.width).toBe('62px');
    expect(cell('joined').style.width).toBe('130px');
    // In a narrower window a column shrinks no further than this, the header and the cells alike
    expect(cell('role').style.minWidth).toBe('62px');
    expect(screen.getAllByRole('row')[1].querySelectorAll<HTMLElement>('[role="cell"]')[2].style.minWidth).toBe('62px');

    // Role stops at the 56px floor, however far the pointer goes
    drag(500);
    expect(cell('name').style.flex).toBe('1 1 456px');
    expect(cell('role').style.width).toBe('56px');
    expect(Object.values(JSON.parse(window.localStorage.getItem('pipeshub.table.columnWidths.name,role,joined')!))).toEqual([456, 56, 130]);

    fireEvent.doubleClick(edges[0]);
    expect(cell('role').style.width).toBe('112px');
    expect(window.localStorage.getItem('pipeshub.table.columnWidths.name,role,joined')).toBeNull();
    spy.mockRestore();
  });
});
