import { describe, expect, it } from 'vitest';
import { i18n } from '@/lib/i18n';
import csCZ from '@/lib/i18n/locales/cs-CZ.json';
import deDE from '@/lib/i18n/locales/de-DE.json';
import zhCN from '@/lib/i18n/locales/zh-CN.json';
import { locales } from '@/lib/i18n/locales';
import {
  CHAT_STREAM_ERROR_MESSAGES,
  STREAM_ERROR_MESSAGES,
  isReadableServerText,
  sessionExpiredError,
  StreamError,
  streamFailure,
  streamHttpError,
} from '../stream-errors';

function jsonResponse(status: number, body: unknown, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    statusText: 'Status Text',
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

describe('streamHttpError', () => {
  it('asks the user to wait on a 429, using Retry-After when present', async () => {
    const err = await streamHttpError(
      jsonResponse(429, { error: { code: 'RATE_LIMITED' } }, { 'Retry-After': '12' }),
      CHAT_STREAM_ERROR_MESSAGES,
    );
    expect(err).toBeInstanceOf(StreamError);
    expect(err.message).toBe('PipesHub is busy right now. Please try again in 12 seconds.');
    expect(err.message).not.toContain('429');
  });

  it("asks the user to wait in the reader's language", async () => {
    await i18n.changeLanguage('de-DE');
    try {
      const timed = await streamHttpError(jsonResponse(503, {}, { 'Retry-After': '5' }), CHAT_STREAM_ERROR_MESSAGES);
      expect(timed.message).toBe(deDE.apiError.busyIn_other.replace('{{count}}', '5'));
      const bare = await streamHttpError(jsonResponse(504, {}), CHAT_STREAM_ERROR_MESSAGES);
      expect(bare.message).toBe(deDE.apiError.busy);
    } finally {
      await i18n.changeLanguage('en-US');
    }
  });

  it('says the session expired on a 401', async () => {
    const err = await streamHttpError(jsonResponse(401, {}), CHAT_STREAM_ERROR_MESSAGES);
    expect(err.message).toBe(CHAT_STREAM_ERROR_MESSAGES.sessionExpired);
  });

  it("keeps a clear 4xx message from the server", async () => {
    const err = await streamHttpError(
      jsonResponse(400, { error: { message: 'No AI model is set up for this workspace yet.' } }),
      CHAT_STREAM_ERROR_MESSAGES,
    );
    expect(err.message).toBe('No AI model is set up for this workspace yet.');
  });

  it('replaces technical server text with a plain message', async () => {
    const forbidden = await streamHttpError(
      jsonResponse(403, { detail: "KeyError: 'orgId'" }),
      CHAT_STREAM_ERROR_MESSAGES,
    );
    expect(forbidden.message).toBe(CHAT_STREAM_ERROR_MESSAGES.forbidden);

    const server = await streamHttpError(
      jsonResponse(500, { error: { message: 'Internal server error' } }),
      CHAT_STREAM_ERROR_MESSAGES,
    );
    expect(server.message).toBe(CHAT_STREAM_ERROR_MESSAGES.unavailable);
    expect(server.message).not.toContain('500');
  });

  it('copes with a body that is not JSON', async () => {
    const html = new Response('<html>Bad gateway</html>', { status: 502, statusText: 'Bad Gateway' });
    const err = await streamHttpError(html);
    expect(err.message).toBe(STREAM_ERROR_MESSAGES.unavailable);
  });
});

describe('streamFailure', () => {
  it('says PipesHub could not be reached when the request never got an answer', () => {
    const err = streamFailure(new TypeError('Failed to fetch'), false, CHAT_STREAM_ERROR_MESSAGES);
    expect(err.message).toBe(CHAT_STREAM_ERROR_MESSAGES.offline);
  });

  it('says the answer was interrupted when the connection dropped mid-answer', () => {
    const err = streamFailure(new TypeError('network error'), true, CHAT_STREAM_ERROR_MESSAGES);
    expect(err.message).toBe(CHAT_STREAM_ERROR_MESSAGES.interrupted);
  });

  it('uses neutral wording outside chat', () => {
    expect(streamFailure(new Error('terminated'), true).message).toBe(STREAM_ERROR_MESSAGES.interrupted);
    expect(STREAM_ERROR_MESSAGES.interrupted).not.toContain('Regenerate');
  });

  it('passes through an error already written for the user', () => {
    const own = new StreamError('Your session has expired. Sign in again to continue.', 401);
    expect(streamFailure(own, false)).toBe(own);
  });
});

describe('streamHttpError status branches (characterization)', () => {
  const M = STREAM_ERROR_MESSAGES;
  const cases: Array<[string, number, unknown, string, Record<string, string>?]> = [
    ['401 session expired', 401, { error: { message: 'Token bad' } }, M.sessionExpired],
    ['429 busy no header', 429, {}, 'PipesHub is busy right now. Please try again in a few seconds.'],
    ['503 busy with Retry-After', 503, {}, 'PipesHub is busy right now. Please try again in 7 seconds.', { 'Retry-After': '7' }],
    ['504 busy', 504, { message: 'upstream' }, 'PipesHub is busy right now. Please try again in a few seconds.'],
    ['400 readable server message', 400, { message: 'Attachment is too large.' }, 'Attachment is too large.'],
    ['409 readable server message', 409, { error: { code: 'X', message: 'Busy, try later.' } }, 'Busy, try later.'],
    ['403 technical text -> forbidden', 403, { detail: "KeyError: 'orgId'" }, M.forbidden],
    ['403 no body -> forbidden', 403, {}, M.forbidden],
    ['404 no body -> unavailable', 404, {}, M.unavailable],
    ['500 uncoded readable text is not shown', 500, { message: 'Something readable' }, M.unavailable],
    ['502 -> unavailable', 502, {}, M.unavailable],
  ];

  it.each(cases)('%s', async (_name, status, body, message, headers) => {
    const err = await streamHttpError(jsonResponse(status, body, headers));
    expect(err).toBeInstanceOf(StreamError);
    expect(err.message).toBe(message);
    expect(err.status).toBe(status);
  });

  it('streamFailure builds an error without a status', () => {
    expect(streamFailure(new TypeError('x'), false).status).toBeUndefined();
  });
});

describe('streamHttpError code and details', () => {
  it('carries code and details from a structured body on any branch', async () => {
    const body = { error: { code: 'CONVERSATION_BUSY', message: 'Busy', details: { x: 1 } } };
    for (const status of [401, 403, 409, 429, 500]) {
      const err = await streamHttpError(jsonResponse(status, body));
      expect(err.code).toBe('CONVERSATION_BUSY');
      expect(err.details).toEqual({ x: 1 });
    }
  });

  it('prefers top-level details', async () => {
    const err = await streamHttpError(jsonResponse(409, { details: { t: 1 }, error: { code: 'C', details: { n: 1 } } }));
    expect(err.details).toEqual({ t: 1 });
  });

  it('leaves code undefined for an HTML or string-error body', async () => {
    const html = await streamHttpError(new Response('<html></html>', { status: 502 }));
    expect(html.code).toBeUndefined();
    expect(html.details).toBeUndefined();
    const str = await streamHttpError(jsonResponse(400, { error: 'plain' }));
    expect(str.code).toBeUndefined();
    expect(str.message).toBe('plain');
  });
});

describe('E3: a refusal keeps the server\'s readable reason', () => {
  it('a 429 says the quota the server named, with its code and rule', async () => {
    const err = await streamHttpError(
      jsonResponse(
        429,
        { error: { code: 'HTTP_AGENT_HARNESS_QUOTA_EXCEEDED', reasonCode: 'daily_runs_user', message: 'You have used all 50 agent runs for today. Your quota resets at midnight UTC.' } },
        { 'Retry-After': '30' },
      ),
      CHAT_STREAM_ERROR_MESSAGES,
    );
    expect(err.message).toBe('You have used all 50 agent runs for today. Your quota resets at midnight UTC.');
    expect(err.serverText).toBe(true);
    expect(err.code).toBe('HTTP_AGENT_HARNESS_QUOTA_EXCEEDED');
    expect(err.reasonCode).toBe('daily_runs_user');
  });

  it('a 429 with no readable reason still asks to wait', async () => {
    const err = await streamHttpError(jsonResponse(429, { error: { message: "KeyError: 'quota'" } }, { 'Retry-After': '5' }));
    expect(err.message).toBe('PipesHub is busy right now. Please try again in 5 seconds.');
    expect(err.serverText).toBe(false);
  });

  it.each([
    [502, 'MCP_SERVER_UNREACHABLE', 'PipesHub could not reach the GitHub MCP server. Check that it is running.'],
    [503, 'SERVICE_UNAVAILABLE', 'This part of PipesHub is briefly unavailable. Please try again in a few seconds.'],
    [500, 'INTERNAL_ERROR', "Something went wrong while PipesHub tried to start this chat. Please try again."],
  ])('a coded %i keeps the words Node wrote for it', async (status, code, message) => {
    const err = await streamHttpError(jsonResponse(status, { error: { code, message } }), CHAT_STREAM_ERROR_MESSAGES);
    expect(err.message).toBe(message);
    expect(err.serverText).toBe(true);
  });

  it('an uncoded 5xx, or a coded one with technical text, keeps the fixed line', async () => {
    expect((await streamHttpError(jsonResponse(502, { message: 'upstream connect error' }), CHAT_STREAM_ERROR_MESSAGES)).message).toBe(
      CHAT_STREAM_ERROR_MESSAGES.unavailable,
    );
    expect(
      (await streamHttpError(jsonResponse(500, { error: { code: 'INTERNAL_ERROR', message: 'ECONNREFUSED 10.0.0.4:8000' } }), CHAT_STREAM_ERROR_MESSAGES)).message,
    ).toBe(CHAT_STREAM_ERROR_MESSAGES.unavailable);
  });

  it('a 403 whose instruction ends on a quoted word keeps its words', async () => {
    const message = "Choose a model other than 'default'";
    const err = await streamHttpError(jsonResponse(403, { error: { code: 'FORBIDDEN', message } }), CHAT_STREAM_ERROR_MESSAGES);
    expect(err.message).toBe(message);
    expect(err.serverText).toBe(true);
  });

  it('a 403 that says why keeps its words', async () => {
    const err = await streamHttpError(jsonResponse(403, { error: { code: 'FORBIDDEN', message: 'This agent is not shared with you.' } }), CHAT_STREAM_ERROR_MESSAGES);
    expect(err.message).toBe('This agent is not shared with you.');
  });
});

describe('E3: isReadableServerText', () => {
  it.each([
    'Error saving your message. Please try again.',
    'The model is undefined for this agent. Pick one in Agent Builder.',
    'Errors in your agent configuration must be fixed first.',
    'This WebSocket connection is not allowed for your workspace.',
    'Null values are not allowed in the prompt.',
    "Choose a model other than 'default'",
    '200 messages per day are allowed. Upgrade your plan to send more.',
  ])('keeps a sentence that merely contains a technical word: %s', (text) => {
    expect(isReadableServerText(text)).toBe(true);
  });

  it.each([
    "KeyError: 'orgId'",
    'TypeError: Cannot read properties of undefined (reading \'id\')',
    "Cannot read properties of null (reading 'x')",
    'agentId is not defined',
    'undefined',
    'Traceback (most recent call last): ...',
    'ValueError raised in handler',
    'connect ECONNREFUSED 127.0.0.1:8000',
    'socket hang up',
    'Request failed with status code 500',
    '[object Object]',
    '{"detail": "boom"}',
    "'NoneType' object has no attribute 'get'",
    '500 Internal Server Error',
    '404',
    '502: Bad Gateway',
    'HTTP/1.1 503 Service Unavailable',
    "'orgId'",
    '   ',
  ])('drops technical text: %s', (text) => {
    expect(isReadableServerText(text)).toBe(false);
  });
});

describe('E3 review: a 429 with a stock rate-limit sentence keeps the busy line', () => {
  it.each([
    'Too many requests. Please try again later.',
    'Too many requests. Try again in a minute.',
    'Rate limit exceeded',
    'Please try again later.',
  ])('reads "%s" with Retry-After as the busy line that names the seconds', async (message) => {
    const err = await streamHttpError(
      jsonResponse(429, { error: { code: 'TOO_MANY_REQUESTS', message, retryAfter: 12 } }, { 'Retry-After': '12' }),
      CHAT_STREAM_ERROR_MESSAGES,
    );
    expect(err.message).toBe('PipesHub is busy right now. Please try again in 12 seconds.');
    expect(err.serverText).toBe(false);
    expect(err.code).toBe('TOO_MANY_REQUESTS');
  });

  it('without Retry-After the stock sentence still reads as the busy line', async () => {
    const err = await streamHttpError(jsonResponse(429, { error: { message: 'Too many requests. Please try again later.' } }));
    expect(err.message).toBe('PipesHub is busy right now. Please try again in a few seconds.');
  });

  it('a 429 that names its quota keeps it, Retry-After or not', async () => {
    const quota = 'You have used all 200 chat messages for today. Your quota resets at midnight UTC.';
    const err = await streamHttpError(jsonResponse(429, { error: { code: 'QUOTA', message: quota } }, { 'Retry-After': '30' }));
    expect(err.message).toBe(quota);
    expect(err.serverText).toBe(true);
  });

  it('a 403 that says "Too many requests" is not a 429: its words stay', async () => {
    const err = await streamHttpError(jsonResponse(403, { error: { message: 'Too many requests from this IP address were blocked by your admin.' } }));
    expect(err.message).toBe('Too many requests from this IP address were blocked by your admin.');
  });
});

describe('E3 review: isReadableServerText drops echoed provider and library errors', () => {
  it.each([
    "Error code: 401 - {'error': {'message': 'Incorrect API key provided: sk-proj-abcdefgh1234.', 'type': 'invalid_request_error'}}",
    "{'detail': 'boom'}",
    'Incorrect API key provided: sk-proj-abcdefgh12345678. You can find your API key at platform.openai.com.',
    'Unexpected token < in JSON at position 0',
    'timeout of 30000ms exceeded',
    'E11000 duplicate key error collection: db.users index: email_1 dup key: { email: "a@b.c" }',
    'Cast to ObjectId failed for value "abc" (type string) at path "_id" for model "Conversation"',
    'Conversation 64b7f0c2a1e4d5f6a7b8c9d0 was not found',
    'Run 3f2c1a9e-8b7d-4c6e-9f0a-1b2c3d4e5f60 is already active',
    'Could not reach http://query-service:8000/api/v1/chat',
    'Could not reach http://localhost/api',
    'Forbidden',
    'Not Found',
  ])('drops: %s', (text) => {
    expect(isReadableServerText(text)).toBe(false);
  });

  it.each([
    'Scheduled runs need a database setup this server doesn\'t have. Ask your administrator to run MongoDB as a replica set.',
    'The knowledge service could not be reached. Wait a moment, then try again.',
    'You do not have access to this agent. Ask its owner at https://pipeshub.example.com to share it.',
    'Too many things are stopped at once. Remove a stop you no longer need, then try again.',
  ])('keeps: %s', (text) => {
    expect(isReadableServerText(text)).toBe(true);
  });
});

/** Runs `read` in `lng` and always switches back, since other cases read the tables in en-US. */
async function inLanguage<T>(lng: string, read: () => T | Promise<T>): Promise<T> {
  await i18n.changeLanguage(lng);
  try {
    return await read();
  } finally {
    await i18n.changeLanguage('en-US');
  }
}

describe('FE1b: the stream lines follow the selected language', () => {
  it('keeps the en-US words byte for byte', () => {
    expect({ ...STREAM_ERROR_MESSAGES }).toEqual({
      sessionExpired: 'Your session has expired. Sign in again to continue.',
      forbidden: "You don't have access to this. Ask a workspace admin if you need it.",
      offline: "Couldn't reach PipesHub. Check your internet connection, then try again.",
      interrupted: 'The connection to PipesHub dropped before this finished. Please try again.',
      unavailable: 'PipesHub is having trouble right now. Please try again in a minute.',
    });
    expect(CHAT_STREAM_ERROR_MESSAGES.interrupted).toBe(
      'The answer was interrupted before it finished. Click Regenerate or send your message again.',
    );
    expect(CHAT_STREAM_ERROR_MESSAGES.unavailable).toBe("PipesHub couldn't answer right now. Please try again in a minute.");
  });

  it('reads each line in the language selected at the time, not the one the module loaded in', async () => {
    const english = STREAM_ERROR_MESSAGES.unavailable;
    expect(await inLanguage('de-DE', () => STREAM_ERROR_MESSAGES.unavailable)).toBe(deDE.apiError.stream.unavailable);
    expect(STREAM_ERROR_MESSAGES.unavailable).toBe(english);
  });

  it.each([
    ['401', 401, {}, 'sessionExpired'],
    ['403 without words', 403, {}, 'forbidden'],
    ['403 with technical text', 403, { detail: "KeyError: 'orgId'" }, 'forbidden'],
    ['an unreadable 4xx', 404, {}, 'unavailable'],
    ['an uncoded 500', 500, { message: 'Internal server error' }, 'unavailable'],
  ] as const)('the generic table gives a German line for %s', async (_name, status, body, line) => {
    const err = await inLanguage('de-DE', () => streamHttpError(jsonResponse(status, body)));
    expect(err.message).toBe(deDE.apiError.stream[line]);
  });

  it('the generic table gives a German line for a proxy page that is not JSON', async () => {
    const html = new Response('<html>Bad gateway</html>', { status: 502, statusText: 'Bad Gateway' });
    const err = await inLanguage('de-DE', () => streamHttpError(html));
    expect(err.message).toBe(deDE.apiError.stream.unavailable);
  });

  it.each([
    ['401', 401, {}, 'sessionExpired'],
    ['403 without words', 403, {}, 'forbidden'],
    ['an unreadable 4xx', 400, { message: "KeyError: 'x'" }, 'chatUnavailable'],
    ['a 502', 502, {}, 'chatUnavailable'],
  ] as const)('the chat table gives a German line for %s', async (_name, status, body, line) => {
    const err = await inLanguage('de-DE', () => streamHttpError(jsonResponse(status, body), CHAT_STREAM_ERROR_MESSAGES));
    expect(err.message).toBe(deDE.apiError.stream[line]);
  });

  it('streamFailure says offline and interrupted in German, through both tables', async () => {
    const lines = await inLanguage('de-DE', () => [
      streamFailure(new TypeError('Failed to fetch'), false).message,
      streamFailure(new TypeError('Failed to fetch'), false, CHAT_STREAM_ERROR_MESSAGES).message,
      streamFailure(new TypeError('network error'), true).message,
      streamFailure(new TypeError('network error'), true, CHAT_STREAM_ERROR_MESSAGES).message,
    ]);
    expect(lines).toEqual([
      deDE.apiError.stream.offline,
      deDE.apiError.stream.offline,
      deDE.apiError.stream.interrupted,
      deDE.apiError.stream.chatInterrupted,
    ]);
  });

  it.each([
    ['cs-CZ', csCZ],
    ['zh-CN', zhCN],
  ] as const)('%s reads its own catalogue', async (lng, catalogue) => {
    const [session, chatUnavailable] = await inLanguage(lng, async () => [
      (await streamHttpError(jsonResponse(401, {}), CHAT_STREAM_ERROR_MESSAGES)).message,
      CHAT_STREAM_ERROR_MESSAGES.unavailable,
    ]);
    expect(session).toBe(catalogue.apiError.stream.sessionExpired);
    expect(chatUnavailable).toBe(catalogue.apiError.stream.chatUnavailable);
  });

  it('every other language has its own words for every line', () => {
    const english = (locales['en-US'] as typeof deDE).apiError.stream;
    for (const [lng, catalogue] of Object.entries(locales)) {
      const lines = (catalogue as typeof deDE).apiError.stream;
      for (const [key, text] of Object.entries(english)) {
        if (lng.startsWith('en-')) expect(lines[key as keyof typeof english], `${lng} ${key}`).toBe(text);
        else expect(lines[key as keyof typeof english], `${lng} ${key}`).not.toBe(text);
      }
    }
  });

  it('keeps the server words as they were, in any language', async () => {
    const own = await inLanguage('de-DE', () =>
      streamHttpError(jsonResponse(403, { error: { message: 'This agent is not shared with you.' } })),
    );
    expect(own.message).toBe('This agent is not shared with you.');
  });
});

describe('FE1b: a fixed line is told apart by kind, never by its words', () => {
  it.each([
    [401, 'sessionExpired', {}],
    [403, 'forbidden', {}],
    [404, 'unavailable', {}],
    [500, 'unavailable', { message: 'Internal server error' }],
  ] as const)('a %i with no readable words is kind %s, through both tables', async (status, kind, body) => {
    expect((await streamHttpError(jsonResponse(status, body))).kind).toBe(kind);
    expect((await streamHttpError(jsonResponse(status, body), CHAT_STREAM_ERROR_MESSAGES)).kind).toBe(kind);
  });

  it('the server words and the busy line carry no kind', async () => {
    const own = await streamHttpError(jsonResponse(403, { error: { message: 'This agent is not shared with you.' } }));
    expect(own.serverText).toBe(true);
    expect(own.kind).toBeUndefined();
    const busy = await streamHttpError(
      jsonResponse(429, { error: { code: 'RATE_LIMITED', reasonCode: 'active_runs_user' } }, { 'Retry-After': '3' }),
    );
    expect(busy.kind).toBeUndefined();
    expect(busy.reasonCode).toBe('active_runs_user');
    expect(busy.code).toBe('RATE_LIMITED');
  });

  it('a stream that failed in the browser carries no kind', () => {
    expect(streamFailure(new TypeError('Failed to fetch'), false).kind).toBeUndefined();
    expect(streamFailure(new TypeError('network error'), true, CHAT_STREAM_ERROR_MESSAGES).kind).toBeUndefined();
  });

  it('sessionExpiredError has no status, since no request went out, and reads the language of the moment', async () => {
    const err = await inLanguage('de-DE', () => sessionExpiredError());
    expect(err).toBeInstanceOf(StreamError);
    expect(err.kind).toBe('sessionExpired');
    expect(err.status).toBeUndefined();
    expect(err.serverText).toBe(false);
    expect(err.message).toBe(deDE.apiError.stream.sessionExpired);
  });
});
