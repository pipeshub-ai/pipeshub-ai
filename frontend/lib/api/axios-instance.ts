import axios, { AxiosError, AxiosRequestConfig, InternalAxiosRequestConfig, isAxiosError } from 'axios';
import { useAuthStore } from '@/config';
import { ErrorType, extractApiErrorMessage, processError, ProcessedError } from './api-error';
import { showErrorToast } from './error-toast';
import { endFailureNotices, markFailedRequest, nextMoment } from './error-description';
import { toast } from '@/lib/store/toast-store';
import {
  refreshOrSignOut,
  sessionOver,
  accountChanged,
  isTokenExpired,
  isRefreshInProgress,
  REFRESH_TOKEN_ENDPOINT,
  signOutExpired,
} from './token-refresh';
import { renewForAppSession } from './app-session-renewal';
import { captureSession } from './session-cache';
import { requestKeyOf } from './request-fingerprint';
import { sessionUnavailableMessage } from './session-notice';
import { missingSetupOf, watchSetupRequired } from './setup-required';
import { i18n } from '@/lib/i18n';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';
import { applyElectronOverrides } from '@/lib/electron';
import { generateRequestId } from '@/lib/utils/request-id';

declare module 'axios' {
  export interface AxiosRequestConfig {
    /**
     * Skip the global error toast. Pass a predicate to suppress only the
     * failures the caller renders itself, so every other error still gets
     * the backend's message through the generic toast.
     */
    suppressErrorToast?: boolean | ((error: ProcessedError) => boolean);
    /**
     * @internal Set by apiClient itself: the session the request was sent in; an answer that
     * arrives after it ended is dropped. Do not set it or copy it into another request.
     */
    sessionCurrent?: () => boolean;
    /** @internal Set by apiClient itself: when the request was sent, to order it against failures. */
    sentAt?: number;
  }
}

const sessionEnded = (config: { sessionCurrent?: () => boolean } | undefined): boolean =>
  config?.sessionCurrent?.() === false;

/**
 * What a caller gets for an answer that arrives after its session ended: a
 * promise that never settles, so none of its handlers (state writes, toasts)
 * run for the next person. Fresh each time, so the dropped handlers can be
 * garbage collected.
 */
const dropped = (): Promise<never> => new Promise<never>(() => {});

/**
 * The refresh got no answer for its whole retry cycle: the request was not sent (or not
 * replayed), and nothing says the session is over. The "Reconnecting…" notice is showing.
 */
const sessionUnavailable = (error?: AxiosError): ProcessedError => ({
  type: ErrorType.SERVER_ERROR,
  statusCode: 503,
  message: sessionUnavailableMessage(),
  originalError: error,
});

/**
 * A quiet cancel (no toast): what a request made as one account gets instead of being sent as another,
 * and one its caller stopped while the session was renewed.
 */
const cancelledQuietly = (): Promise<never> => {
  const cancelled: ProcessedError = { type: ErrorType.REQUEST_CANCELLED, message: i18n.t('apiError.cancelled') };
  return Promise.reject(cancelled);
};

/** Axios looks at the signal only when it sends: a request that is not sent again has to be asked here. */
const stoppedByCaller = (config: Pick<InternalAxiosRequestConfig, 'signal'> | undefined): boolean =>
  config?.signal?.aborted === true;

/** Safe methods (RFC 9110 9.2.1): sending one again cannot repeat a change. */
const REPLAYABLE_METHODS = new Set(['get', 'head', 'options']);

/**
 * A 401 the renewed session cannot fix: the server refused this request (a handler or a
 * service behind it said 401), not the session. Shown with the server's words, never read as a sign-out.
 */
const refusedWithSession = (error: AxiosError): ProcessedError => ({
  ...processError(error),
  type: ErrorType.AUTHORIZATION_ERROR,
  message: extractApiErrorMessage(error.response?.data) ?? i18n.t('apiError.forbidden'),
});

const isArrayBuffer = (value: unknown): value is ArrayBuffer =>
  Object.prototype.toString.call(value) === '[object ArrayBuffer]';

/**
 * An error body asked for as `blob`, `arraybuffer` or `text` (downloads,
 * previews) still carries the server's JSON reason: parsed here so the
 * message reads the same as on any other call. A body that is not JSON (an
 * HTML error page, a file) is left as it came.
 */
export async function decodeErrorBody(data: unknown): Promise<unknown> {
  let text: string;
  try {
    if (data instanceof Blob) text = await data.text();
    else if (isArrayBuffer(data) || ArrayBuffer.isView(data)) text = new TextDecoder().decode(data);
    else if (typeof data === 'string') text = data;
    else return data;
  } catch (readError) {
    console.warn('Failed to read error response body:', readError);
    return data;
  }
  if (!/^\s*[{[]/.test(text)) return data;
  try {
    const parsed: unknown = JSON.parse(text);
    return parsed && typeof parsed === 'object' ? parsed : data;
  } catch (parseError) {
    console.warn('Failed to parse error response as JSON:', parseError);
    return data;
  }
}

/** Which request this is, for the notices about it. No body is kept: see `requestKeyOf`. */
const keyOf = (config: AxiosRequestConfig) => requestKeyOf(config, apiClient.getUri(config));

function rejectShown(
  processedError: ProcessedError,
  config: AxiosRequestConfig | undefined,
): Promise<never> {
  if (config) markFailedRequest(processedError, keyOf(config), config.sessionCurrent ?? (() => true));
  const suppress = config?.suppressErrorToast;
  const suppressed = typeof suppress === 'function' ? suppress(processedError) : suppress;
  if (!suppressed && missingSetupOf(processedError) === null) {
    showErrorToast(processedError);
  }
  return Promise.reject(processedError);
}

// Default to '' (same origin). A single sentinel avoids `"undefined"` leaking
// into template-built URLs when `NEXT_PUBLIC_API_BASE_URL` is unset.
const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? '';

const API_TIMEOUT = 90_000;
const SESSION_TOKEN_STORAGE_KEY = 'workspace_session_token';

/** Backend signals refresh cannot recover; skip refresh and log out immediately. */
const SESSION_EXPIRED_LOGOUT_MESSAGE = 'Session expired, please login again';

export const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: API_TIMEOUT,
  headers: {
    'Content-Type': 'application/json',
    'client-name': 'pipeshub-ai',
  },
  withCredentials: true,
});

// ── Request interceptor ────────────────────────────────────────────────────
//
// Safety-net path: the timer-based scheduler in `token-refresh-scheduler.ts`
// is the primary refresh mechanism, but this interceptor still pre-checks
// expiry on every outbound request and refreshes via the same shared lock
// (`refreshOrSignOut`) when the token slipped past the buffer for any
// reason (e.g. timer was throttled in a backgrounded tab, request was made
// before the scheduler initialized, manual hot-reload during development).
//
// `getApiBaseUrl()` aligns with `token-refresh.ts` and optional user-stored
// backend URL. `applyElectronOverrides` disables cookies under `app://` where
// Bearer tokens are used instead.
apiClient.interceptors.request.use(
  async (config) => {
    // Kept on the 401 retry, which passes the same config back in.
    config.sessionCurrent ??= captureSession();
    // Set on every send, the 401 retry included.
    config.sentAt = nextMoment();
    config.baseURL = getApiBaseUrl();
    applyElectronOverrides(config);

    // Tag every request so it can be traced across all backend services.
    config.headers['x-request-id'] = generateRequestId();

    // Skip token handling for the refresh endpoint itself to avoid loops.
    if (config.url?.includes(REFRESH_TOKEN_ENDPOINT)) {
      return config;
    }

    const authHeader =
      (config.headers?.Authorization as string | undefined) ??
      (config.headers?.authorization as string | undefined);
    const headerToken = authHeader?.startsWith('Bearer ')
      ? authHeader.substring(7)
      : null;

    const storeToken = useAuthStore.getState().accessToken;
    let accessToken = headerToken ?? storeToken;

    if (accessToken && isTokenExpired(accessToken)) {
      // A session that is over (signed out now, or earlier) drops the request: none of its
      // handlers may write into the reset stores.
      const outcome = await refreshOrSignOut(accessToken);
      if (sessionOver(outcome)) return dropped();
      if (outcome === 'account-changed' || stoppedByCaller(config)) return cancelledQuietly();
      if (outcome === 'refreshed') {
        // Read and checked in one step: the store may have changed since refreshOrSignOut checked it.
        const refreshed = useAuthStore.getState().accessToken;
        if (accountChanged(accessToken, refreshed)) return cancelledQuietly();
        accessToken = refreshed;
      }
      // No answer: send with the token we have and let the server decide, unless it has run out.
      // The "Reconnecting…" notice says it already: no error toast beside it.
      else if (isTokenExpired(accessToken, 0)) return Promise.reject(sessionUnavailable());
      // It leaves only now: its success also answers a failure that came during the wait.
      config.sentAt = nextMoment();
    }

    if (accessToken) {
      config.headers.Authorization = `Bearer ${accessToken}`;
    } else if (!headerToken) {
      console.warn('No access token found for authenticated request:', config.url);
    }
    return config;
  },
  (error) => Promise.reject(error),
);

/**
 * A sign-in change that was stored while the server could not be sure nothing else changed beside it. With an action,
 * the toast is not replaced by the page's own "saved": that one waits for this one to go.
 */
function adviseSignInCheck(data: unknown): void {
  if ((data as { signInCheckAdvised?: unknown } | null)?.signInCheckAdvised !== true) return;
  toast.warning(i18n.t('apiError.signInCheckAdvised'), {
    duration: null,
    action: { label: i18n.t('apiError.signInCheckAdvisedAction'), href: '/workspace/authentication' },
  });
}

// ── Response interceptor ───────────────────────────────────────────────────
//
// Safety-net for 401s that slipped past the proactive refresh: e.g. a token
// invalidated server-side, or a request that beat the timer to the network.
// All concurrent 401s collapse onto the same in-flight refresh via the
// shared lock in `token-refresh.ts`.
apiClient.interceptors.response.use(
  (response) => {
    if (sessionEnded(response.config)) return dropped();
    // A caller may accept another status as an answer, which is not the request succeeding: an error, or a 304, which
    // says that a kept copy is still good and downloads nothing.
    const { sentAt } = response.config;
    if (response.status < 300 && sentAt !== undefined) endFailureNotices(keyOf(response.config), sentAt);
    adviseSignInCheck(response.data);
    return response;
  },
  async (error: AxiosError) => {
    // A rejection from the request interceptor lands here too, with no
    // request config; it is already the error the caller should see.
    if (!isAxiosError(error)) {
      return Promise.reject(error);
    }
    if (error.response) {
      error.response.data = await decodeErrorBody(error.response.data);
    }

    // Neither a toast nor a refresh for the last session: a stale 401 must not sign the next person out.
    // Checked after the body decode, which can span a sign-out and the next sign-in.
    if (sessionEnded(error.config)) return dropped();

    const originalRequest = error.config as InternalAxiosRequestConfig & {
      _retry?: boolean;
    };

    // The server says the session is over: sign out, whether or not this request was already replayed.
    if (error.response?.status === 401 && extractApiErrorMessage(error.response.data) === SESSION_EXPIRED_LOGOUT_MESSAGE) {
      localStorage.removeItem(SESSION_TOKEN_STORAGE_KEY);
      sessionStorage.clear();
      signOutExpired();
      return dropped();
    }

    if (error.response?.status === 401 && originalRequest && !originalRequest._retry) {
      originalRequest._retry = true;

      // If a refresh is already running (timer or another 401), this just
      // awaits the existing promise; otherwise it kicks off a new one.
      const sentAuth = originalRequest.headers?.Authorization;
      const sentWith = typeof sentAuth === 'string' && sentAuth.startsWith('Bearer ') ? sentAuth.substring(7) : null;
      const outcome = await refreshOrSignOut(sentWith);
      if (!sessionOver(outcome) && stoppedByCaller(originalRequest)) return cancelledQuietly();
      if (outcome === 'unreachable') return Promise.reject(sessionUnavailable(error));
      if (outcome === 'account-changed') return cancelledQuietly();
      if (outcome !== 'refreshed') return dropped();
      // A write is never sent twice: the server may have acted on it before it answered 401.
      if (!REPLAYABLE_METHODS.has(originalRequest.method ?? 'get')) {
        return rejectShown(refusedWithSession(error), originalRequest);
      }
      const newToken = useAuthStore.getState().accessToken;
      // Read and checked in one step: the store may have changed since refreshOrSignOut checked it.
      if (accountChanged(sentWith, newToken)) return cancelledQuietly();
      if (newToken) {
        originalRequest.headers.Authorization = `Bearer ${newToken}`;
      }
      return apiClient(originalRequest);
    }

    // Only a renewal is waited for: an ordinary failure goes on in the same step as the check above.
    const renewing = renewForAppSession(error);
    const renewal = renewing && (await renewing);
    if (renewal?.step === 'drop') return dropped();
    if (renewal?.step === 'cancel') return cancelledQuietly();
    // The session can have ended, or the caller stopped the request, while that was waited for.
    if (sessionEnded(error.config)) return dropped();
    if (renewing && stoppedByCaller(originalRequest)) return cancelledQuietly();
    if (renewal) {
      if (renewal.step === 'unavailable') return Promise.reject(sessionUnavailable(error));
      if (renewal.step === 'repeat') return apiClient(renewal.request);
      return rejectShown({ ...processError(error), ...renewal.shown }, originalRequest);
    }

    // A 401 here came back with the token the refresh just issued, so it is not about the session.
    const processed = error.response?.status === 401 ? refusedWithSession(error) : processError(error);
    return rejectShown(processed, originalRequest);
  },
);

watchSetupRequired(apiClient);

// `isRefreshInProgress` is exported for callers that want to coordinate with
// the shared lock without triggering a new refresh themselves.
export { isRefreshInProgress };

export { apiClient as default };
