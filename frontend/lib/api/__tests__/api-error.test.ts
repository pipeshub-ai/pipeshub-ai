import { AxiosError, type AxiosResponse } from 'axios';
import { describe, expect, it } from 'vitest';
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
