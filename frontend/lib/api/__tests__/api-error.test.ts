import { AxiosError, type AxiosResponse } from 'axios';
import { afterEach, describe, expect, it } from 'vitest';
import { i18n } from '@/lib/i18n';
import deDE from '@/lib/i18n/locales/de-DE.json';
import { ErrorType, fieldErrorsOf, hasFieldErrors, isGoneError, processError } from '../api-error';

function axiosError(status: number, data: unknown): AxiosError {
  const err = new AxiosError('Request failed');
  err.response = { status, data, headers: {}, statusText: '', config: {} } as unknown as AxiosResponse;
  return err;
}

describe('processError code and details', () => {
  it('reads code and nested details from a structured error body', () => {
    const p = processError(
      axiosError(409, { error: { code: 'CONVERSATION_BUSY', message: 'Busy', details: { x: 1 } } }),
    );
    expect(p.type).toBe(ErrorType.CONFLICT);
    expect(p.code).toBe('CONVERSATION_BUSY');
    expect(p.details).toEqual({ x: 1 });
    expect(p.message).toBe('Busy');
  });

  it('prefers top-level details over nested ones', () => {
    const p = processError(
      axiosError(409, { details: { top: true }, error: { code: 'C', message: 'm', details: { x: 1 } } }),
    );
    expect(p.details).toEqual({ top: true });
  });

  it('leaves code undefined for a legacy string error', () => {
    const p = processError(axiosError(500, { error: 'boom' }));
    expect(p.code).toBeUndefined();
    expect(p.details).toBeUndefined();
    expect(p.message).toBe('boom');
  });
});

describe('isGoneError', () => {
  it('is true for 404 and 403 only', () => {
    expect(isGoneError(processError(axiosError(404, {})))).toBe(true);
    expect(isGoneError(processError(axiosError(403, {})))).toBe(true);
    expect(isGoneError(processError(axiosError(500, {})))).toBe(false);
    expect(isGoneError(processError(axiosError(409, {})))).toBe(false);
  });
});

describe('processError field errors', () => {
  const body = {
    error: {
      code: 'VALIDATION_ERROR',
      message: 'Name must be at most 100 characters.',
      fieldErrors: [
        { field: 'name', message: 'Name must be at most 100 characters.', code: 'TOO_BIG' },
        { field: 'name', message: 'ignored duplicate' },
        { field: 'description', message: ' Description is too long. ' },
        { field: '', message: 'no field' },
        { message: 'no field either' },
      ],
    },
  };

  it('maps the server field errors to field -> first message', () => {
    const p = processError(axiosError(400, body));
    expect(p.fieldErrors).toEqual({
      name: 'Name must be at most 100 characters.',
      description: 'Description is too long.',
    });
    expect(hasFieldErrors(p)).toBe(true);
    expect(fieldErrorsOf(p)).toEqual(p.fieldErrors);
  });

  it('leaves fieldErrors undefined when the body names none', () => {
    const p = processError(axiosError(400, { error: { code: 'X', message: 'm' } }));
    expect(p.fieldErrors).toBeUndefined();
    expect(hasFieldErrors(p)).toBe(false);
    expect(fieldErrorsOf(p)).toEqual({});
    expect(fieldErrorsOf(new Error('x'))).toEqual({});
  });
});

describe('the sentence shown when the server sends no words of its own', () => {
  afterEach(() => i18n.changeLanguage('en-US'));

  const noResponse = (code: string, message: string) => new AxiosError(message, code);
  const cases: Array<[string, () => AxiosError, keyof typeof deDE.apiError, string]> = [
    ['a cancelled request', () => noResponse('ERR_CANCELED', 'canceled'), 'cancelled', 'Request was cancelled.'],
    ['a timeout', () => noResponse('ECONNABORTED', 'timeout of 1ms exceeded'), 'timedOut', 'Request timed out. Please try again.'],
    ['no response', () => noResponse('ERR_NETWORK', 'Network Error'), 'network', 'Network error. Please check your connection.'],
    ['401', () => axiosError(401, {}), 'sessionExpired', 'Session expired. Please sign in again.'],
    ['403', () => axiosError(403, {}), 'forbidden', 'You do not have permission to perform this action.'],
    ['404', () => axiosError(404, {}), 'notFound', 'The requested resource was not found.'],
    ['400', () => axiosError(400, {}), 'invalidRequest', 'Invalid request. Please check your input.'],
    ['422', () => axiosError(422, {}), 'invalidRequest', 'Invalid request. Please check your input.'],
    ['413', () => axiosError(413, {}), 'uploadTooLarge', 'The upload is too large. Try a smaller file or fewer files.'],
    ['409', () => axiosError(409, {}), 'conflict', 'A conflict occurred. Please try again.'],
    ['500', () => axiosError(500, {}), 'serverError', 'Server error. Please try again later.'],
    ['502', () => axiosError(502, {}), 'serverError', 'Server error. Please try again later.'],
    ['418', () => axiosError(418, {}), 'unexpected', 'An unexpected error occurred.'],
  ];

  it.each(cases)("is in the reader's language for %s", async (_name, make, key) => {
    await i18n.changeLanguage('de-DE');
    expect(processError(make()).message).toBe(deDE.apiError[key]);
  });

  it.each(cases)('reads as before in English for %s', (_name, make, _key, english) => {
    expect(processError(make()).message).toBe(english);
  });

  it.each([
    ['a 401 message', 401, { message: 'Bitte erneut anmelden.' }, 'Bitte erneut anmelden.'],
    ['a message', 403, { message: 'Nur Admins.' }, 'Nur Admins.'],
    ['a message on an unmapped status', 418, { message: 'Kein Tee.' }, 'Kein Tee.'],
    ['a reason', 404, { reason: 'gone away' }, 'gone away'],
    ['a message that is also a key', 409, { message: 'apiError.forbidden' }, 'apiError.forbidden'],
    ['a message with interpolation marks', 500, { message: 'Hinweis: {{count}} x' }, 'Hinweis: {{count}} x'],
    ['a nested 413 message', 413, { error: { message: 'Max 10 MB.' } }, 'Max 10 MB.'],
  ] as const)("keeps the server's own words, untranslated, for %s", async (_name, status, body, words) => {
    await i18n.changeLanguage('de-DE');
    expect(processError(axiosError(status, body)).message).toBe(words);
  });
});
