import { i18n } from '@/lib/i18n';
import { isToastActive, toast } from '@/lib/store/toast-store';
import { ErrorType, getUserFacingErrorMessage, isProcessedError, ProcessedError } from './api-error';
import { getStoredSettingsErrorKind, isStoredSettingsErrorShownInline } from './stored-settings-error';
import {
  asSentence,
  describeFailure,
  errorToastIdOf,
  isUntoldFailure,
  markApiErrorToast,
  markErrorToasted,
  noteFailureNotice,
} from './error-description';
import { missingSetupOf } from './setup-required';

export { asSentence };

interface ErrorToastConfig {
  /** Key under `errorToast` in the locale files; `<titleKey>Description` is the sentence under it. */
  titleKey: string;
}

const activeErrorToasts = new Map<string, string>();

const BUSY_STATUSES = new Set([429, 503, 504]);

/**
 * Why an MCP server or its sign-in provider failed. The API answers these 400, not 502, so that no proxy
 * replaces the reason; the reader's request was not what was wrong.
 */
const CONNECTED_SERVICE_REASONS = new Set([
  'unreachable',
  'timeout',
  'refused',
  'error',
  'auth_expired',
  'dcr_failed',
  'sign_in_address_invalid',
  'pkce_unsupported',
]);

const ERROR_TOAST_MAP: Record<ErrorType, ErrorToastConfig | null> = {
  [ErrorType.AUTHENTICATION_ERROR]: null, // Handled by redirect
  [ErrorType.REQUEST_CANCELLED]: null, // Abort/superseded request — not user-actionable
  [ErrorType.AUTHORIZATION_ERROR]: { titleKey: 'accessDenied' },
  [ErrorType.VALIDATION_ERROR]: { titleKey: 'invalidRequest' },
  [ErrorType.NOT_FOUND]: { titleKey: 'notFound' },
  [ErrorType.CONFLICT]: { titleKey: 'actionRequired' },
  [ErrorType.NETWORK_ERROR]: { titleKey: 'connectionError' },
  [ErrorType.SERVER_ERROR]: { titleKey: 'serverError' },
  [ErrorType.TIMEOUT_ERROR]: { titleKey: 'timedOut' },
  [ErrorType.UNKNOWN_ERROR]: { titleKey: 'somethingWentWrong' },
};

export function showErrorToast(error: ProcessedError, deferred = false): void {
  const config = ERROR_TOAST_MAP[error.type];
  if (!config) return;
  // A screen that shows a stored-settings error in place claims it in its catch, which runs before this tick ends.
  if (getStoredSettingsErrorKind(error) && !deferred) {
    setTimeout(() => {
      if (!isStoredSettingsErrorShownInline(error)) showErrorToast(error, true);
    }, 0);
    return;
  }

  // Busy or slow is worth a retry, not a "Server error" scare. A 502 that our
  // API answered (it carries a reference) means a service it relies on, such as
  // the mail server, failed; a bare proxy 502 is still a server error.
  // A stored setting that cannot be read is not busy: retrying never helps, so it is not "try again shortly".
  const unreadable = getStoredSettingsErrorKind(error) === 'unreadable';
  const busy = !unreadable && BUSY_STATUSES.has(error.statusCode ?? 0);
  const connectedService =
    (error.statusCode === 502 && Boolean(error.requestId)) ||
    (error.statusCode === 400 && CONNECTED_SERVICE_REASONS.has(error.reasonCode ?? ''));
  const titleKey = unreadable
    ? 'settingsUnreadable'
    : busy
    ? 'serverBusy'
    : connectedService
      ? 'connectedServiceProblem'
      : config.titleKey;
  // The server's words when they were written for a reader; otherwise our
  // sentence for this kind of failure, which always says what to do next.
  const fallbackKey = busy ? 'serverBusyDescription' : `${config.titleKey}Description`;
  const base = asSentence(getUserFacingErrorMessage(error, i18n.t(`errorToast.${fallbackKey}`)));
  // Quoting the reference is how an admin finds this failure in the logs.
  const description = error.requestId
    ? i18n.t('errorToast.withReference', { message: base, requestId: error.requestId })
    : base;
  const title = i18n.t(`errorToast.${titleKey}`);

  // Deduplicate on what the reader sees, not just the error type: a repeat of
  // the same failure is skipped, but a different one (say, the mail server
  // rejecting its login while a generic server error is open) still shows.
  // The reference differs on every request, so it is left out of the key.
  const dedupeKey = `${title}\n${base}`;
  const existingId = activeErrorToasts.get(dedupeKey);
  if (existingId) {
    // On screen or still waiting behind an Undo toast: renewed, not queued again.
    if (isToastActive(existingId)) {
      toast.renew(existingId, { description });
      noteFailureNotice(existingId, error, toast.dismiss);
      markErrorToasted(error, existingId);
      markApiErrorToast(existingId);
      return;
    }
    activeErrorToasts.delete(dedupeKey);
  }

  // Closes on the error default like every other toast, so it never sits on a
  // control the reader needs next; pointing at it or focusing it pauses the clock.
  const id = toast.error(title, {
    description,
    showCloseButton: true,
  });

  activeErrorToasts.set(dedupeKey, id);
  noteFailureNotice(id, error, toast.dismiss);
  markErrorToasted(error, id);
  markApiErrorToast(id);
}

/**
 * A component's own error toast for a failed call. A plain `toast.error(title)`
 * raised later would be a second notice beside the API client's, without the
 * server's reason. This gives one notice for the failure:
 * - the API client's toast for this error is still up: it takes `title` (what
 *   failed) and keeps the server's reason and reference under it;
 * - otherwise (a quiet call, an error from our own code, or the API toast has
 *   already gone): `title` with the server's reason, else `fallback`, and the reference;
 * - a cancelled request or a sign-out: nothing.
 * Returns the id of the toast that shows the failure, if one does.
 */
export function toastApiFailure(error: unknown, title: string, fallback?: string): string | undefined {
  // The setup card already says what is wrong.
  if (isUntoldFailure(error) || missingSetupOf(error)) return undefined;
  const shownId = errorToastIdOf(error);
  if (shownId && isToastActive(shownId)) {
    toast.update(shownId, { title });
    noteFailureNotice(shownId, error, toast.dismiss);
    return shownId;
  }
  const description = describeFailure(error, fallback ?? i18n.t('errorToast.somethingWentWrongDescription'));
  // The reference differs on every request, so it does not make this a different failure.
  const requestId = isProcessedError(error) ? error.requestId : undefined;
  const failureKey = `${title}\n${requestId ? description.split(requestId).join('') : description}`;
  const shown = activeErrorToasts.get(failureKey);
  if (shown && isToastActive(shown)) {
    toast.renew(shown, { description });
    noteFailureNotice(shown, error, toast.dismiss);
    return shown;
  }
  const id = toast.error(title, { description, showCloseButton: true });
  activeErrorToasts.set(failureKey, id);
  noteFailureNotice(id, error, toast.dismiss);
  return id;
}
