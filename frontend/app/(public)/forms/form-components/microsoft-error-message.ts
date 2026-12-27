import { getUserFacingErrorMessage, withoutIds } from '@/lib/api/api-error';

/** Microsoft appends these to every error_description; none of it is for the person signing in. */
const DIAGNOSTIC_TAIL = /\s*(Trace ID|Correlation ID|Timestamp)\s*:[\s\S]*$/i;
/** The `AADSTS50011: ` code in front of the sentence. */
const AADSTS_PREFIX = /^\s*AADSTS\d+\s*:\s*/i;
/** What a failed fetch says in each browser: the connection, not Microsoft, failed. */
const FETCH_FAILURE = /failed to fetch|networkerror|load failed|network request failed/i;
const MAX_REASON_CHARS = 200;

function rawText(error: unknown): string {
  if (typeof error === 'string') return error;
  const message = (error as { message?: unknown } | null | undefined)?.message;
  return typeof message === 'string' ? message : '';
}

/**
 * The readable part of a Microsoft sign-in failure: the first sentence of its
 * description without the AADSTS code and the Trace / Correlation / Timestamp
 * lines. Empty when nothing readable is left (a failed fetch, ids, a bare code).
 */
export function microsoftErrorReason(error: unknown): string {
  const text = rawText(error).replace(DIAGNOSTIC_TAIL, '').replace(AADSTS_PREFIX, '').trim();
  if (!text || FETCH_FAILURE.test(text)) return '';
  // A bare OAuth code such as `invalid_grant` is not a sentence.
  if (/^[a-z0-9_]+$/i.test(text)) return '';
  const firstSentence = (text.split(/(?<=[.!?])\s+|\r?\n/)[0] ?? '').trim();
  if (!firstSentence || firstSentence.length > MAX_REASON_CHARS) return '';
  // An id in Microsoft's sentence names an app or tenant registration (a
  // configuration problem for an admin, not the person signing in). The shared
  // filter would only mask it and keep the rest, so the sentence goes whole.
  if (withoutIds(firstSentence) !== firstSentence) return '';
  // The shared filter drops exception names, paths, URLs to internal hosts and the like.
  return getUserFacingErrorMessage({ message: firstSentence }, '');
}

/**
 * The line to show when Microsoft sign-in fails: the translated failure line,
 * followed by Microsoft's own reason when it reads as a sentence.
 */
export function microsoftSignInErrorMessage(error: unknown, failedLine: string): string {
  const reason = microsoftErrorReason(error);
  return reason ? `${failedLine} ${reason}` : failedLine;
}
