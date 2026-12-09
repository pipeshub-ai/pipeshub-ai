import { describe, it, expect, afterEach } from 'vitest';
import { AxiosError, AxiosHeaders } from 'axios';
import { i18n } from '@/lib/i18n';
import csCZ from '@/lib/i18n/locales/cs-CZ.json';
import deDE from '@/lib/i18n/locales/de-DE.json';
import esES from '@/lib/i18n/locales/es-ES.json';
import zhCN from '@/lib/i18n/locales/zh-CN.json';
import { busyMessage, parseRetryAfter, processError } from '../api-error';

function httpError(status: number, data: unknown, headers: Record<string, string> = {}) {
  const error = new AxiosError(`Request failed with status code ${status}`);
  error.response = {
    status,
    statusText: '',
    data,
    headers: new AxiosHeaders(headers),
    config: { headers: new AxiosHeaders() },
  } as never;
  return error as AxiosError<never>;
}

describe('busy and slow responses', () => {
  it.each([429, 503, 504])('%i with no message reads as busy, never as axios text', (status) => {
    const processed = processError(httpError(status, {}));
    expect(processed.message).toBe(busyMessage());
    expect(processed.message).not.toMatch(/status code/);
  });

  it('uses the Retry-After seconds when the server sends them', () => {
    const processed = processError(httpError(503, {}, { 'retry-after': '5' }));
    expect(processed.message).toBe('PipesHub is busy right now. Please try again in 5 seconds.');
  });

  it("prefers the server's own words", () => {
    const processed = processError(
      httpError(503, { error: { message: "We couldn't confirm your sign-in just now." } }),
    );
    expect(processed.message).toBe("We couldn't confirm your sign-in just now.");
  });
});

describe('Retry-After parsing', () => {
  const now = Date.parse('Wed, 21 Oct 2026 07:28:00 GMT');

  it('reads whole seconds and a future HTTP date', () => {
    expect(parseRetryAfter('7', now)).toBe(7);
    expect(parseRetryAfter('Wed, 21 Oct 2026 07:28:04 GMT', now)).toBe(4);
  });

  it('ignores a past date, garbage and waits too long to quote', () => {
    expect(parseRetryAfter('Wed, 21 Oct 2026 07:27:00 GMT', now)).toBeUndefined();
    expect(parseRetryAfter('soon', now)).toBeUndefined();
    expect(parseRetryAfter('600', now)).toBeUndefined();
    expect(parseRetryAfter('600', now, Infinity)).toBe(600);
  });

  it('quotes the seconds left when a busy response sends a date', () => {
    const inFive = new Date(Date.now() + 4_500).toUTCString();
    const processed = processError(httpError(503, {}, { 'retry-after': inFive }));
    expect(processed.message).toMatch(/^PipesHub is busy right now\. Please try again in [45] seconds\.$/);
  });
});

describe('access notice codes on a search that found nothing or could not check', () => {
  const notices = [{ code: 'connector_syncing', connectorName: 'Jira' }];

  it('a 404 carries them without a body status, and reads as the empty search', async () => {
    const { isSearchNoAccessibleDocumentsNotFound } = await import('../api-error');
    const processed = processError(httpError(404, { error: { message: 'none' }, accessNotices: notices }));
    expect(processed.details).toEqual({ accessNotices: notices });
    expect(isSearchNoAccessibleDocumentsNotFound(processed)).toBe(true);
    expect(isSearchNoAccessibleDocumentsNotFound(processError(httpError(404, { error: { message: 'gone' } })))).toBe(false);
  });

  it('a 503 keeps them beside its own message', () => {
    const processed = processError(httpError(503, { error: { message: 'try later' }, accessNotices: [{ code: 'check_unavailable' }] }));
    expect(processed.details).toEqual({ accessNotices: [{ code: 'check_unavailable' }] });
    expect(processed.message).toBe('try later');
  });

  it('a 404 preserves searchIncomplete alone or alongside accessNotices and reads as empty search', async () => {
    const { isSearchNoAccessibleDocumentsNotFound } = await import('../api-error');
    const note = 'Title matching could not finish in time; results may be incomplete.';

    const alone = processError(httpError(404, { error: { message: 'none' }, searchIncomplete: note }));
    expect(alone.details).toEqual({ searchIncomplete: note });
    expect(isSearchNoAccessibleDocumentsNotFound(alone)).toBe(true);

    const both = processError(httpError(404, { error: { message: 'none' }, accessNotices: notices, searchIncomplete: note }));
    expect(both.details).toEqual({ accessNotices: notices, searchIncomplete: note });
    expect(isSearchNoAccessibleDocumentsNotFound(both)).toBe(true);

    const blank = processError(httpError(404, { error: { message: 'gone' }, searchIncomplete: '   ' }));
    expect(blank.details).toBeUndefined();
    expect(isSearchNoAccessibleDocumentsNotFound(blank)).toBe(false);
  });
});

describe("the busy sentence in the reader's language", () => {
  afterEach(() => i18n.changeLanguage('en-US'));
  const withCount = (template: string, count: number) => template.replace('{{count}}', String(count));

  const busyIn = { 'cs-CZ': csCZ, 'de-DE': deDE, 'es-ES': esES, 'zh-CN': zhCN } as const;

  it.each([
    ['cs-CZ', 1, 'busyIn_one'],
    ['cs-CZ', 3, 'busyIn_few'],
    ['cs-CZ', 5, 'busyIn_other'],
    ['es-ES', 1, 'busyIn_one'],
    ['es-ES', 5, 'busyIn_other'],
    ['zh-CN', 1, 'busyIn_other'],
    ['de-DE', 1, 'busyIn_one'],
    ['de-DE', 30, 'busyIn_other'],
  ] as const)('%s, %i seconds, reads the %s form', async (language, seconds, form) => {
    await i18n.changeLanguage(language);
    const apiError: Record<string, string> = busyIn[language].apiError;
    expect(busyMessage(seconds)).toBe(withCount(apiError[form], seconds));
  });

  it('says one second, not one seconds, in English', () => {
    expect(busyMessage(1)).toBe('PipesHub is busy right now. Please try again in 1 second.');
  });

  it('has its own sentence when the server gave no wait', async () => {
    await i18n.changeLanguage('de-DE');
    expect(busyMessage()).toBe(deDE.apiError.busy);
  });

  it("quotes a 503's Retry-After in the reader's language", async () => {
    await i18n.changeLanguage('cs-CZ');
    expect(processError(httpError(503, {}, { 'retry-after': '4' })).message).toBe(withCount(csCZ.apiError.busyIn_few, 4));
  });
});
