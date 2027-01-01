/**
 * Where the session's refresh token lives (ADR-WEB-02), so no script on the page can read it.
 *
 * - Web: an HttpOnly cookie the server sets at sign-in. The page never holds
 *   the token; it asks `/refresh/token` for an access token and the browser
 *   sends the cookie.
 * - Desktop: the app's pages are `app://`, another site from the server, so
 *   the main process keeps the token sealed by the OS keychain and hands it
 *   to the refresh call.
 *
 * The access token is kept in memory only (`auth-store.ts`). What localStorage
 * keeps is `pipeshub_signed_in`, which account this browser is signed in as:
 * not a credential, it lets a reload skip the refresh call when nobody is
 * signed in and lets the other tabs follow a sign-in or sign-out.
 */
import { isElectron } from '@/lib/electron';
import { getApiBaseUrl } from '@/lib/utils/api-base-url';
import { whenApiBaseUrlReady } from '@/lib/electron/api-base-url-storage';
import {
  isRetryableRefreshStatus,
  parseRetryAfterMs,
  REFRESH_ATTEMPT_TIMEOUT_MS,
  REFRESH_BODY_TIMEOUT_MS,
} from '@/lib/api/refresh-retry';

export const SESSION_HINT_KEY = 'pipeshub_signed_in';
/** Where builds before ADR-WEB-02 kept the tokens; read once to move them, then deleted. */
export const LEGACY_ACCESS_TOKEN_KEY = 'jwt_access_token';
export const LEGACY_REFRESH_TOKEN_KEY = 'jwt_refresh_token';

export const REFRESH_TOKEN_ENDPOINT = '/api/v1/userAccount/refresh/token';
export const SIGN_OUT_ENDPOINT = '/api/v1/userAccount/logout/manual';
export const SESSION_DELIVERY_HEADER = 'x-pipeshub-session';

/**
 * The desktop's keychain vault (electron/session-vault.ts). `key` names one of several sessions (an edition with a
 * session per organisation keys them by its id); without it, the app's one session.
 */
export interface DesktopSessionBridge {
  readRefreshToken(key?: string): Promise<string | null>;
  writeRefreshToken(refreshToken: string, key?: string): Promise<boolean>;
  clearRefreshToken(key?: string): Promise<boolean>;
  refreshTokenKeys(): Promise<string[]>;
  clearAllRefreshTokens(): Promise<boolean>;
}

function desktopVault(): DesktopSessionBridge | null {
  if (typeof window === 'undefined' || !isElectron()) return null;
  return (window as unknown as { electronAPI?: { session?: DesktopSessionBridge } }).electronAPI?.session ?? null;
}

/** The desktop's vault, or null on the web: for an edition that keeps several sessions in it. */
export function desktopSessionVault(): DesktopSessionBridge | null {
  return desktopVault();
}

function storage(): Storage | null {
  try {
    return typeof window === 'undefined' ? null : window.localStorage;
  } catch {
    return null;
  }
}

/** Sent with a sign-in: the web app asks for its refresh token as a cookie; the desktop keeps the body. */
export function sessionDeliveryHeaders(): Record<string, string> {
  return isElectron() ? {} : { [SESSION_DELIVERY_HEADER]: 'cookie' };
}

/** `userId:orgId` of a JWT, read without checking it, or null. */
export function accountOfToken(token: string | null | undefined): string | null {
  try {
    const part = token?.split('.')[1];
    if (!part) return null;
    const payload = JSON.parse(atob(part.replace(/-/g, '+').replace(/_/g, '/'))) as Record<string, unknown>;
    return typeof payload.userId === 'string' ? `${payload.userId}:${String(payload.orgId ?? '')}` : null;
  } catch {
    return null;
  }
}

export function signedInMark(): string | null {
  return storage()?.getItem(SESSION_HINT_KEY) ?? null;
}

/** The signed-in mark a session with this access token writes. */
export function markOf(accessToken: string): string {
  return accountOfToken(accessToken) ?? 'signed-in';
}

export function markSignedIn(accessToken: string): void {
  const value = markOf(accessToken);
  try {
    if (storage()?.getItem(SESSION_HINT_KEY) !== value) storage()?.setItem(SESSION_HINT_KEY, value);
  } catch {
    // Private mode: the session still works in this tab.
  }
}

/**
 * Removes the signed-in mark. With `expected`, only while the mark still reads that: once another tab has signed in
 * as someone else the mark is theirs, and removing it would end their restore and their refreshes.
 */
export function clearSignedInMark(expected?: string | null): void {
  try {
    if (expected !== undefined && signedInMark() !== expected) return;
    storage()?.removeItem(SESSION_HINT_KEY);
  } catch {
    // ignore
  }
}

export function readLegacyTokens(): { accessToken: string | null; refreshToken: string | null } {
  const s = storage();
  return {
    accessToken: s?.getItem(LEGACY_ACCESS_TOKEN_KEY) || null,
    refreshToken: s?.getItem(LEGACY_REFRESH_TOKEN_KEY) || null,
  };
}

export function clearLegacyTokens(): void {
  try {
    storage()?.removeItem(LEGACY_ACCESS_TOKEN_KEY);
    storage()?.removeItem(LEGACY_REFRESH_TOKEN_KEY);
    // The zustand-persist blob of an even older build.
    storage()?.removeItem('auth-storage');
  } catch {
    // ignore
  }
}

export type AccessTokenAnswer =
  /** `refreshToken`: the replacement a bearer refresh is answered with (the cookie path never sees one). */
  | { outcome: 'issued'; accessToken: string; refreshToken?: string }
  /** The server said no (signed out, expired, no session): sign in again. */
  | { outcome: 'refused' }
  /**
   * No answer, or one that is known to be temporary (offline, server down, a 408, rate limited, too slow): the session
   * may still be good. `retryAfterMs` is the server's `Retry-After`, when it sent one. `sentAt` is when the attempt
   * left, set when the server may have renewed the session before the answer was lost.
   */
  | { outcome: 'unreachable'; retryAfterMs?: number; sentAt?: number };

type RefreshBody = { accessToken?: unknown; refreshToken?: unknown } | null;

/** Requests that carry the session of whoever is signed in now; a sign-out or a sign-in cuts them off. */
const sessionRequests = new Set<AbortController>();
let sessionChanges = 0;

/**
 * The session these requests were for is over (sign-out), or replaced (a new sign-in). Cut off, a late answer cannot
 * put the earlier cookie back; counted, so it is not written to the desktop's vault either.
 */
export function abandonSessionRequests(): void {
  sessionChanges += 1;
  for (const request of sessionRequests) request.abort();
}

/**
 * Whether this answer to a refresh ends the session: a 401, or the 400, 403 and 404 this server gives a locked,
 * refused or unknown account. Those name the server's own error code; without one they come from something in front
 * of it (a proxy, a deploy) and say nothing about the session. `refused` is told what the server said when it ends; a
 * 401's body is read only for it.
 */
async function endsSession(response: Response, refused: RefusalReader | null): Promise<boolean> {
  if (response.status === 401 && !refused) return true;
  if (![400, 401, 403, 404].includes(response.status)) return false;
  let error: RefreshRefusal | undefined;
  try {
    error = ((await response.json()) as { error?: RefreshRefusal } | null)?.error;
  } catch {
    // No body to read.
  }
  const ends = response.status === 401 || (typeof error?.code === 'string' && error.code.startsWith('HTTP_'));
  if (ends && error) {
    // The session has ended whatever the reader did: thrown on, this would read as no answer and keep it. A
    // rejection is caught without waiting for the reader, which would hold the refresh lock.
    const failed = (readerError: unknown) => console.error('[session] the refusal reader failed', readerError);
    try {
      void Promise.resolve(refused?.(error)).catch(failed);
    } catch (readerError) {
      failed(readerError);
    }
  }
  return ends;
}

/**
 * In the desktop app's local mode the server's port is new at each launch: waits for this launch's, so the refresh token
 * never goes to a port an earlier launch used. False when it was not there within one attempt's time, or when the person
 * signed out, or in again, meanwhile: these credentials are then not for the server that is current.
 */
async function waitForServer(waiter: AbortController, ready: Promise<void>): Promise<boolean> {
  sessionRequests.add(waiter);
  const timer = setTimeout(() => waiter.abort(), REFRESH_ATTEMPT_TIMEOUT_MS);
  try {
    await ready;
    return !waiter.signal.aborted;
  } finally {
    clearTimeout(timer);
    sessionRequests.delete(waiter);
  }
}

/** Counts refresh attempts, so a replacement token that arrives late is kept only while no later attempt has started. */
let refreshGeneration = 0;

/**
 * `keepLate` stores a replacement refresh token whose body arrived after REFRESH_BODY_TIMEOUT_MS, when the attempt has
 * already settled as no answer. Only a bearer client needs it; the cookie path gets its replacement as a header.
 * `refused` is passed only by an edition's refresh: a refusal of any other credential says nothing about its session.
 */
async function postRefresh(
  init: RequestInit,
  keepLate?: (refreshToken: string) => Promise<void>,
  refused: RefusalReader | null = null,
): Promise<AccessTokenAnswer> {
  const waiter = new AbortController();
  const ready = whenApiBaseUrlReady(waiter.signal);
  // Only then: on the web the request leaves in the same step, so that a sign-out right after it can cut it off.
  if (ready && !(await waitForServer(waiter, ready))) return { outcome: 'unreachable' };
  const generation = ++refreshGeneration;
  // One attempt may not hang the refresh: no answer within the limit counts as no answer.
  const controller = new AbortController();
  sessionRequests.add(controller);
  const timer = setTimeout(() => controller.abort(), REFRESH_ATTEMPT_TIMEOUT_MS);
  const sentAt = Date.now();
  try {
    let response: Response;
    try {
      response = await fetch(`${getApiBaseUrl()}${REFRESH_TOKEN_ENDPOINT}`, {
        method: 'POST',
        ...init,
        headers: { 'Content-Type': 'application/json', ...(init.headers as Record<string, string> | undefined) },
        signal: controller.signal,
      });
    } catch {
      return { outcome: 'unreachable', sentAt };
    }
    // A 5xx, a 408 or the global limiter's 429 (it answers before authentication, keyed per IP) is no verdict on the session.
    if (isRetryableRefreshStatus(response.status)) {
      const retryAfterMs = parseRetryAfterMs(response.headers?.get?.('Retry-After'));
      return {
        outcome: 'unreachable',
        ...(retryAfterMs === null ? {} : { retryAfterMs }),
        // The limiter answers before the session is touched; after a 5xx or a 408 it may have been renewed.
        ...(response.status === 429 ? {} : { sentAt }),
      };
    }
    if (!response.ok) return (await endsSession(response, refused)) ? { outcome: 'refused' } : { outcome: 'unreachable', sentAt };
    // The server said yes and has already replaced the refresh token; a bearer client gets the replacement only in
    // this body, so cutting the read off would leave it holding the spent token, and its next refresh ends the session.
    // A separate, longer bound keeps a stalled body from holding the refresh lock; past it the read goes on.
    clearTimeout(timer);
    // undefined: the server said yes and its body did not arrive (a navigation cut the read off mid-restore). The
    // session it renewed is good. Read as refused, this removed the signed-in mark and the next page load signed out.
    const body = response.json().then(
      (data) => data as RefreshBody,
      () => undefined,
    );
    let bodyTimer: ReturnType<typeof setTimeout> | undefined;
    const late = new Promise<'late'>((resolve) => {
      bodyTimer = setTimeout(() => resolve('late'), REFRESH_BODY_TIMEOUT_MS);
    });
    const data = await Promise.race([body, late]);
    clearTimeout(bodyTimer);
    if (data === 'late') {
      if (keepLate) {
        void body
          .then((lateData) => (lateData === undefined ? undefined : answerFrom(lateData)))
          .then((answer) => {
            const token = answer?.outcome === 'issued' ? answer.refreshToken : undefined;
            if (!token) return;
            // Under the lock, and only if no attempt started since: a later one may already have kept a newer token.
            return oneRefreshAtATime(async () => {
              if (refreshGeneration === generation) await keepLate(token);
            });
          })
          .catch(() => undefined);
      }
      return { outcome: 'unreachable', sentAt };
    }
    return data === undefined ? { outcome: 'unreachable', sentAt } : answerFrom(data);
  } finally {
    sessionRequests.delete(controller);
    clearTimeout(timer);
  }
}

function answerFrom(data: RefreshBody): AccessTokenAnswer {
  if (typeof data?.accessToken !== 'string' || !data.accessToken) return { outcome: 'refused' };
  return typeof data.refreshToken === 'string' && data.refreshToken
    ? { outcome: 'issued', accessToken: data.accessToken, refreshToken: data.refreshToken }
    : { outcome: 'issued', accessToken: data.accessToken };
}

/** Held across every tab and window of this origin while a refresh is out (ADR-WEB-02 D9). */
export const REFRESH_LOCK_NAME = 'pipeshub-session-refresh';

/**
 * Each refresh replaces the refresh token, and a replaced token presented again ends the session. Two tabs refreshing
 * at once would present the same token; the lock makes the second wait, so it sends the replacement the first got (the
 * cookie the browser now holds, or the desktop's vault). The server's grace covers a browser without the lock.
 */
async function oneRefreshAtATime<T>(work: () => Promise<T>): Promise<T> {
  const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined;
  if (!locks || typeof locks.request !== 'function') return work();
  return locks.request(REFRESH_LOCK_NAME, { mode: 'exclusive' }, work) as Promise<T>;
}

/** Sends a refresh with the desktop's sealed token and seals the replacement before another window may read it. */
async function desktopRefresh(vault: DesktopSessionBridge): Promise<AccessTokenAnswer> {
  const changes = sessionChanges;
  let refreshToken: string | null = null;
  try {
    refreshToken = await vault.readRefreshToken();
  } catch {
    return { outcome: 'unreachable' };
  }
  if (!refreshToken) return { outcome: 'refused' };
  if (changes !== sessionChanges) return { outcome: 'unreachable' };
  // The replacement takes the place of the token it was asked with, and of nothing else: after a sign-out the vault is
  // empty, after another sign-in it holds theirs (another window's too, which only the vault itself can tell).
  const keep = async (token: string) => {
    const held = await vault.readRefreshToken().catch(() => refreshToken);
    if (held !== refreshToken || changes !== sessionChanges) return;
    await vault.writeRefreshToken(token).catch(() => false);
  };
  const answer = await postRefresh({ headers: { Authorization: `Bearer ${refreshToken}` } }, keep);
  if (answer.outcome === 'issued' && answer.refreshToken) await keep(answer.refreshToken);
  return answer;
}

/**
 * An edition whose web app keeps its own session (one per signed-in workspace) names the refresh call's credential:
 * the headers to send, or null when the page holds no session. Unset, the cookie (web) or the keychain (desktop).
 * It may answer later (a desktop edition reading its keyed vault); it is read under the refresh lock either way.
 */
export type EditionRefreshCredential = () => Record<string, string> | null | Promise<Record<string, string> | null>;

/**
 * Where an edition keeps the refresh token that replaces the one its headers sent (ADR-WEB-02 D9): every refresh
 * rotates it, and the old one presented after a minute ends that session. Called before the next refresh may start.
 */
export type EditionRefreshKeeper = (refreshToken: string) => void | Promise<void>;

/** The server's own words for ending the session. */
export type RefreshRefusal = { code?: unknown; message?: unknown; reasonCode?: unknown };

type RefusalReader = (refusal: RefreshRefusal) => void | Promise<void>;

let editionRefusalReader: RefusalReader | null = null;
let editionRefreshCredential: EditionRefreshCredential | null = null;
let editionRefreshKeeper: EditionRefreshKeeper | null = null;

/**
 * Called once by an edition's auth store as it loads; null restores the default. An edition that sends a bearer
 * refresh token passes `keep`, which receives each replacement; one whose headers ask for the cookie
 * (`x-pipeshub-session: cookie`) gets the replacement as the cookie and needs none. `refused` is told what the server
 * said when it ended the session of the credential these headers carry, so the reason can be shown after the sign-out.
 */
export function installEditionRefreshCredential(
  credential: EditionRefreshCredential | null,
  keep: EditionRefreshKeeper | null = null,
  refused: RefusalReader | null = null,
): void {
  editionRefusalReader = credential ? refused : null;
  editionRefreshCredential = credential;
  editionRefreshKeeper = credential ? keep : null;
}

/** The edition's refresh: its headers are read under the lock, so they carry the replacement the last refresh kept. */
async function editionRefresh(credential: EditionRefreshCredential): Promise<AccessTokenAnswer> {
  const changes = sessionChanges;
  let headers: Record<string, string> | null;
  try {
    headers = await credential();
  } catch {
    return { outcome: 'unreachable' };
  }
  if (!headers) return { outcome: 'refused' };
  // Credentials too: an edition whose headers ask for the cookie (naming the org, `x-pipeshub-session-org`) is
  // answered from it, and the from-source split is another origin.
  // A sign-out or a sign-in since the headers were asked for: a refusal of them is not the current session's.
  const reader = editionRefusalReader;
  const refused: RefusalReader | null = reader && ((refusal) => (changes === sessionChanges ? reader(refusal) : undefined));
  const answer = await postRefresh({ credentials: 'include', headers }, keepEditionToken, refused);
  if (answer.outcome === 'issued' && answer.refreshToken) await keepEditionToken(answer.refreshToken);
  return answer;
}

async function keepEditionToken(refreshToken: string): Promise<void> {
  if (!editionRefreshKeeper) {
    console.error('The session token was renewed but the edition installed no keeper: the next refresh will end it');
    return;
  }
  try {
    await editionRefreshKeeper(refreshToken);
  } catch (error) {
    console.error('The edition could not keep the renewed session token:', error);
  }
}

/** A new access token from the session's refresh token, wherever it is kept. */
export async function requestAccessToken(): Promise<AccessTokenAnswer> {
  const edition = editionRefreshCredential;
  const vault = edition ? null : desktopVault();
  return oneRefreshAtATime(() => {
    if (edition) return editionRefresh(edition);
    return vault ? desktopRefresh(vault) : postRefresh({ credentials: 'include' });
  });
}

/**
 * Keeps a refresh token the page was handed (the desktop's sign-in, an older
 * build's localStorage, a sign-in flow that answers in the body): sealed on
 * the desktop, moved into the cookie on the web. On the web the answer also
 * carries a fresh access token.
 */
export async function keepRefreshToken(refreshToken: string): Promise<AccessTokenAnswer> {
  const vault = desktopVault();
  if (vault) {
    try {
      await vault.writeRefreshToken(refreshToken);
    } catch {
      return { outcome: 'unreachable' };
    }
    return requestAccessToken();
  }
  return oneRefreshAtATime(() =>
    postRefresh({
      credentials: 'include',
      headers: { Authorization: `Bearer ${refreshToken}`, [SESSION_DELIVERY_HEADER]: 'cookie' },
    }),
  );
}

/** Keeps a refresh token a sign-in answered with; unlike `keepRefreshToken`, asks for no access token on the desktop. */
export async function rememberRefreshToken(refreshToken: string): Promise<void> {
  const vault = desktopVault();
  if (vault) {
    await vault.writeRefreshToken(refreshToken).catch(() => undefined);
    return;
  }
  await keepRefreshToken(refreshToken);
}

/** Forgets the refresh token on this device. On the web the sign-out answer clears the cookie. */
export function forgetRefreshToken(): void {
  void desktopVault()?.clearRefreshToken().catch(() => undefined);
}

/**
 * Ends the session on the server, so a copy of the tokens stops working and
 * the cookie is cleared. With no access token left, the cookie alone signs out.
 */
export function endServerSession(accessToken: string | null): Promise<void> {
  if (!accessToken && desktopVault()) return Promise.resolve();
  return fetch(`${getApiBaseUrl()}${SIGN_OUT_ENDPOINT}`, {
    method: 'POST',
    credentials: 'include',
    headers: accessToken ? { Authorization: `Bearer ${accessToken}` } : {},
    // The page may navigate away right after this; keepalive lets the request finish.
    keepalive: true,
  }).then(
    () => undefined,
    () => undefined,
  );
}
