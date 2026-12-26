import { describe, expect, it } from 'vitest';
import {
  formatClock,
  formatDate,
  formatDateTime,
  formatDayMonth,
  formatTime,
  formatWeekdayDateTime,
  formatWeekdayName,
  formatWeekdayTime,
} from '../dates';
import { inZone } from './in-zone';

const AT = Date.UTC(2026, 10, 9, 15, 30);

describe('dates: the clock time follows the reader time zone, whole-hour or not', () => {
  // 15:30 UTC on 9 Nov 2026
  it.each([
    ['UTC', '3:30 PM'],
    ['Asia/Kolkata', '9:00 PM'],
    ['America/St_Johns', '12:00 PM'],
  ])('%s', (zone, want) => {
    expect(inZone(zone, () => formatTime(AT, 'en-US')).replace(/\s/g, ' ')).toBe(want);
  });
});

describe('dates: one way to write a date, by the reader locale', () => {
  it('writes the same instant in each locale its own way', () => {
    expect(formatDate(AT, 'en-US')).toBe('Nov 9, 2026');
    expect(formatDate(AT, 'en-GB')).toBe('9 Nov 2026');
    expect(formatDate(new Date(AT).toISOString(), 'de-DE')).toBe('09.11.2026');
  });

  it('takes an ISO string, a number or a Date alike', () => {
    const iso = new Date(AT).toISOString();
    expect(formatDateTime(iso, 'en-US')).toBe(formatDateTime(AT, 'en-US'));
    expect(formatDateTime(new Date(AT), 'en-US')).toBe(formatDateTime(AT, 'en-US'));
  });

  it('shows nothing for an unreadable value and survives a malformed locale', () => {
    expect(formatDate('not a date', 'en-US')).toBe('');
    expect(formatDateTime(Number.NaN, 'en-US')).toBe('');
    expect(formatDate(AT, 'not_a_locale!!')).toMatch(/2026/);
  });

  it('has the compact shapes the lists use', () => {
    expect(formatDayMonth(AT, 'en-US')).toBe('Nov 9');
    expect(formatWeekdayTime(AT, 'en-US')).toMatch(/^Mon/);
    expect(formatWeekdayDateTime(AT, 'en-US', false)).not.toMatch(/2026/);
    expect(formatWeekdayDateTime(AT, 'en-US', true)).toMatch(/2026/);
    expect(formatClock(9, 5, 'en-US')).toBe('9:05 AM');
    expect(formatWeekdayName(0, 'en-US')).toBe('Sunday');
    expect(formatWeekdayName(7, 'en-US')).toBe('Sunday');
  });
});
