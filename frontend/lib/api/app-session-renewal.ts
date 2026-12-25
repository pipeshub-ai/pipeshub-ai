/**
 * Some actions are taken only for the app's own session, and the server refuses any other token with
 * `403 APP_SESSION_REQUIRED`. A session signed in before the server started telling them apart is
 * refused like that until its access token is renewed, so the API clients renew it once, with the
 * ordinary refresh (the server decides what the new token is), and repeat the request once. The server
 * refuses before the route does anything, so repeating cannot do a thing twice.
 */
import type { AxiosError, InternalAxiosRequestConfig } from 'axios';
import { useAuthStore } from '@/config';
import { i18n } from '@/lib/i18n';
import { ErrorType, extractApiErrorCode, type ProcessedError } from './api-error';
import { accountChanged, refreshOrSignOut, sessionOver } from './token-refresh';

const APP_SESSION_REQUIRED = 'APP_SESSION_REQUIRED';

export type AppSessionRenewal =
  /** The request now carries the renewed token: send it again. */
  | { step: 'repeat'; request: InternalAxiosRequestConfig }
  /** Do not send it again; tell the person this. */
  | { step: 'refuse'; shown: Partial<Pick<ProcessedError, 'type'>> & { message: string } }
  /** The renewal got no answer: said as when a 401 cannot be renewed. */
  | { step: 'unavailable' }
  /** The session ended while renewing: the request is dropped. */
  | { step: 'drop' }
  /** The browser is signed in as someone else now. */
  | { step: 'cancel' };

/** A file or a stream is not sent a second time on the person's behalf. */
const isUpload = (body: unknown): boolean =>
  (typeof FormData !== 'undefined' && body instanceof FormData) ||
  (typeof Blob !== 'undefined' && body instanceof Blob) ||
  (typeof ReadableStream !== 'undefined' && body instanceof ReadableStream);

const signInAgain = (): AppSessionRenewal => ({
  step: 'refuse',
  shown: { message: i18n.t('apiError.appSessionSignInAgain') },
});

/** The token the last renewal here settled on: an upload refused with it is not helped by another. */
let renewalGave: string | null = null;

/** What to do about a failed request, or null to treat the failure like any other. */
export async function renewForAppSession(error: AxiosError): Promise<AppSessionRenewal | null> {
  const request = error.config as
    | (InternalAxiosRequestConfig & { _retry?: boolean; _renewed?: boolean })
    | undefined;
  if (!request || error.response?.status !== 403) return null;
  if (extractApiErrorCode(error.response.data) !== APP_SESSION_REQUIRED) return null;
  if (request._renewed) return signInAgain();
  // Already renewed after a 401, or a session this client may not renew (the embed marks its requests so).
  if (request._retry) return null;

  const header = request.headers?.Authorization;
  if (typeof header !== 'string' || !header.startsWith('Bearer ')) return null;
  const sentWith = header.substring(7);
  // An upload is never repeated, so the person's next try is a new request: the token tells.
  if (isUpload(request.data) && sentWith === renewalGave) return signInAgain();
  request._renewed = true;

  // A newer token than the one refused (another request's renewal, or the timer's) is renewal enough.
  if ((useAuthStore.getState().accessToken ?? sentWith) === sentWith) {
    const outcome = await refreshOrSignOut(sentWith);
    if (sessionOver(outcome)) return { step: 'drop' };
    if (outcome === 'account-changed') return { step: 'cancel' };
    if (outcome === 'unreachable') return { step: 'unavailable' };
  }
  // Read and checked in one step: the store may have changed while this waited.
  const token = useAuthStore.getState().accessToken;
  if (!token) return null;
  if (accountChanged(sentWith, token)) return { step: 'cancel' };

  renewalGave = token;
  if (isUpload(request.data)) {
    // Not an "access denied": the next try is expected to work.
    return { step: 'refuse', shown: { type: ErrorType.CONFLICT, message: i18n.t('apiError.appSessionRenewed') } };
  }
  request.headers.Authorization = `Bearer ${token}`;
  return { step: 'repeat', request };
}
