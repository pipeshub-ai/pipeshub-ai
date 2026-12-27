import { afterEach, describe, it, expect } from 'vitest';
import { i18n } from '@/lib/i18n';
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
    ['an id after an assignment with spaces around the sign', `recordId = ${OID}`],
    ['a leading id that was the subject', `${UUID} was deleted`],
  ])('replaces %s with the caller\'s fallback', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });

  it('keeps the subject when the id only followed it', () => {
    expect(getUserFacingErrorMessage(new Error(`Record ${UUID} was deleted`), FALLBACK)).toBe('Record was deleted');
  });

  it('replaces a JSON body keyed by an id with the fallback', () => {
    const processed = processError(httpError(403, { detail: `{"${OID}":"Permission denied"}` }));
    expect(getUserFacingErrorMessage(processed, FALLBACK)).toBe(FALLBACK);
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

describe('runtime and host details', () => {
  it.each([
    ['a file errno', "ENOENT: no such file or directory, open '/srv/data/x.json'"],
    ['a connect errno', 'connect ECONNREFUSED 127.0.0.1:8091'],
    ['a timeout errno', 'connect ETIMEDOUT'],
    ['a permission errno', 'EACCES: permission denied'],
    ['a bare errno', 'Upload failed: EPIPE'],
    ['a property read on undefined', "Cannot read properties of undefined (reading 'id')"],
    ['a property read on null', "Cannot read property 'map' of null"],
    ['a call on a non-function', 'this.client.send is not a function'],
    ['a JSON parse failure', 'Unexpected token < in JSON at position 0'],
    ['a truncated JSON body', 'Unexpected end of JSON input'],
    ['a server path', 'Could not load template from /app/dist/templates/mail.hbs'],
    ['a system path', 'Missing binary at /usr/local/bin/libreoffice'],
    ['a Windows path', 'Cannot open C:\\Program Files\\PipesHub\\config.json'],
    ['an IP and port', 'Could not reach 10.0.0.5:8091'],
    ['localhost and a port', 'Request to localhost:8000 failed'],
  ])('replaces %s with the caller\'s fallback', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });

  it.each([
    'Timeout must be between 1 and 60 seconds.',
    'Enter the mail server address and its port.',
    'Use the format host:port, for example mail.example.com:587.',
    'Version 1.2 is no longer supported. Update the app.',
    'Share it with your team and/or the whole workspace.',
    'Read-only access: ask an admin for edit rights.',
    'The file must be a PDF (.pdf) or Word document (.docx).',
  ])('keeps %j', (message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(message);
  });
});

describe('a list in a readable sentence', () => {
  it.each(['Allowed types: ["pdf", "docx"]', 'Choose one of ["viewer", "editor", "owner"].'])('keeps %j', (message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(message);
  });

  it.each([
    ['an object', 'Bad payload {"name": 1}'],
    ['an object with a space', '{ "message": "x" }'],
    ['an array of objects', '[{"loc":["body"],"msg":"x"}]'],
    ['an array of objects with spaces', 'Errors: [ { "field": "name" } ]'],
  ])('still replaces %s with the caller\'s fallback', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });
});

describe('a request that got no answer', () => {
  const FALLBACK_DE = 'Anmeldung fehlgeschlagen.';

  function noAnswer(code?: string, message = 'Network Error') {
    return new AxiosError(message, code);
  }

  afterEach(() => i18n.changeLanguage('en-US'));

  it("shows processError's sentence for a network failure, in the reader's language", async () => {
    await i18n.changeLanguage('de-DE');
    const network = i18n.t('apiError.network');
    expect(network).not.toBe('Network error. Please check your connection.');
    expect(getUserFacingErrorMessage(noAnswer(), FALLBACK_DE)).toBe(network);
    expect(getUserFacingErrorMessage(processError(noAnswer()), FALLBACK_DE)).toBe(network);
  });

  it("shows processError's sentence for a timeout, in the reader's language", async () => {
    await i18n.changeLanguage('de-DE');
    const timeout = noAnswer('ECONNABORTED', 'timeout of 1000ms exceeded');
    expect(processError(timeout).type).toBe(ErrorType.TIMEOUT_ERROR);
    expect(getUserFacingErrorMessage(timeout, FALLBACK_DE)).toBe(i18n.t('apiError.timedOut'));
  });

  it("keeps the server's words on an answer", () => {
    expect(getUserFacingErrorMessage(httpError(409, { message: 'Name already taken.' }), FALLBACK_DE)).toBe(
      'Name already taken.',
    );
  });
});

describe('a request the app cancelled', () => {
  const cancelledAxios = () => new AxiosError('canceled', 'ERR_CANCELED');

  it.each([
    ['a cancelled axios request', cancelledAxios],
    ['its ProcessedError', () => processError(cancelledAxios())],
    ['the quiet cancel for a changed account', () => ({ type: ErrorType.REQUEST_CANCELLED, message: 'Request was cancelled.' })],
    ['an aborted fetch', () => Object.assign(new Error('signal is aborted without reason'), { name: 'AbortError' })],
  ])("gives the caller's fallback for %s, never the cancellation text", (_label, make) => {
    expect(getUserFacingErrorMessage(make(), FALLBACK)).toBe(FALLBACK);
  });

  it("gives an empty answer when the caller's fallback is empty", () => {
    expect(getUserFacingErrorMessage(processError(cancelledAxios()), '')).toBe('');
    expect(getUserFacingErrorMessage({ type: ErrorType.REQUEST_CANCELLED, message: 'Request was cancelled.' }, '')).toBe('');
  });
});

describe('text that carries a token or secret', () => {
  it.each([
    ['a personal access token', 'Token phpat_Q2xhdWRlX3Rlc3RfdG9rZW4 was revoked'],
    ['a service token', 'Service token phsvc_eyJhbGciOiJIUzI1NiJ9 is not allowed here'],
    ['a JWT', 'Could not verify eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJlX2hlcmU for this request'],
    ['a bearer header', 'Rejected header Authorization: Bearer abcDEF123456ghiJKL'],
    ['a long hex secret', 'Webhook secret 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08 does not match'],
    ['a long base64 secret', 'Key dGhpc0lzQVNlY3JldEtleTEyMzQ1Njc4OTBhYmNkZWY= is invalid'],
  ])('replaces %s with the caller\'s fallback', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });

  it.each([
    'Bearer token is missing or invalid.',
    'The bearer token is an OAuth access token, a personal access token (`phpat_`) or a service token (`phsvc_`) rather than an interactive user session.',
    'Your session token expired. Sign in again.',
    'Supercalifragilisticexpialidocious-and-more-words is not a valid workspace name.',
    'Create a token under Settings, then paste it here.',
  ])('keeps %j', (message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(message);
  });
});

describe('a URL that names an internal host', () => {
  it.each([
    'Could not reach http://localhost:3000/api/v1/org',
    'Request to http://127.0.0.1:8088/api/v1/stream failed',
    'Upstream https://10.0.0.5/health answered 503',
    'Upstream http://192.168.1.20/x refused the call',
    'Could not reach http://connector-service:8088/api/v1/connectors',
    'Health check of http://query-service/health failed',
    'Broker http://kafka.pipeshub.svc:9092 is down',
    'Call to https://api.prod.internal/v2/items failed',
    'Store http://mongo.default.svc.cluster.local:27017 refused the login',
    'Printer at http://printer.local is offline',
    'Could not reach http://[::1]:8080/',
  ])('replaces %j with the caller\'s fallback', (message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });

  it.each([
    'See https://docs.pipeshub.com/connectors/slack for setup.',
    'Create a token at https://github.com/settings/tokens and paste it here.',
    'The server https://mail.example.com:8443 refused the sign-in. Check the address.',
    'Read https://docs.local-first.dev/guide before you start.',
    'Open https://localhost.example.com/help for help.',
  ])('keeps %j', (message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(message);
  });
});

describe('a provider credential in the text', () => {
  it.each([
    ['an OpenAI key', 'Provider refused key sk-abcdefghijklmnopqrstuvwx1234'],
    ['an OpenAI project key', 'Provider refused key sk-proj-abcdefghijklmnopqrstuv1234'],
    ['a Slack token', 'Slack refused xoxb-123456789012-abcdefghijkl'],
    ['an AWS access key id', 'Access denied for AKIAIOSFODNN7EXAMPLE'],
    ['a Google API key', 'Key AIzaSyA1234567890abcdefghijklmnopqrstuv is not valid'],
    ['a GitHub token', 'GitHub refused ghp_abcdefghijklmnopqrstuvwxyz0123456789'],
  ])('replaces %s with the caller\'s fallback', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });

  it.each([
    'The API key is missing. Add one under AI Models.',
    'Add an API key for OpenAI in Settings, then try again.',
    'This API key does not have access to the selected model.',
    'Use a task-based plan for this workspace.',
    'Ask your admin to connect Slack before you try again.',
    'Incorrect API key provided. Check the key and try again.',
  ])('keeps %j', (message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(message);
  });
});

describe('a masked key in a provider refusal (D4: mask, do not drop)', () => {
  it.each([
    [
      "OpenAI's refusal of a project key",
      'Incorrect API key provided: sk-proj-****abcd. You can find your API key at https://platform.openai.com/account/api-keys.',
      'Incorrect API key provided. You can find your API key at https://platform.openai.com/account/api-keys.',
    ],
    [
      'the refusal of a legacy key, quoted by the server',
      'The API key was rejected. OpenAI said: "Incorrect API key provided: sk-****6789."',
      'The API key was rejected. OpenAI said: "Incorrect API key provided."',
    ],
    [
      'a key masked in the middle',
      'Incorrect API key provided: sk-abc1********************xyz9. Check the key.',
      'Incorrect API key provided. Check the key.',
    ],
    [
      'a short key OpenAI echoes as typed',
      'Incorrect API key provided: test123. You can find your API key at https://platform.openai.com/account/api-keys.',
      'Incorrect API key provided. You can find your API key at https://platform.openai.com/account/api-keys.',
    ],
    [
      'a typed value with a quote inside it',
      "Incorrect API key provided: test'123. Check the key.",
      'Incorrect API key provided. Check the key.',
    ],
    [
      'a typed value with dots inside it',
      'Incorrect API key provided: my.key.v2. You can find your API key at https://platform.openai.com/account/api-keys.',
      'Incorrect API key provided. You can find your API key at https://platform.openai.com/account/api-keys.',
    ],
    ['a typed value that ends the text', "Incorrect API key provided: test'123", 'Incorrect API key provided'],
    ['a quoted masked value', "Incorrect API key provided: 'sk-****6789'. Check the key.", 'Incorrect API key provided. Check the key.'],
    ['a masked key inside a sentence', 'The key sk-proj-****abcd was refused by the provider', 'The key was refused by the provider'],
    ['a masked legacy key inside a sentence', 'The key sk-****************WXYZ was refused', 'The key was refused'],
    ['a masked key in quotes', "Key 'sk-****WXYZ' is not valid for this project.", 'Key is not valid for this project.'],
  ])('%s keeps the sentence without the fragment', (_label, message, shown) => {
    const text = getUserFacingErrorMessage(new Error(message), FALLBACK);
    expect(text).toBe(shown);
    expect(text).not.toMatch(/sk-|\*\*/);
  });

  it('reads the same through processError for a Node error envelope', () => {
    const processed = processError(
      httpError(400, {
        error: {
          code: 'HTTP_400',
          message: 'Incorrect API key provided: sk-proj-********************abcd. You can find your API key at https://platform.openai.com/account/api-keys.',
        },
      }),
    );
    expect(getUserFacingErrorMessage(processed, FALLBACK)).toBe(
      'Incorrect API key provided. You can find your API key at https://platform.openai.com/account/api-keys.',
    );
  });

  it.each([
    ['nothing but the fragment', 'sk-proj-****abcd'],
    ['one word left', 'Invalid sk-****6789'],
    ['a full key next to the refusal', 'Incorrect API key provided: sk-proj-abcdefghijklmnopqrstuv1234.'],
    ["Python's repr of the provider's error", "Error code: 401 - {'error': {'message': 'Incorrect API key provided: sk-****6789.', 'type': 'invalid_request_error'}}"],
  ])('falls back for %s', (_label, message) => {
    expect(getUserFacingErrorMessage(new Error(message), FALLBACK)).toBe(FALLBACK);
  });
});
