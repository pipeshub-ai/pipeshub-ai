'use client';

import type { CSSProperties, ReactNode } from 'react';

export interface DataTableColumn {
  key: string;
  label: string;
  numeric?: boolean;
}

export interface DataTableRow {
  key: string;
  cells: Record<string, ReactNode>;
}

const CELL: CSSProperties = {
  padding: 'var(--space-2) var(--space-3) var(--space-2) 0',
  fontSize: 'var(--font-size-2)',
  lineHeight: 'var(--line-height-2)',
  verticalAlign: 'top',
};

/** A plain table whose first column names the row. Wider than its place, it scrolls inside, by keyboard as well. */
export function DataTable({ name, columns, rows }: { name: string; columns: DataTableColumn[]; rows: DataTableRow[] }) {
  const align = (column: DataTableColumn): CSSProperties =>
    column.numeric ? { textAlign: 'end', fontVariantNumeric: 'tabular-nums' } : { textAlign: 'start' };
  return (
    <div role="group" aria-label={name} tabIndex={0} data-table-scroll-area="" style={{ overflowX: 'auto', maxWidth: '100%' }}>
      <table aria-label={name} style={{ width: '100%', borderCollapse: 'collapse' }}>
        <thead>
          <tr>
            {columns.map((column) => (
              <th key={column.key} scope="col" style={{ ...CELL, ...align(column), fontWeight: 'var(--font-weight-medium)', color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}>
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.key} style={{ borderTop: '1px solid var(--border-subtle)' }}>
              {columns.map((column, i) => {
                const style = { ...CELL, ...align(column), color: 'var(--text-primary)', fontWeight: 'var(--font-weight-regular)', ...(i === 0 ? { minWidth: 160, overflowWrap: 'anywhere' as const } : {}) };
                return i === 0 ? (
                  <th key={column.key} scope="row" style={style}>{row.cells[column.key]}</th>
                ) : (
                  <td key={column.key} data-numeric={column.numeric || undefined} style={style}>{row.cells[column.key]}</td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
