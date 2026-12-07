import { DomainHttpError } from '../../../libs/errors/domain-http.error';
import { HttpError } from '../../../libs/errors/http.errors';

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
  unavailable:
    "PipesHub couldn't answer right now. Please try again in a minute.",
  failed:
    'Something went wrong while answering. Please send your message again, and if it keeps happening, contact your workspace admin.',
  timedOut:
    'The answer took too long and was stopped. Click Regenerate or send your message again.',
} as const;

// The service answering the chat can't be reached at all.
const UNREACHABLE_CODES = new Set(['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN']);
// The connection broke or stalled part-way through an answer.
const INTERRUPTED_CODES = new Set([
  'ECONNRESET',
  'EPIPE',
  'ETIMEDOUT',
  'ECONNABORTED',
  'UND_ERR_SOCKET',
  'UND_ERR_BODY_TIMEOUT',
  'UND_ERR_ABORTED',
  'ERR_STREAM_PREMATURE_CLOSE',
]);
// No reply began within the time allowed: the answer was too slow, nothing was cut off.
const TIMED_OUT_CODES = new Set(['UND_ERR_HEADERS_TIMEOUT']);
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

/** Whether the answering service sent no reply before the caller stopped waiting for one. */
export const isReplyTimeout = (error: unknown): boolean =>
  error !== null &&
  typeof error === 'object' &&
  errorCodes(error).some((code) => TIMED_OUT_CODES.has(code));

/**
 * Turns whatever made a chat answer fail into a message fit for the user.
 * A deliberate 4xx from our own API (bad input, no access, no model set up)
 * already speaks to the user and is kept; everything else maps to a fixed
 * message with a next step.
 */
export const userFacingChatError = (error: unknown): string => {
  if (error instanceof HttpError) {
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
    if (isReplyTimeout(error)) {
      return CHAT_ERROR_MESSAGES.timedOut;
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
  if (statusCode === 504) {
    return CHAT_ERROR_MESSAGES.timedOut;
  }
  if (statusCode !== undefined && [502, 503].includes(statusCode)) {
    return CHAT_ERROR_MESSAGES.unavailable;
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
