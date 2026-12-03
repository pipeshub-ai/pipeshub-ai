import { getUserFacingErrorMessage } from './api-error';
import { apiErrorBody } from './caught-api-error';

/** Error body returned by userAccount APIs (e.g. POST /userAccount/authenticate). */
export interface UserAccountApiErrorBody {
  error?: {
    code?: string;
    message?: string;
  };
  message?: string;
}

const BLOCKED_UNTIL_MARKER = /\s*\[blockedUntil:[^\]]+\]/g;

function bodyMessages(err: unknown): string[] {
  const data = apiErrorBody(err) as UserAccountApiErrorBody | null | undefined;
  if (!data || typeof data !== 'object') return [];
  const nested = typeof data.error?.message === 'string' ? data.error.message.trim() : '';
  const flat = typeof data.message === 'string' ? data.message.trim() : '';
  return [nested, flat].filter(Boolean);
}

/**
 * Message from the API JSON body only (no axios / generic fallback). Cooldown marker stripped.
 * Reads the AxiosError `publicAuthClient` throws and the `ProcessedError` `apiClient` throws alike.
 */
export function getUserAccountApiResponseMessage(err: unknown): string | undefined {
  const raw = bodyMessages(err)[0];
  if (!raw) return undefined;
  return raw.replace(BLOCKED_UNTIL_MARKER, '').trim() || undefined;
}

/**
 * The server's own reason from the response body, when it reads as a sentence;
 * undefined for a network failure, a timeout, a body without one or technical text,
 * so the caller can say it in the reader's language instead.
 */
export function getUserAccountServerReason(err: unknown): string | undefined {
  const fromBody = getUserAccountApiResponseMessage(err);
  return fromBody ? getUserFacingErrorMessage({ message: fromBody }, '') || undefined : undefined;
}

/**
 * The message to show for a failed userAccount call: the server's words when
 * they read as a sentence, a plain sentence for a network failure or timeout,
 * else `fallback`. Never axios's "Request failed with status code 500".
 */
export function getUserAccountApiErrorMessage(
  err: unknown,
  fallback = 'Something went wrong. Please try again.',
): string {
  return getUserFacingErrorMessage(err, fallback).replace(BLOCKED_UNTIL_MARKER, '').trim() || fallback;
}

/** ISO-8601 unblock time from embedded `[blockedUntil:...]` in the API error message. */
export function getUserAccountBlockedUntil(err: unknown): string | undefined {
  const loose = (err as { message?: unknown } | null | undefined)?.message;
  const candidates = [...bodyMessages(err), ...(typeof loose === 'string' ? [loose] : [])];
  for (const raw of candidates) {
    const v = raw.match(/\[blockedUntil:([^\]]+)\]/)?.[1]?.trim();
    if (v) return v;
  }
  return undefined;
}

/** The unblock time in the reader's locale, or undefined when absent or not a date. */
export function formatBlockedUntil(blockedUntilIso?: string): string | undefined {
  if (!blockedUntilIso) return undefined;
  const date = new Date(blockedUntilIso);
  if (Number.isNaN(date.getTime())) return undefined;
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(date);
}
