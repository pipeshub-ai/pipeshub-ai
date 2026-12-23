import { describe, expect, it } from 'vitest';
import * as XLSX from 'xlsx';
import { cellText, isCsvSpreadsheet, processWorkbook, readSpreadsheet } from '../spreadsheet-renderer';

const csvBytes = (text: string) => new TextEncoder().encode(text).buffer as ArrayBuffer;

function firstDataRow(wb: XLSX.WorkBook): string[] {
  const { data, sheets } = processWorkbook(wb);
  const sheet = data[sheets[0]];
  const row = sheet.data.find((r) => !r.__isHeaderRow);
  return sheet.visibleColumns.map((_, i) => String(row?.[`__col_${i}`] ?? ''));
}

describe('spreadsheet preview cell text', () => {
  it('shows a CSV date exactly as the file has it', () => {
    const wb = readSpreadsheet(csvBytes('instrument,last_calibrated,tag\nBalance B-12,2026-11-03,drennikor\n'), true);
    expect(firstDataRow(wb)).toEqual(['Balance B-12', '2026-11-03', 'drennikor']);
  });

  it('keeps CSV numbers and leading zeros as written', () => {
    const wb = readSpreadsheet(csvBytes('code,qty\n00420,1200.50\n'), true);
    expect(firstDataRow(wb)).toEqual(['00420', '1200.50']);
  });

  it('shows a workbook date as that calendar day in every time zone', () => {
    const nov3 = Date.UTC(2026, 10, 3);
    const serial = nov3 / 86_400_000 + 25_569;
    const ws = XLSX.utils.aoa_to_sheet([['item', 'due'], ['Bolt', 0]]);
    ws.B2 = { t: 'n', v: serial, z: 'yyyy-mm-dd' };
    const wb = XLSX.utils.book_new();
    XLSX.utils.book_append_sheet(wb, ws, 'Stock');
    const out = XLSX.write(wb, { type: 'array', bookType: 'xlsx' }) as ArrayBuffer;
    const [, due] = firstDataRow(readSpreadsheet(out, false));
    expect(due).toBe(new Date(nov3).toLocaleDateString(undefined, { timeZone: 'UTC' }));
    expect(due).not.toMatch(/GMT|:/);
  });

  it('shows a date with a time as a date and time', () => {
    const when = new Date(Date.UTC(2026, 10, 3, 14, 30));
    expect(cellText({ t: 'd', v: when })).toBe(when.toLocaleString(undefined, { timeZone: 'UTC' }));
  });

  it('prefers the formatted text the reader kept', () => {
    expect(cellText({ t: 'n', v: 0.5, w: '50%' })).toBe('50%');
    expect(cellText(undefined)).toBe('');
  });

  it('detects CSV by extension or by MIME type', () => {
    expect(isCsvSpreadsheet('stock.CSV')).toBe(true);
    expect(isCsvSpreadsheet('colors (2)', 'text/csv')).toBe(true);
    expect(isCsvSpreadsheet('stock.xlsx', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')).toBe(false);
  });
});
