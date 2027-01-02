import type { TFunction } from 'i18next';
import { appLocale } from '@/lib/utils/app-locale';
import { formatDate } from '@/lib/utils/formatters';
import type { CellValue } from './types';

const DAY = /^(\d{4})-(\d{2})-(\d{2})$/;
/** Fields with a fixed list of words. Everything else is a source's own word and shown as it is. */
const WORD_FIELDS = new Set(['status', 'priority', 'state_category', 'deal_outcome']);
const MOMENT_FIELDS = new Set(['created', 'updated', 'resolved', 'completed']);
const DAY_FIELDS = new Set(['due', 'start_date', 'target_date', 'close_date']);

/** Two decimals, and for less than a hundredth its first two digits: what is not nothing is never written 0. */
export const formatNumber = (value: number): string => {
  const small = value !== 0 && Math.abs(value) < 0.01;
  return new Intl.NumberFormat(appLocale(), small ? { maximumSignificantDigits: 2 } : { maximumFractionDigits: 2 }).format(value || 0);
};

/** Our word for `word` under `keys`, else the word itself: never read as a key, a nesting or a placeholder. */
const ours = (t: TFunction, keys: string, word: string, shown = word): string =>
  (/^\w+$/.test(word) && t(`${keys}.${word}`, { defaultValue: '' })) || shown;

export const fieldLabel = (t: TFunction, field: string): string => ours(t, 'dashboards.fields', field);

/** `2026-06` as the reader writes a month. */
export function formatMonth(month: string): string {
  const date = new Date(`${month}-01T00:00:00Z`);
  if (Number.isNaN(date.getTime())) return month;
  return new Intl.DateTimeFormat(appLocale(), { month: 'short', year: 'numeric', timeZone: 'UTC' }).format(date);
}

/** The days a week can begin with (contracts/dashboards), each as a day of June 2026. */
const WEEK_STARTS: Record<string, number> = { monday: 1, saturday: 6, sunday: 7 };

export const formatWeekday = (day: string): string =>
  (WEEK_STARTS[day] ? new Intl.DateTimeFormat(appLocale(), { weekday: 'long', timeZone: 'UTC' }).format(Date.UTC(2026, 5, WEEK_STARTS[day])) : day);

export function valueLabel(t: TFunction, field: string | undefined, value: string): string {
  if (field && WORD_FIELDS.has(field)) return ours(t, 'dashboards.values', value.toLowerCase(), value);
  if (field === 'record_type') return ours(t, 'recordView.labels.recordTypes', value);
  return value;
}

/** A cell in words; null when the record holds nothing there. `timezone`: the zone the answer was made in. */
export function formatCell(t: TFunction, field: string, value: CellValue | undefined, timezone: string | undefined): string | null {
  if (value === null || value === undefined || value === '') return null;
  if (Array.isArray(value)) {
    if (value.length === 0) return null;
    return value.map((v) => formatCell(t, field, v, timezone)).join(', ');
  }
  if (typeof value === 'number') return formatNumber(value);
  // A day has no zone: read as a local date, it stays that day.
  const day = DAY_FIELDS.has(field) ? DAY.exec(value) : null;
  if (day) {
    const date = new Date(Number(day[1]), Number(day[2]) - 1, Number(day[3]));
    // A 45th is no day: the calendar would make another one of it.
    return date.getDate() === Number(day[3]) && date.getMonth() === Number(day[2]) - 1 ? formatDate(date.getTime()) : value;
  }
  const moment = MOMENT_FIELDS.has(field) ? new Date(value) : null;
  if (moment && !Number.isNaN(moment.getTime())) {
    return new Intl.DateTimeFormat(appLocale(), { dateStyle: 'medium', timeStyle: 'short', timeZone: timezone }).format(moment);
  }
  return valueLabel(t, field, value);
}

export const formatClock = (ms: number): string =>
  new Intl.DateTimeFormat(appLocale(), { hour: 'numeric', minute: '2-digit' }).format(ms);
