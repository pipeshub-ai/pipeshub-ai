import { AxiosError, type AxiosResponse } from 'axios';
import { afterEach, describe, expect, it } from 'vitest';
import { i18n } from '@/lib/i18n';
import deDE from '@/lib/i18n/locales/de-DE.json';
import {
  ErrorType,
  fieldErrorsOf,
  getUserFacingErrorMessage,
  hasFieldErrors,
  isGoneError,
  processError,
} from '../api-error';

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
    expect(p.reasonCode).toBeUndefined();
    expect(p.details).toBeUndefined();
    expect(p.message).toBe('boom');
  });

  it('carries the nested reasonCode beside code', () => {
    const p = processError(
      axiosError(502, { error: { code: 'HTTP_BAD_GATEWAY', reasonCode: 'unreachable', message: 'm', requestId: 'r-1' } }),
    );
    expect(p).toMatchObject({ statusCode: 502, code: 'HTTP_BAD_GATEWAY', reasonCode: 'unreachable', requestId: 'r-1' });
  });

  it.each([42, '', null])('ignores a reasonCode that is not a non-empty string (%s)', (reasonCode) => {
    const p = processError(axiosError(502, { error: { code: 'HTTP_BAD_GATEWAY', reasonCode, message: 'm' } }));
    expect(p).not.toHaveProperty('reasonCode');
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

describe('processError reads the server words for every status', () => {
  const sentence = 'A skill named Weekly report already exists. Choose another name.';
  const bodies: Array<[string, unknown]> = [
    ['{detail: "..."}', { detail: sentence }],
    ['{detail: {message}}', { detail: { message: sentence, reasonCode: 'skill_exists' } }],
    ['{detail: {reason}}', { detail: { reason: sentence } }],
    ['{error: {message}}', { error: { code: 'CONFLICT', message: sentence } }],
    ['{error: {reason}} with no message', { error: { code: 'CONFLICT', reason: sentence } }],
    ['{error: "..."}', { error: sentence }],
    ['{message}', { message: sentence }],
    ['{reason}', { reason: sentence }],
  ];
  const statuses = [401, 403, 404, 409, 429, 500, 502, 503];

  for (const status of statuses) {
    it.each(bodies)(`${status} with %s`, (_label, body) => {
      expect(processError(axiosError(status, body)).message).toBe(sentence);
    });
  }

  it('names the field of a FastAPI validation entry on any status', () => {
    const body = { detail: [{ loc: ['body', 'name'], msg: 'Field required', type: 'missing' }] };
    expect(processError(axiosError(409, body)).message).toBe('name: Field required');
    expect(processError(axiosError(422, body)).message).toBe('name: Field required');
  });

  it('names the list field of a FastAPI validation entry for one of its items', () => {
    const body = {
      detail: [{ loc: ['body', 'record_ids', 0], msg: 'Input should be a valid string', type: 'string_type' }],
    };
    expect(processError(axiosError(422, body)).message).toBe('record_ids: Input should be a valid string');
  });

  it("prefers the Node envelope's own message over the reason it relays", () => {
    const body = { error: { message: 'The model check failed.', reason: 'budget exceeded: 0 left' } };
    expect(processError(axiosError(400, body)).message).toBe('The model check failed.');
  });

  it.each([
    [401, 'Session expired. Please sign in again.'],
    [403, 'You do not have permission to perform this action.'],
    [404, 'The requested resource was not found.'],
    [409, 'A conflict occurred. Please try again.'],
    [500, 'Server error. Please try again later.'],
  ])('keeps the %i fallback when the body has no words', (status, fallback) => {
    expect(processError(axiosError(status, { detail: { reasonCode: 'x' } })).message).toBe(fallback);
    expect(processError(axiosError(status, '<html>bad gateway</html>')).message).toBe(fallback);
  });
});

describe('processError statuses without a case of their own', () => {
  it.each([
    [402, ErrorType.CONFLICT],
    [410, ErrorType.NOT_FOUND],
    [412, ErrorType.CONFLICT],
    [415, ErrorType.VALIDATION_ERROR],
    [501, ErrorType.SERVER_ERROR],
  ])('%i reads as %s with a sentence of its own', (status, type) => {
    const p = processError(axiosError(status, {}));
    expect(p.type).toBe(type);
    expect(p.statusCode).toBe(status);
    expect(p.message).not.toBe('An unexpected error occurred.');
    expect(p.message).not.toMatch(/status code/);
  });

  it("keeps the server's words on those statuses", () => {
    const p = processError(axiosError(415, { error: { message: 'Only PDF and DOCX files can be imported.' } }));
    expect(p.message).toBe('Only PDF and DOCX files can be imported.');
  });

  it('still reads an unlisted status as unknown', () => {
    expect(processError(axiosError(418, {})).type).toBe(ErrorType.UNKNOWN_ERROR);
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
    ['402', () => axiosError(402, {}), 'paymentRequired', 'This needs a change to your plan or billing. Ask your workspace admin.'],
    ['410', () => axiosError(410, {}), 'gone', 'This is no longer available.'],
    ['412', () => axiosError(412, {}), 'preconditionFailed', 'This changed since you opened it. Refresh and try again.'],
    ['415', () => axiosError(415, {}), 'unsupportedMediaType', 'This type of file or content is not supported.'],
    ['501', () => axiosError(501, {}), 'notImplemented', 'The server does not support this yet.'],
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

describe('a refusal that would leave no way to sign in', () => {
  const sentence = (name: string) =>
    `Mail can't be turned off or deleted: emailed codes are the only way some people can sign in to ${name}.`;
  const refusal = (status: number, message: string, reasonCode?: string) =>
    processError(axiosError(status, { error: { code: 'HTTP_BAD_REQUEST', reasonCode, message } }));

  it.each(['Redis Fans', 'MongoDB Users Group', 'Kafka & Co'])(
    'reaches the reader although it names "%s"',
    (name) => {
      const error = refusal(400, sentence(name), 'sign_in_needs_mail');
      expect(getUserFacingErrorMessage(error, 'fallback')).toBe(sentence(name));
    },
  );

  it('passes a 503 saying which settings could not be read, by its reason code', () => {
    const message = "The Redis Fans settings can't be read: the settings store couldn't be reached. Please try again in a moment.";
    expect(getUserFacingErrorMessage(refusal(503, message, 'sign_in_check_failed'), 'fallback')).toBe(message);
    for (const error of [refusal(503, message), refusal(400, message, 'sign_in_check_failed'), refusal(503, sentence('Redis Fans'), 'sign_in_needs_mail')]) {
      expect(getUserFacingErrorMessage(error, 'fallback')).toBe('fallback');
    }
  });

  it.each([
    ['neither a reason code nor a status', undefined, undefined],
    ['a reason code this list does not have, and no status', 'another_reason', undefined],
    ['a listed reason code without its status', 'sign_in_needs_mail', undefined],
    ['a listed reason code on another status', 'sign_in_needs_mail', 500],
    ['a name every object has, as the reason code', 'constructor', undefined],
  ])('does not trust an error with %s', (_what, reasonCode, statusCode) => {
    const error = { type: ErrorType.UNKNOWN_ERROR, message: 'Traceback (most recent call last): KeyError', reasonCode, statusCode };
    expect(getUserFacingErrorMessage(error, 'fallback')).toBe('fallback');
  });

  it('leaves the filter as it is for everything else', () => {
    for (const error of [
      refusal(400, sentence('Redis Fans')),
      refusal(400, sentence('Redis Fans'), 'another_reason'),
      refusal(500, sentence('Redis Fans'), 'sign_in_needs_mail'),
    ]) {
      expect(getUserFacingErrorMessage(error, 'fallback')).toBe('fallback');
    }
  });
});
