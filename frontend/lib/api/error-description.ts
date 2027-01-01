import { isAxiosError } from 'axios';
import { onSessionEnd } from './session-cache';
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
 * a reader (else `fallback`, as for any error the app raised itself), then the reference an admin can find it by.
 * Empty when there is neither a readable reason nor a fallback.
 */
export function describeFailure(error: unknown, fallback = ''): string {
  // Only a server's answer carries words written for the reader; a local
  // `Error`'s message is the app's own wording, so the caller's fallback shows.
  const fromServer = isProcessedError(error) || isAxiosError(error);
  const reason = fromServer ? getUserFacingErrorMessage(error, fallback) : fallback;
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

// What each notice on show is about, so that a request succeeding ends only the notice about that same request.
// Kept here: the store is not imported.

/** One failed send. `key` says which request it was; without one, no success ends its notice. */
export interface Failure {
  key?: string;
  at: number;
  /** False once the session it was sent in has ended. */
  current: () => boolean;
}

let clock = 0;
/** Orders sends and failures: a success answers a failure only if it was sent after it. */
export const nextMoment = (): number => (clock += 1);

const failures = new WeakMap<object, Failure>();

// When the last success of each request that has failed was sent (0: none yet), so that a failure told only later, with
// the others of a batch, is known to be over. Bounded: a request dropped from it is told as still failing.
const lastSuccessOfFailed = new Map<string, number>();
const REQUESTS_KEPT = 200;

export function markFailedRequest(error: unknown, key: string | undefined, current: () => boolean): void {
  if (typeof error !== 'object' || error === null) return;
  failures.set(error, { key, at: nextMoment(), current });
  if (!key) return;
  const answeredAt = lastSuccessOfFailed.get(key) ?? 0;
  lastSuccessOfFailed.delete(key);
  lastSuccessOfFailed.set(key, answeredAt);
  if (lastSuccessOfFailed.size > REQUESTS_KEPT) lastSuccessOfFailed.delete(lastSuccessOfFailed.keys().next().value!);
}

/** Whether the same request, sent again after this failure, has succeeded. */
export function hasSucceededSince(error: unknown): boolean {
  const failure = typeof error === 'object' && error !== null ? failures.get(error) : undefined;
  return !!failure?.key && failure.current() && (lastSuccessOfFailed.get(failure.key) ?? 0) > failure.at;
}

function failureOf(error: unknown): Failure {
  const unknownRequest: Failure = { at: nextMoment(), current: () => true };
  if (typeof error !== 'object' || error === null) return unknownRequest;
  const known = failures.get(error) ?? unknownRequest;
  failures.set(error, known);
  return known;
}

const NOTICES_KEPT = 50;
const FAILURES_KEPT_PER_NOTICE = 20;

interface Notice {
  failures: Set<Failure>;
  /** No success ends it: it is about more, or about an earlier session, than what is kept here. */
  stays: boolean;
  end: (id: string) => void;
}
const noticeFailures = new Map<string, Notice>();
/** The newest failed call each notice on show is about, for a listener that reports what was shown. */
const noticeErrors = new Map<string, unknown>();

/** The error behind a notice that is still on show, if it was raised for one. */
export function errorOfNotice(id: string): unknown {
  return noticeErrors.get(id);
}

function keepOpen(notice: Notice): void {
  notice.stays = true;
  notice.failures.clear();
}

export function noteFailureNotice(id: string, error: unknown, end: (id: string) => void): void {
  noticeErrors.set(id, error);
  noteFailure(id, failureOf(error), end);
}

/** As `noteFailureNotice`, for a failure `takeFailure` has taken off another notice. */
export function noteFailure(id: string, failure: Failure, end: (id: string) => void): void {
  const notice = noticeFailures.get(id) ?? { failures: new Set<Failure>(), stays: false, end };
  noticeFailures.set(id, notice);
  if (!notice.stays) {
    for (const older of notice.failures) {
      // One from an ended session is kept: a success in this one does not answer it.
      const replaces = failure.key === older.key && older.at < failure.at && older.current();
      if (failure.key && replaces) notice.failures.delete(older);
    }
    notice.failures.add(failure);
    if (notice.failures.size > FAILURES_KEPT_PER_NOTICE) keepOpen(notice);
  }
  // Past the bound the oldest notices are known by id alone, until the store says they ended: forgotten altogether, one
  // renewed later would seem to be about its newest failure only.
  const followed = [...noticeFailures.values()].filter((n) => !n.stays);
  followed.slice(0, Math.max(0, followed.length - NOTICES_KEPT)).forEach(keepOpen);
}

/** The notice is gone, however it ended. */
export function forgetFailureNotice(id: string): void {
  noticeFailures.delete(id);
  noticeErrors.delete(id);
}

export function forgetFailureNotices(): void {
  noticeFailures.clear();
  noticeErrors.clear();
}

// A notice can outlast a sign-out; nothing of the requests it was about does, and no later success answers it.
onSessionEnd(() => {
  noticeFailures.forEach(keepOpen);
  noticeErrors.clear();
  lastSuccessOfFailed.clear();
});

/** What is kept about the notices on show, for tests. */
export const keptAboutNotices = (): string =>
  JSON.stringify([...noticeFailures].map(([id, notice]) => [id, [...notice.failures]]));

/** Takes the matching failures off a notice, which ends when it is about nothing else, and returns them. */
function takeOff(id: string, matches: (failure: Failure) => boolean): Failure[] {
  const notice = noticeFailures.get(id);
  if (!notice) return [];
  const taken = [...notice.failures].filter(matches);
  taken.forEach((failure) => notice.failures.delete(failure));
  if (taken.length > 0 && notice.failures.size === 0) {
    noticeFailures.delete(id);
    notice.end(id);
  }
  return taken;
}

/** The request `key`, sent at `sentAt`, succeeded. */
export function endFailureNotices(key: string | undefined, sentAt: number): void {
  if (!key) return;
  const before = lastSuccessOfFailed.get(key);
  if (before !== undefined && sentAt > before) lastSuccessOfFailed.set(key, sentAt);
  for (const id of noticeFailures.keys()) {
    takeOff(id, (failure) => failure.key === key && failure.at < sentAt && failure.current());
  }
}

/**
 * Another notice will tell of this failed request: its own stays only for what else it is about. Returns what to give
 * that other notice (`noteFailure`): the newest failure of the request, which may have come after `error`.
 */
export function takeFailure(error: unknown): Failure {
  const own = failureOf(error);
  const id = errorToastIdOf(error);
  const taken = id ? takeOff(id, (failure) => failure === own || (own.key !== undefined && failure.key === own.key)) : [];
  return taken.reduce((newest, failure) => (failure.at > newest.at ? failure : newest), own);
}

// The API client's error toasts raised in the current task, and when the last
// one was. Kept here, not in the toast store, so `error-toast.ts` needs nothing
// new from the store (tests mock the store with only the calls they use).
let apiErrorToastsThisTask: { ids: Set<string>; at: number } | null = null;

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
  let marks = apiErrorToastsThisTask;
  if (!marks) {
    const current = { ids: new Set<string>(), at: 0 };
    marks = current;
    apiErrorToastsThisTask = current;
    setTimeout(() => {
      if (apiErrorToastsThisTask === current) apiErrorToastsThisTask = null;
    }, 0);
  }
  marks.ids.add(id);
  marks.at = Date.now();
}

/**
 * The API client's error toast if it is still being handled and was raised
 * within the last `ms`. None when two different failures were toasted in this
 * task: a bare toast could belong to either, and must not put one failure's
 * title over the other's reason.
 */
export function recentApiErrorToast(ms: number): string | null {
  const marks = apiErrorToastsThisTask;
  if (!marks || marks.ids.size !== 1 || Date.now() - marks.at > ms) return null;
  return marks.ids.values().next().value ?? null;
}

export function forgetApiErrorToast(): void {
  apiErrorToastsThisTask = null;
}

/** A failure nobody should be told about: the app cancelled the request, or sign-in takes over. */
export function isUntoldFailure(error: unknown): boolean {
  return (
    isProcessedError(error) &&
    (error.type === ErrorType.REQUEST_CANCELLED || error.type === ErrorType.AUTHENTICATION_ERROR)
  );
}
