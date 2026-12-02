import { describe, it, expect } from 'vitest';
import { AxiosError, AxiosHeaders } from 'axios';
import { ErrorType, getUserFacingErrorMessage, processError } from '../api-error';

const FALLBACK = 'We couldn\'t do that. Please try again in a moment.';

function httpError(status: number, data: unknown) {
  const error = new AxiosError(`Request failed with status code ${status}`);
  error.response = {
    status,
    statusText: '',
    data,
    headers: new AxiosHeaders(),
    config: { headers: new AxiosHeaders() },
  } as never;
  return error as AxiosError<never>;
}

describe('getUserFacingErrorMessage', () => {
  it("keeps the server's words when they were written for a reader", () => {
    const message = 'This collection was removed. Refresh the page to see the current list.';
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(message);
  });

  it.each([
    ['axios wording', 'Request failed with status code 500'],
    ['a Python repr', "KeyError: 'llm'"],
    ['a traceback', 'Traceback (most recent call last): ...'],
    ['an object that never stringified', 'Backend error: [object Object]'],
    ['an internal service name', 'Error publishing to Kafka topic records'],
    ['a socket code', 'read ECONNRESET'],
    ['a class-name prefix', 'ValueError: invalid literal for int()'],
    ['a dotted class-name prefix', 'pydantic.ValidationError: 1 validation error'],
    ['a bare Error: prefix', 'Error: connect timeout'],
    ['an exception repr', "HTTPException(status_code=500, detail='boom')"],
    ['a Python stack frame', 'File "/app/main.py", line 12, in handler'],
    ['a JavaScript stack frame', 'Cannot read x\n    at handler (/app/dist/index.js:10:5)'],
    ['SQL', 'SELECT * FROM users WHERE id = 1'],
    ['a database complaint', 'duplicate key value violates unique constraint "users_email_key"'],
    ['a JSON blob', '{"message":"A skill named X already exists"}'],
    ['a JSON list', '[{"loc":["body","name"],"msg":"Field required"}]'],
    ['an internal service failure', 'Failed to get response from AI service'],
    ['an id with nothing else', '65f1c2ab9e4d7a3b1c0d8e2f'],
  ])('replaces %s with the caller\'s fallback', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });

  it('falls back when there is no message at all', () => {
    expect(getUserFacingErrorMessage(undefined, FALLBACK)).toBe(FALLBACK);
    expect(getUserFacingErrorMessage({ message: '   ' }, FALLBACK)).toBe(FALLBACK);
  });

  it('reads a processed API error', () => {
    const processed = processError(httpError(403, { reason: 'You can only share collections you own.' }));
    expect(processed.type).toBe(ErrorType.AUTHORIZATION_ERROR);
    expect(getUserFacingErrorMessage(processed, FALLBACK)).toBe(
      'You can only share collections you own.',
    );
  });

  it('keeps a readable sentence that happens to mention a status code', () => {
    const message = 'The status code field is required.';
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(message);
  });

  it('keeps the plain sentence a real request id travels beside', () => {
    // A signed-in request id is `<24-hex user id>-<nanoid>`, so the id must not
    // sit inside the sentence: it would look technical and take the words with it.
    const processed = processError(
      httpError(500, {
        error: {
          code: 'INTERNAL_ERROR',
          message:
            "Something went wrong on PipesHub's side. Please try again; if it keeps happening, ask your admin for help.",
          requestId: '65f1c2ab9e4d7a3b1c0d8e2f-AbC123',
        },
      }),
    );
    expect(processed.requestId).toBe('65f1c2ab9e4d7a3b1c0d8e2f-AbC123');
    expect(getUserFacingErrorMessage(processed, FALLBACK)).toContain(
      "went wrong on PipesHub's side",
    );
  });

  it("reads an axios error's body, not axios's own wording", () => {
    // An AxiosError is also an Error, so order matters here.
    const error = httpError(403, { reason: 'You can only share collections you own.' });
    expect(error).toBeInstanceOf(Error);
    expect(getUserFacingErrorMessage(error, FALLBACK)).toBe(
      'You can only share collections you own.',
    );
  });

  it("shows search's out-of-credit sentence from a 503, not a retry hint", () => {
    // The Node gateway's error body. Retrying never refills a provider balance.
    const sentence =
      "Search can't run because the embedding model's provider account is out of credit. An admin can add credit with the provider, or choose another embedding model in Workspace > AI Models.";
    const error = httpError(503, { error: { code: 'SERVICE_UNAVAILABLE', message: sentence } });
    expect(processError(error).message).toBe(sentence);
    expect(getUserFacingErrorMessage(error, FALLBACK)).toBe(sentence);
  });

  it.each([
    ['a null message', { type: ErrorType.SERVER_ERROR, message: null }],
    ['a number message', { message: 42 }],
    ['an object message', { message: { nested: true } }],
    ['a bare string', 'just a string'],
    ['null', null],
  ])('does not throw on %s', (_label, value) => {
    expect(() => getUserFacingErrorMessage(value, FALLBACK)).not.toThrow();
    expect(getUserFacingErrorMessage(value, FALLBACK)).toBe(FALLBACK);
  });

  it('never surfaces axios text for a 500 with an empty body', () => {
    const processed = processError(httpError(500, {}));
    expect(processed.message).not.toMatch(/status code/);
    expect(getUserFacingErrorMessage(processed, FALLBACK)).toBe(
      'Server error. Please try again later.',
    );
  });
});

describe('an upload over its limit (413)', () => {
  it("reads as a refused request with the server's words, not as an unknown failure", () => {
    const processed = processError(
      httpError(413, { error: { message: 'One of the files is larger than the 30 MB limit.' } }),
    );
    expect(processed.type).toBe(ErrorType.VALIDATION_ERROR);
    expect(processed.statusCode).toBe(413);
    expect(processed.message).toBe('One of the files is larger than the 30 MB limit.');
  });

  it("names the size when a proxy's 413 carries no words", () => {
    const processed = processError(httpError(413, '<html><body>413 Request Entity Too Large</body></html>'));
    expect(processed.type).toBe(ErrorType.VALIDATION_ERROR);
    expect(processed.message).toBe('The upload is too large. Try a smaller file or fewer files.');
  });

  it('keeps the generic sentence for a 400 with no words', () => {
    expect(processError(httpError(400, '')).message).toBe('Invalid request. Please check your input.');
  });
});

describe('a readable sentence the old filter dropped', () => {
  it.each([
    'Error setting smtp config',
    'Error exchanging authorization code',
    'Errors were found in the form. Fix them and try again.',
    'Select a file from the list.',
  ])('keeps %j', (message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(message);
  });
});

describe('an id inside an otherwise readable sentence', () => {
  it.each([
    ['Record 65f1c2ab9e4d7a3b1c0d8e2f could not be read', 'Record could not be read'],
    ['Agent 3f2a9c1e-8b7d-4e6f-9a0b-1c2d3e4f5a6b not found', 'Agent not found'],
    ["Agent with id '3f2a9c1e-8b7d-4e6f-9a0b-1c2d3e4f5a6b' not found.", 'Agent not found.'],
    ['Conversation not found: 65f1c2ab9e4d7a3b1c0d8e2f', 'Conversation not found'],
    ['You do not have access to 65f1c2ab9e4d7a3b1c0d8e2f.', 'You do not have access.'],
    ['Collection (id: 65f1c2ab9e4d7a3b1c0d8e2f) was removed.', 'Collection was removed.'],
  ])('drops the id from %j', (message, shown) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(shown);
  });

  it('reads the masked sentence from a 404 body', () => {
    const processed = processError(
      httpError(404, { detail: 'Knowledge base 3f2a9c1e-8b7d-4e6f-9a0b-1c2d3e4f5a6b not found' }),
    );
    expect(getUserFacingErrorMessage(processed, FALLBACK)).toBe('Knowledge base not found');
  });

  it('leaves a sentence without ids as it is', () => {
    expect(getUserFacingErrorMessage(new Error('Name is required.'), FALLBACK)).toBe('Name is required.');
  });
});

describe('an id whose removal would not leave a readable sentence', () => {
  const UUID = '3f2a9c1e-8b7d-4e6f-9a0b-1c2d3e4f5a6b';
  const OID = '65f1c2ab9e4d7a3b1c0d8e2f';

  it.each([
    ['an id inside a URL path', `Cannot GET /api/v1/records/${UUID}/stream`],
    ['an id inside a query string', `Not found: /api/v1/kb?recordId=${OID}`],
    ['an id glued to a file name', `Could not open ${OID}.json`],
    ['two ids joined by "and"', `Shared with ${UUID} and ${OID}`],
    ['an id that was the object of a word mid-sentence', `Moved to ${UUID} yesterday`],
    ['a single word left', `Invalid ${UUID}`],
  ])('replaces %s with the caller\'s fallback', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });

  it('drops a dangling word before a sentence end that is not the last one', () => {
    expect(getUserFacingErrorMessage(new Error(`No access to ${UUID}. Ask the owner for access.`), FALLBACK)).toBe(
      'No access. Ask the owner for access.',
    );
  });

  it('leaves the words of a later sentence as they are', () => {
    expect(
      getUserFacingErrorMessage(new Error(`Record ${OID} is locked. Ask an admin to turn it on.`), FALLBACK),
    ).toBe('Record is locked. Ask an admin to turn it on.');
  });
});

describe('technical text the old filter caught and the class-name pattern must still catch', () => {
  it.each([
    ['a sentence that opens with "Exception"', 'Exception occurred while processing the request'],
    ['an ArangoDB driver error', 'Error creating collection: [HTTP 409][ERR 1210] unique constraint violated'],
    [
      'an ArangoDB driver error naming an id',
      'Failed to fetch record 3f2a9c1e-8b7d-4e6f-9a0b-1c2d3e4f5a6b: [HTTP 404][ERR 1202] document not found',
    ],
  ])('replaces %s with the caller\'s fallback', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });
});
