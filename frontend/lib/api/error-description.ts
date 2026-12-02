import { i18n } from '@/lib/i18n';
import { ErrorType, getUserFacingErrorMessage, isProcessedError } from './api-error';

/**
 * Server messages often arrive as lower-case fragments ("admin access required").
 * Capitalise them and end them with a full stop, unless they already end in
 * sentence punctuation, an ellipsis, a closing bracket or a closing quote.
 */
export function asSentence(text: string): string {
  const sentence = text.charAt(0).toUpperCase() + text.slice(1);
  return /[.!?…)"'”’»。！？।]$/.test(sentence) ? sentence : `${sentence}.`;
}

/**
 * The line under a failure's title: the server's reason when it was written for
 * a reader (else `fallback`), then the reference an admin can find it by.
 * Empty when there is neither a readable reason nor a fallback.
 */
export function describeFailure(error: unknown, fallback = ''): string {
  const reason = getUserFacingErrorMessage(error, fallback);
  if (!reason) return '';
  const base = asSentence(reason);
  const requestId = isProcessedError(error) ? error.requestId : undefined;
  return requestId ? i18n.t('errorToast.withReference', { message: base, requestId }) : base;
}

// Errors the API client has already put in a toast, and which toast. A WeakMap
// keeps the error object as it is (no extra field shows up when it is spread,
// logged or compared) and lets it be collected with the error.
const toastedErrors = new WeakMap<object, string>();

export function markErrorToasted(error: object, toastId: string): void {
  toastedErrors.set(error, toastId);
}

/** The toast the API client showed for this error, if it showed one. */
export function errorToastIdOf(error: unknown): string | undefined {
  return typeof error === 'object' && error !== null ? toastedErrors.get(error) : undefined;
}

// The API client's latest error toast and when it was raised. Kept here, not in
// the toast store, so `error-toast.ts` needs nothing new from the store (tests
// mock the store with only the calls they use).
let lastApiErrorToast: { id: string; at: number } | null = null;

/**
 * `showErrorToast` raised (or re-raised) this toast for a failed call.
 *
 * The failed call's rejection reaches the code that awaited it in the same task
 * (promise callbacks only), so the mark lasts until that task ends: a bare error
 * toast raised by that code's `catch` folds into this one, but one raised later
 * by anything else (a request that failed in the background, a check that fails
 * with no request) does not take this failure's reason.
 */
export function markApiErrorToast(id: string): void {
  const mark = { id, at: Date.now() };
  lastApiErrorToast = mark;
  setTimeout(() => {
    if (lastApiErrorToast === mark) lastApiErrorToast = null;
  }, 0);
}

/** The API client's error toast if it is still being handled and was raised within the last `ms`. */
export function recentApiErrorToast(ms: number): string | null {
  return lastApiErrorToast && Date.now() - lastApiErrorToast.at <= ms ? lastApiErrorToast.id : null;
}

export function forgetApiErrorToast(): void {
  lastApiErrorToast = null;
}

/** A failure nobody should be told about: the app cancelled the request, or sign-in takes over. */
export function isUntoldFailure(error: unknown): boolean {
  return (
    isProcessedError(error) &&
    (error.type === ErrorType.REQUEST_CANCELLED || error.type === ErrorType.AUTHENTICATION_ERROR)
  );
}
