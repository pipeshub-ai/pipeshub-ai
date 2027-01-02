'use client';

import { i18n } from '@/lib/i18n';
import { busyMessage, extractApiErrorCode, extractApiErrorDetails, extractApiErrorMessage } from './api-error';

/**
 * What a person reads when a streamed request (chat, agent chat) fails. The
 * error's message becomes the assistant's reply, so it must never be a status
 * line or a browser network error. Each line is translated when it is read, so
 * never spread or copy a table into a constant: that freezes one language.
 */
export const STREAM_ERROR_MESSAGES = {
  get sessionExpired() { return i18n.t('apiError.stream.sessionExpired'); },
  get forbidden() { return i18n.t('apiError.stream.forbidden'); },
  get offline() { return i18n.t('apiError.stream.offline'); },
  get interrupted() { return i18n.t('apiError.stream.interrupted'); },
  get unavailable() { return i18n.t('apiError.stream.unavailable'); },
};

/** Which fixed line a message is, so code tells them apart without reading display text. */
export type StreamErrorKind = keyof typeof STREAM_ERROR_MESSAGES;
type StreamErrorMessages = Readonly<Record<StreamErrorKind, string>>;

/** Chat shows the error as the assistant's reply, so it speaks about the answer. */
export const CHAT_STREAM_ERROR_MESSAGES: StreamErrorMessages = {
  get sessionExpired() { return STREAM_ERROR_MESSAGES.sessionExpired; },
  get forbidden() { return STREAM_ERROR_MESSAGES.forbidden; },
  get offline() { return STREAM_ERROR_MESSAGES.offline; },
  get interrupted() { return i18n.t('apiError.stream.chatInterrupted'); },
  get unavailable() { return i18n.t('apiError.stream.chatUnavailable'); },
};

/** An error whose message was written for the user, so it can be shown as-is. */
export class StreamError extends Error {
  readonly status?: number;
  /** The server's machine code for a refused request (`error.code`), when it sent one. */
  readonly code?: string;
  /** Which rule refused it, when the code covers several (`error.reasonCode`, e.g. `active_runs_user`). */
  readonly reasonCode?: string;
  readonly details?: Record<string, unknown>;
  /** The message is the server's own words, not one of the lines above. */
  readonly serverText: boolean;
  /** Which fixed line the message is: set only on `streamHttpError`'s fixed lines and on `sessionExpiredError()`. */
  readonly kind?: StreamErrorKind;
  /** The parsed JSON body of a refusal, for a caller that reads its own codes and details from it. */
  readonly body?: unknown;

  constructor(
    message: string,
    status?: number,
    code?: string,
    extra: {
      reasonCode?: string;
      details?: Record<string, unknown>;
      serverText?: boolean;
      kind?: StreamErrorKind;
      body?: unknown;
    } = {},
  ) {
    super(message);
    this.name = 'StreamError';
    this.status = status;
    if (code !== undefined) this.code = code;
    if (extra.reasonCode !== undefined) this.reasonCode = extra.reasonCode;
    this.details = extra.details;
    this.serverText = extra.serverText ?? false;
    if (extra.kind !== undefined) this.kind = extra.kind;
    if (extra.body !== undefined && extra.body !== null) this.body = extra.body;
  }
}

/** The session ended before a stream could start. No request went out, so there is no HTTP status. */
export function sessionExpiredError(): StreamError {
  return new StreamError(STREAM_ERROR_MESSAGES.sessionExpired, undefined, undefined, { kind: 'sessionExpired' });
}

function reasonCodeOf(body: unknown): string | undefined {
  const reason = (body as { error?: { reasonCode?: unknown } } | null)?.error?.reasonCode;
  return typeof reason === 'string' && reason.length > 0 ? reason : undefined;
}

/** The server stopped sending bytes, heartbeats included, for longer than the caller allows. */
export class StreamIdleError extends StreamError {
  constructor(message: string) {
    super(message);
    this.name = 'StreamIdleError';
  }
}

/**
 * The connection ended before the answer did. Nothing says the answer failed: the server goes on with a run whose
 * reader is gone. `started` is false when not even the response came, so the request may never have arrived; `unsent`
 * when the browser had no connection as it went, so it certainly didn't.
 */
export class StreamDroppedError extends StreamError {
  constructor(message: string, readonly started: boolean, readonly unsent = false) {
    super(message);
  }
}

// Server text that is a raw error rather than a sentence for the user: an exception's class name (`KeyError`,
// `TypeError: …`), a stack or traceback, a JS failure about `undefined`/`null`, a socket or axios status line, raw
// JSON, an HTTP status line (`500`, `404 Not Found`, `HTTP/1.1 502 Bad Gateway`), or a quoted key on its own (`'orgId'`,
// what Python's KeyError says). A sentence that merely contains a
// word such as "error" or "undefined" ("Error saving your settings", "The model is undefined for this agent") is
// written for a person and stays.
const TECHNICAL_TEXT: readonly RegExp[] = [
  /traceback|\bat \S+ \(|\bNoneType\b|\[object Object\]/i,
  /\b[A-Z][A-Za-z0-9]*(?:Error|Exception)\b/,
  /\b(?:cannot|can't) read propert(?:y|ies) of (?:undefined|null)\b|\bis not (?:a function|defined)\b|^\s*(?:undefined|null)\s*$/i,
  /\bE(?:CONN\w+|TIMEDOUT|NOTFOUND|PIPE|AI_AGAIN)\b|socket hang up|status code \d{3}/i,
  // A sentence may open with a number or end on a quoted word ("200 messages per day are allowed.", "Choose a model
  // other than 'default'"); only a status line or a lone key is technical.
  /^\s*(?:HTTP\/\d(?:\.\d)?\s+)?\d{3}(?:\s*(?:[:-]|$)|\s+(?:bad request|unauthorized|forbidden|not found|method not allowed|conflict|unprocessable entity|too many requests|internal server error|bad gateway|service unavailable|gateway timeout)\b)/i,
  /\{\s*"|^\s*'\w+'\s*$/,
  // A provider's or a library's error echoed whole: a Python dict (`Error code: 401 - {'error': …}`), a JSON parse
  // failure, an axios timeout, a Mongo/Mongoose failure, or a pasted API key.
  /\{\s*'\w+'\s*:|\bError code: \d{3}\b|\bUnexpected token\b|\bJSON at position \d+|\btimeout of \d+ms exceeded\b/i,
  /\bE11000\b|\bCast to \w+ failed\b|\bsk-[A-Za-z0-9_-]{8,}/,
  // A Mongo ObjectId or a UUID (as `api-error.ts` drops them), or an internal host with its port. Store names are not
  // here: the harness's own words name MongoDB ("Ask your administrator to run MongoDB as a replica set").
  /\b[0-9a-f]{24}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/i,
  /https?:\/\/(?:localhost|127\.|10\.|192\.168\.|[\w-]+:\d{2,5}\b)/i,
  // A bare HTTP reason phrase says nothing the app's own line does not.
  /^(?:bad request|unauthorized|forbidden|not found|method not allowed|conflict|unprocessable entity|too many requests|internal server error|bad gateway|service unavailable|gateway timeout)\.?$/i,
];

// A 429's stock sentence from a rate limiter ("Too many requests. Please try again later."): it names no rule, so the
// app's busy line, which can name Retry-After's seconds, says more.
const GENERIC_RATE_LIMIT =
  /^(?:too many requests|rate[- ]limit(?:ed| exceeded| reached)?|you(?:'re| are) (?:being )?rate[- ]limited)\b|^please try again later\.?$/i;

/** Whether server text reads as a sentence for a person, not a raw error. */
export function isReadableServerText(text: string): boolean {
  const trimmed = text.trim();
  return trimmed.length > 0 && !TECHNICAL_TEXT.some((pattern) => pattern.test(trimmed));
}

/** The server's message in an error body when it is written for a person; null when it has none or it is technical. */
export function readableServerMessage(body: unknown): string | null {
  const message = extractApiErrorMessage(body);
  return message && isReadableServerText(message) ? message : null;
}

function retryAfterSeconds(response: Response): number | undefined {
  const seconds = Number(response.headers.get('retry-after'));
  return Number.isInteger(seconds) && seconds > 0 && seconds <= 120 ? seconds : undefined;
}

/**
 * Builds the error for a stream request the server refused before streaming began. A clear message from the server
 * is kept for a 4xx, a 429 (a quota names its rule) and a 5xx the server coded (Node writes every 5xx's words
 * itself; a coded 502 names what was unreachable). A 429's stock "Too many requests" reads as the app's busy line.
 * Otherwise the status picks a fixed message with a next step.
 */
export async function streamHttpError(
  response: Response,
  messages: StreamErrorMessages = STREAM_ERROR_MESSAGES,
): Promise<StreamError> {
  let body: unknown = null;
  try {
    body = await response.clone().json();
  } catch {
    // Not JSON (a proxy's HTML page, an empty body): fall back on the status.
  }
  const { status } = response;
  const code = extractApiErrorCode(body);
  const details = extractApiErrorDetails(body);
  const reasonCode = reasonCodeOf(body);
  const fail = (kind: StreamErrorKind) => new StreamError(messages[kind], status, code, { details, reasonCode, kind, body });
  if (status === 401) return fail('sessionExpired');
  const keepsServerText = (status >= 400 && status < 500) || (status >= 500 && code !== undefined);
  const readable = keepsServerText ? readableServerMessage(body) : null;
  const serverMessage = status === 429 && readable && GENERIC_RATE_LIMIT.test(readable) ? null : readable;
  if (serverMessage) return new StreamError(serverMessage, status, code, { details, reasonCode, serverText: true, body });
  if (status === 429 || status === 503 || status === 504) {
    return new StreamError(busyMessage(retryAfterSeconds(response)), status, code, { details, reasonCode, body });
  }
  if (status === 403) return fail('forbidden');
  return fail('unavailable');
}

/**
 * The message for a stream that failed in the browser: the request never
 * reached PipesHub, or the connection dropped part-way through an answer.
 * Errors this module already built pass through unchanged.
 */
export function streamFailure(
  error: unknown,
  responseStarted: boolean,
  messages: StreamErrorMessages = STREAM_ERROR_MESSAGES,
  offline = false,
): StreamError {
  if (error instanceof StreamError) return error;
  return new StreamDroppedError(responseStarted ? messages.interrupted : messages.offline, responseStarted, offline && !responseStarted);
}
