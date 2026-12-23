/**
 * Dates and relative times follow the language the person chose in the app, not the browser's, so a page in Italian
 * does not mix in "22 Dec 2026" or "1 minute ago". English keeps the format it always had.
 */
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { i18n } from '@/lib/i18n';
import { formatDate, formatDateTime, formatEnabledDate, formatRelativeTime } from '../formatters';

// Local noon, so the calendar day is 22 December in every time zone the suite runs in.
const NOON = new Date(2026, 11, 22, 12, 0, 0).getTime();
const NOW = new Date(NOON);

beforeEach(async () => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  await i18n.changeLanguage('en-US');
});
afterEach(async () => {
  vi.useRealTimers();
  await i18n.changeLanguage('en-US');
});

describe('English is unchanged', () => {
  it('writes a date as "22 Dec 2026"', () => {
    expect(formatDate(NOON)).toBe('22 Dec 2026');
  });

  it('says "1 minute ago" and "4 minutes ago"', () => {
    expect(formatRelativeTime(NOW.getTime() - 60_000)).toBe('1 minute ago');
    expect(formatRelativeTime(NOW.getTime() - 4 * 60_000)).toBe('4 minutes ago');
  });

  it('keeps en-IN on the same date shape', async () => {
    await i18n.changeLanguage('en-IN');
    expect(formatDate(NOON)).toBe('22 Dec 2026');
  });
});

describe('Italian', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('it-IT');
  });

  it('writes the date with the Italian month', () => {
    expect(formatDate(NOON)).toMatch(/^22 dic\.? 2026$/);
  });

  it('writes relative times in Italian', () => {
    expect(formatRelativeTime(NOW.getTime() - 60_000)).toBe('1 minuto fa');
    expect(formatRelativeTime(NOW.getTime() - 4 * 60_000)).toBe('4 minuti fa');
    expect(formatRelativeTime(NOW.getTime() - 3 * 3_600_000)).toBe('3 ore fa');
  });

  it('writes a date with a time and a short date in Italian', () => {
    expect(formatDateTime(NOON)).toMatch(/^22 dic\.? 2026, /);
    expect(formatEnabledDate(NOW.getTime())).toMatch(/dic/);
  });
});

describe('a malformed app language', () => {
  it('formats as if no language were set, instead of throwing', () => {
    const outputs = () => [formatDate(NOON), formatRelativeTime(NOW.getTime() - 60_000), formatDateTime(NOON)];
    // Set directly: changeLanguage would resolve either value to a supported language first. A non-English tag is
    // the one that reaches Intl as it is.
    i18n.language = '';
    const unset = outputs();
    i18n.language = 'it_IT';
    expect(outputs).not.toThrow();
    expect(outputs()).toEqual(unset);
  });
});

describe('another language', () => {
  it('follows the app language, whatever the browser is set to', async () => {
    await i18n.changeLanguage('de-DE');
    expect(formatRelativeTime(NOW.getTime() - 4 * 60_000)).toBe('vor 4 Minuten');
    expect(formatDate(NOON)).toMatch(/^22\. Dez\.? 2026$/);
  });
});
