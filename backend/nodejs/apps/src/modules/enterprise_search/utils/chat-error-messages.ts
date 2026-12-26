import { DomainHttpError } from '../../../libs/errors/domain-http.error';
import { SERVICE_UNAVAILABLE_MESSAGE } from '../../../libs/errors/backend-error';
import { HttpError } from '../../../libs/errors/http.errors';
import { isReaderWritten } from '../../../libs/errors/reader-friendly';

/**
 * What a person reads in the chat when an answer fails. These are also saved
 * into the conversation, so they must never carry raw error text; the cause
 * belongs in the logs.
 */
export const CHAT_ERROR_MESSAGES = {
  interrupted:
    'The answer was interrupted before it finished. Click Regenerate or send your message again.',
  saveFailed:
    "The answer couldn't be saved to this conversation. Click Regenerate or send your message again.",
  savedNotShown:
    "The answer was saved, but it couldn't be shown right away. If it doesn't appear, reload the page.",
  // A refused or unresolvable connection, including the database refusing the save. The service never answered.
  unavailable:
    "A PipesHub service this answer needs couldn't be reached; it may be restarting. Try again in a minute, and if it keeps failing, tell whoever runs this server.",
  // A 502 or 503, including a busy model. The service answered, so this does not say it couldn't be reached.
  brieflyUnavailable:
    'A PipesHub service this answer needs is briefly unavailable. Try again in a minute, and if it keeps failing, tell whoever runs this server.',
  failed:
    'Something went wrong while answering. Please send your message again, and if it keeps happening, contact your workspace admin.',
  timedOut:
    'The answer took too long and was stopped. Click Regenerate or send your message again.',
} as const;

// The service answering the chat can't be reached at all.
const UNREACHABLE_CODES = new Set([
  'ECONNREFUSED',
  'ENOTFOUND',
  'EAI_AGAIN',
  'UND_ERR_CONNECT_TIMEOUT',
]);
// The connection broke or stalled part-way through an answer.
const INTERRUPTED_CODES = new Set([
  'ECONNRESET',
  'EPIPE',
  'ETIMEDOUT',
  'ECONNABORTED',
  'UND_ERR_SOCKET',
  'UND_ERR_BODY_TIMEOUT',
  'UND_ERR_HEADERS_TIMEOUT',
  'UND_ERR_ABORTED',
  'ERR_STREAM_PREMATURE_CLOSE',
]);
const INTERRUPTED_TEXT =
  /\b(terminated|socket hang up|premature close|other side closed|aborted|timed? ?out|econnreset|etimedout|epipe)\b/i;

interface ErrorLike {
  message?: unknown;
  code?: unknown;
  cause?: { code?: unknown } | null;
}

const errorCodes = (error: ErrorLike): string[] =>
  [error.code, error.cause?.code].filter(
    (code): code is string => typeof code === 'string',
  );

/**
 * True when this failure, or a cause it kept, is a connection that broke or
 * stalled after it could have been opened.
 */
const interruptedFailure = (error: unknown, depth = 0): boolean => {
  if (depth > 4 || error === null || typeof error !== 'object') return false;
  const err = error as ErrorLike & { cause?: unknown };
  const codes = errorCodes(err);
  if (codes.some((code) => UNREACHABLE_CODES.has(code))) return false;
  if (codes.some((code) => INTERRUPTED_CODES.has(code))) return true;
  const message = typeof err.message === 'string' ? err.message : '';
  // The shared 503 text is not itself an interruption; the cause says which it was.
  if (
    message !== SERVICE_UNAVAILABLE_MESSAGE &&
    INTERRUPTED_TEXT.test(message)
  ) {
    return true;
  }
  return interruptedFailure(err.cause, depth + 1);
};

/**
 * True when the failure is a refused or unresolvable connection. A mapped
 * unanswered call is a 503 whose cause still carries the network code, so the
 * cause is checked before the shared message is accepted. That message is
 * also attached when the connection broke after it opened.
 */
const unreachableFailure = (error: unknown, depth = 0): boolean => {
  if (depth > 4 || error === null || typeof error !== 'object') return false;
  const err = error as ErrorLike & { cause?: unknown };
  if (err.message === SERVICE_UNAVAILABLE_MESSAGE) {
    return !interruptedFailure(err.cause);
  }
  const codes = errorCodes(err);
  if (codes.some((code) => UNREACHABLE_CODES.has(code))) return true;
  if (codes.some((code) => INTERRUPTED_CODES.has(code))) return false;
  const message = typeof err.message === 'string' ? err.message : '';
  if (INTERRUPTED_TEXT.test(message)) return false;
  if (message === 'fetch failed') return true;
  return unreachableFailure(err.cause, depth + 1);
};

/**
 * Turns whatever made a chat answer fail into a message fit for the user.
 * A deliberate 4xx from our own API (bad input, no access, no model set up)
 * already speaks to the user and is kept; everything else maps to a fixed
 * message with a next step.
 */
export const userFacingChatError = (error: unknown): string => {
  if (error instanceof HttpError) {
    // startAIStream maps a broken connection to the shared 503. The cause still
    // names the drop, so this stays the interruption message.
    if (
      error.message === SERVICE_UNAVAILABLE_MESSAGE &&
      interruptedFailure((error as Error & { cause?: unknown }).cause)
    ) {
      return CHAT_ERROR_MESSAGES.interrupted;
    }
    if (unreachableFailure(error)) return CHAT_ERROR_MESSAGES.unavailable;
    return userFacingStatusError(error.statusCode, error.message);
  }
  // A domain error's text is written for the client; a 5xx one still reads as a plain failure.
  if (error instanceof DomainHttpError) {
    return error.statusCode < 500 ? error.message : CHAT_ERROR_MESSAGES.failed;
  }
  if (error !== null && typeof error === 'object') {
    const err = error as ErrorLike;
    const codes = errorCodes(err);
    if (codes.some((code) => UNREACHABLE_CODES.has(code))) {
      return CHAT_ERROR_MESSAGES.unavailable;
    }
    const message = typeof err.message === 'string' ? err.message : '';
    if (
      codes.some((code) => INTERRUPTED_CODES.has(code)) ||
      INTERRUPTED_TEXT.test(message)
    ) {
      return CHAT_ERROR_MESSAGES.interrupted;
    }
    // Node's fetch reports an unreachable host as a bare "fetch failed".
    if (message === 'fetch failed') {
      return CHAT_ERROR_MESSAGES.unavailable;
    }
  }
  return CHAT_ERROR_MESSAGES.failed;
};

/** Same rule for a failed response we only have a status and message for. */
export const userFacingStatusError = (
  statusCode: number | undefined,
  message?: string,
): string => {
  const trimmed = message?.trim() ?? '';
  if (statusCode !== undefined && statusCode < 500 && trimmed !== '') {
    return trimmed;
  }
  // A 504 is a timeout, including a model that ran out of time. Keep that apart from a refused connection.
  if (statusCode === 504) {
    return CHAT_ERROR_MESSAGES.timedOut;
  }
  // A 503 worded for the reader ("a lot of questions right now") says more than the general sentence.
  if (statusCode === 503 && isReaderWritten(trimmed)) return trimmed;
  if (statusCode === 502 || statusCode === 503) {
    return CHAT_ERROR_MESSAGES.brieflyUnavailable;
  }
  return CHAT_ERROR_MESSAGES.failed;
};

/**
 * The message a failed AI-service response carries in its body. Python's error
 * classifier writes `detail` / `message` for users; the HTTP status text
 * ("Bad Request") never reaches them.
 */
const aiResponseBodyMessage = (data: unknown): string | undefined => {
  if (data === null || typeof data !== 'object') return undefined;
  const body = data as Record<string, unknown>;
  for (const key of ['detail', 'message', 'reason', 'error']) {
    const value = body[key];
    if (typeof value === 'string' && value.trim() !== '') return value;
    if (value !== null && typeof value === 'object') {
      const nested = (value as Record<string, unknown>).message;
      if (typeof nested === 'string' && nested.trim() !== '') return nested;
    }
  }
  return undefined;
};

/** User-facing reason for an AI-service response that wasn't a usable 200. */
export const userFacingAIResponseError = (
  response: { statusCode?: number; data?: unknown } | null | undefined,
): string => {
  if (response?.statusCode === 200) return CHAT_ERROR_MESSAGES.failed;
  return userFacingStatusError(
    response?.statusCode,
    aiResponseBodyMessage(response?.data),
  );
};

/** The code beside `savedNotShown`: the turn stands, and the web app reads the chat again. */
export const ANSWER_SAVED = 'answer_saved';
