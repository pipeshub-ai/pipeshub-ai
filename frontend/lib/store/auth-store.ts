import { create } from 'zustand';
import { devtools } from 'zustand/middleware';
import { immer } from 'zustand/middleware/immer';
import { isElectron } from '@/lib/electron';
import { allowChatDraftWrites, discardAllChatDrafts } from '@/lib/storage/chat-drafts';
import { allowChatUnreadWrites, discardAllChatUnread } from '@/lib/storage/chat-unread';
import { captureSession, clearSessionCache } from '@/lib/api/session-cache';
import { createRefreshCycle } from '@/lib/api/refresh-cycle';
import { createCooldownRetrier } from '@/lib/api/refresh-retry';
import {
  isSignInPath,
  keepReturnToFor,
  leaveSignedOutPage,
  rememberExpiredPage,
} from '@/lib/auth/post-sign-in-return';
import {
  abandonSessionRequests,
  accountOfToken,
  clearLegacyTokens,
  clearSignedInMark,
  endServerSession as endSessionOnServer,
  forgetRefreshToken,
  keepRefreshToken,
  markOf,
  markSignedIn,
  readLegacyTokens,
  rememberRefreshToken,
  requestAccessToken,
  signedInMark,
  type AccessTokenAnswer,
} from '@/lib/auth/session-credential';
import {
  clearElectronLogoutServerState,
  persistElectronServerUrlOnLogin,
} from '@/lib/electron/api-base-url-storage';

export interface User {
  id: string;
  phone?: string;
  name?: string;
  email?: string;
  created_at?: string;
  updated_at?: string;
}

/**
 * The restore at page load while the server gives no verdict on the session: `waiting` for the first few seconds,
 * `slow` once the page should say so, `stopped` when the cycle gave up (it runs again on its own, or on "Try again").
 * null: nothing is pending. The page is not signed in while this is set, and must not be sent to sign in either.
 */
export type SessionCheck = 'waiting' | 'slow' | 'stopped' | null;

interface AuthState {
  /** In memory only (ADR-WEB-02): a reload gets a new one from the session's refresh token. */
  accessToken: string | null;
  user: User | null;
  isAuthenticated: boolean;
  /** The restore has its verdict (or there was nothing to restore). False for as long as `sessionCheck` is set. */
  isHydrated: boolean;
  sessionCheck: SessionCheck;
}

interface AuthActions {
  /**
   * Signs in with the tokens a sign-in returned. The web app's refresh token is
   * a cookie the page never sees, so `refreshToken` is given only where the
   * server answered with one (the desktop app, a flow that answers in the body).
   */
  setTokens: (accessToken: string, refreshToken?: string) => void;
  setAccessToken: (accessToken: string) => void;
  setUser: (user: User | null) => void;
  logout: () => void;
  setHydrated: (value: boolean) => void;
  /** Asks again now, when the restore gave up without a verdict: "Try again", back online, back on the tab. */
  retrySessionCheck: () => void;
}

type AuthStore = AuthState & AuthActions;

const initialState: AuthState = {
  accessToken: null,
  user: null,
  isAuthenticated: false,
  isHydrated: false,
  sessionCheck: null,
};

/** A sign-in or a sign-out settles a session the restore was still asking about. */
function settleSessionCheck(state: AuthState): void {
  if (state.sessionCheck === null) return;
  state.sessionCheck = null;
  state.isHydrated = true;
}

/**
 * Electron main holds the access token in memory so Local FS keeps syncing;
 * clearing the renderer alone would leave the desktop socket connected after
 * logout. Called through the preload bridge directly rather than via the
 * connectors util, to keep this store free of a feature-module import.
 */
function clearElectronDesktopCredential(): void {
  if (typeof window === 'undefined' || !isElectron()) return;
  const localSync = (window as unknown as {
    electronAPI?: { localSync?: { clearCredentials?: () => Promise<unknown> } };
  }).electronAPI?.localSync;
  void localSync?.clearCredentials?.().catch(() => { /* logout must not block */ });
}

export const useAuthStore = create<AuthStore>()(
  devtools(
    immer((set) => ({
      ...initialState,

      setTokens: (accessToken, refreshToken) => {
        allowChatUnreadWrites();
        allowChatDraftWrites();
        // A refresh still out belongs to whoever was here before.
        abandonSessionRequests();
        keepReturnToFor(accountOfToken(accessToken));
        markSignedIn(accessToken);
        persistElectronServerUrlOnLogin();
        set((state) => {
          state.accessToken = accessToken;
          state.isAuthenticated = true;
          settleSessionCheck(state);
        });
        if (refreshToken) void rememberRefreshToken(refreshToken);
      },

      setAccessToken: (accessToken) => {
        if (accessToken) {
          keepReturnToFor(accountOfToken(accessToken));
          markSignedIn(accessToken);
        }
        set((state) => {
          state.accessToken = accessToken;
          state.isAuthenticated = !!accessToken;
          settleSessionCheck(state);
        });
      },

      setUser: (user) =>
        set((state) => {
          state.user = user;
        }),

      logout: () => {
        const accessToken = useAuthStore.getState().accessToken;
        clearSignedInMark(accessToken ? markOf(accessToken) : undefined);
        clearLegacyTokens();
        abandonSessionRequests();
        forgetRefreshToken();
        // An ended session notes its page after this (rememberExpiredPage).
        leaveSignedOutPage();
        clearElectronDesktopCredential();
        set((state) => {
          state.accessToken = null;
          state.user = null;
          state.isAuthenticated = false;
          settleSessionCheck(state);
        });
        endRestoreWait?.();
        clearSessionCache();
      },

      setHydrated: (value) =>
        set((state) => {
          state.isHydrated = value;
        }),

      retrySessionCheck: () => {
        if (useAuthStore.getState().sessionCheck !== 'stopped') return;
        restoreCooldown.reset();
        void restoreSession();
      },
    })),
    { name: 'AuthStore' }
  )
);

function legacyAccessTokenUsable(token: string | null): boolean {
  if (!token) return false;
  try {
    const payload = JSON.parse(atob((token.split('.')[1] ?? '').replace(/-/g, '+').replace(/_/g, '/'))) as { exp?: unknown };
    return typeof payload.exp !== 'number' || payload.exp * 1000 > Date.now();
  } catch {
    return false;
  }
}

/**
 * Moves an older build's localStorage tokens out (R41OPS-FU-7): the refresh
 * token goes into the cookie (desktop: the keychain) and both keys are deleted.
 * If the server will not take it but the old access token is still good, the
 * page keeps that one in memory, so nobody is signed out mid-task by the
 * upgrade. The keys stay only when the server could not be reached, to move
 * them on the next attempt.
 */
async function migrateLegacyTokens(legacy: {
  accessToken: string | null;
  refreshToken: string | null;
}): Promise<AccessTokenAnswer> {
  const answer: AccessTokenAnswer = legacy.refreshToken
    ? await keepRefreshToken(legacy.refreshToken)
    : { outcome: 'refused' };
  if (answer.outcome !== 'unreachable') clearLegacyTokens();
  if (answer.outcome !== 'issued' && legacy.accessToken && legacyAccessTokenUsable(legacy.accessToken)) {
    return { outcome: 'issued', accessToken: legacy.accessToken };
  }
  return answer;
}

const hasLegacyTokens = (legacy: ReturnType<typeof readLegacyTokens>): boolean =>
  Boolean(legacy.accessToken || legacy.refreshToken);

const hasSessionToRestore = (): boolean =>
  hasLegacyTokens(readLegacyTokens()) || isElectron() || signedInMark() !== null;

/** One attempt. A throw (for example the cross-tab lock was aborted) is no verdict on the session. */
async function askForAccessToken(mark: string | null): Promise<AccessTokenAnswer> {
  try {
    const legacy = readLegacyTokens();
    if (hasLegacyTokens(legacy)) return await migrateLegacyTokens(legacy);
    const answer = await requestAccessToken();
    // The mark still names this session: the server ended it. Gone or another's: a sign-out or sign-in elsewhere.
    if (answer.outcome === 'refused' && mark !== null && signedInMark() === mark) {
      rememberExpiredPage(mark.includes(':') ? mark : null);
      clearSignedInMark(mark);
    }
    return answer;
  } catch {
    return { outcome: 'unreachable' };
  }
}

/** How long the restore waits behind the plain loader before the page says that it is reconnecting. */
const RESTORE_QUIET_MS = 5_000;

/** Ends the wait between two attempts early: a sign-out settles the restore at once. */
let endRestoreWait: (() => void) | null = null;

function waitForNextAttempt(ms: number): Promise<void> {
  return new Promise((resolve) => {
    const done = () => {
      clearTimeout(timer);
      endRestoreWait = null;
      resolve();
    };
    const timer = setTimeout(done, ms);
    endRestoreWait = done;
  });
}

function setSessionCheck(sessionCheck: SessionCheck): void {
  useAuthStore.setState({ sessionCheck });
}

// A restore that gave up starts again later, a bounded number of times.
const restoreCooldown = createCooldownRetrier(() => {
  void restoreSession();
});

/**
 * The session's access token, or null when there is no session to restore, the
 * server refused it, or no verdict came for the whole cycle (`sessionCheck` is
 * then `stopped`). No verdict (429, 408, 5xx, offline) is asked again as a
 * refresh is (refresh-cycle.ts).
 *
 * The sign-in pages ask once: they work without a session, and a late answer
 * must not replace the cookie of the sign-in under way.
 */
async function restoreAccessToken(): Promise<string | null> {
  const startedAt = Date.now();
  const cycle = createRefreshCycle();
  const resumed = useAuthStore.getState().sessionCheck === 'stopped';
  if (resumed) setSessionCheck('slow');
  const current = captureSession();
  // Signed out here while no mark names the account (the desktop, an older build's tokens): only this can tell.
  const signedOutHere = () => signedInMark() === null && !current();
  for (;;) {
    if (useAuthStore.getState().isAuthenticated || !hasSessionToRestore() || signedOutHere()) return null;
    const mark = signedInMark();
    const answer = await askForAccessToken(mark);
    // A sign-out in another tab while the refresh was out wins (R48MIGFIX-3): storing its token would mark this
    // browser signed in as the person who just left. After another account's sign-in the session is theirs: ask again.
    const markNow = signedInMark();
    if (mark !== null && markNow !== mark) {
      if (markNow === null) return null;
      continue;
    }
    if (signedOutHere()) return null;
    if (answer.outcome === 'issued') return answer.accessToken;
    if (answer.outcome === 'refused' || isSignInPath(window.location.pathname)) return null;

    const wait = cycle.nextWaitMs(answer);
    if (wait === null) {
      setSessionCheck('stopped');
      restoreCooldown.arm();
      return null;
    }
    const slow = resumed || Date.now() - startedAt + wait > RESTORE_QUIET_MS;
    setSessionCheck(slow || useAuthStore.getState().sessionCheck === 'slow' ? 'slow' : 'waiting');
    await waitForNextAttempt(wait);
  }
}

let restoring: Promise<void> | null = null;

/**
 * Signs this page in from the session it already has: after a reload, in a new
 * tab, or when another tab signs in. Resolves with `isHydrated` true, or with
 * `sessionCheck` `'stopped'` when the server gave no verdict for the whole
 * retry cycle; concurrent callers share one cycle. With nothing to restore it
 * finishes at once, without a request.
 */
export function restoreSession(): Promise<void> {
  if (typeof window === 'undefined') return Promise.resolve();
  if (restoring) return restoring;
  if (!hasSessionToRestore()) {
    setSessionCheck(null);
    useAuthStore.getState().setHydrated(true);
    return Promise.resolve();
  }
  // The first attempt may hang, or wait its turn behind another tab's: the page says so all the same.
  const quiet = setTimeout(() => {
    const { isHydrated, sessionCheck } = useAuthStore.getState();
    if (!isHydrated && sessionCheck !== 'stopped') setSessionCheck('slow');
  }, RESTORE_QUIET_MS);
  const attempt = (async () => {
    try {
      const accessToken = await restoreAccessToken();
      // A sign-in on this page meanwhile wins over the restore.
      if (accessToken && !useAuthStore.getState().isAuthenticated) {
        restoreCooldown.reset();
        allowChatUnreadWrites();
        allowChatDraftWrites();
        useAuthStore.getState().setAccessToken(accessToken);
      }
    } catch {
      // Nothing to restore from: the page shows sign-in.
    } finally {
      clearTimeout(quiet);
      if (useAuthStore.getState().sessionCheck !== 'stopped') {
        setSessionCheck(null);
        useAuthStore.getState().setHydrated(true);
      }
    }
  })();
  restoring = attempt;
  void attempt.finally(() => {
    if (restoring === attempt) restoring = null;
  });
  return attempt;
}

/** Kept for callers that hydrate on mount; the restore runs once per page. */
export function hydrateAuthStore(): void {
  if (useAuthStore.getState().isHydrated) return;
  void restoreSession();
}

// Start as soon as the module loads on the client, so the guards wait on one
// restore instead of each starting its own.
if (typeof window !== 'undefined') {
  hydrateAuthStore();
}

/** Dispatched after logout; AuthHydrator listens and runs client-side navigation. */
export const LOGIN_NAVIGATION_EVENT = 'pipeshub:request-login-navigation';

/** Electron: after explicit workspace logout, show server URL screen then sign-in (see AuthHydrator). */
export const ELECTRON_SERVER_URL_NAVIGATION_EVENT = 'pipeshub:electron-goto-server-url-flow';

/**
 * Clears all auth state and redirects the user to the login page.
 * Single source of truth used by the axios interceptor (session expiry / 401).
 *
 * Web: hard navigation via `window.location.href = '/login'` (original behavior).
 * Electron: dispatch a CustomEvent that AuthHydrator consumes to do a soft
 * `router.replace('/login')` — a hard navigation under `app://` reloads into an
 * empty shell.
 */
export function logoutAndRedirect(): void {
  useAuthStore.getState().logout();
  if (typeof window === 'undefined') return;
  if (isElectron()) {
    window.dispatchEvent(new CustomEvent(LOGIN_NAVIGATION_EVENT));
    return;
  }
  window.location.href = '/login';
}

/** The user asked to use a different server (a plain sign-out dispatches the event without `change`). */
export function requestElectronServerUrlChange(): void {
  if (typeof window === 'undefined' || !isElectron()) return;
  clearElectronLogoutServerState();
  window.dispatchEvent(new CustomEvent(ELECTRON_SERVER_URL_NAVIGATION_EVENT, { detail: { change: true } }));
}
/**
 * Workspace menu logout: web → same as session-expiry logout; Electron → clear
 * server URL ack (keep last URL for pre-fill), then route through ServerUrlGuard's
 * add-URL screen so the user can confirm or change the server before signing in.
 */
/**
 * Asks the server to end the session, so a copy of the tokens stops working
 * and the cookie is cleared. Fire-and-forget: signing out on this device never
 * waits for or depends on the answer (offline, server down). Not apiClient, so
 * a 401 here can't trigger a refresh or another logout.
 */
function endServerSession(): void {
  try {
    const accessToken = useAuthStore.getState().accessToken;
    if (!accessToken && signedInMark() === null) return;
    void endSessionOnServer(accessToken);
  } catch {
    // Signing out locally must still happen.
  }
}

export function logoutFromWorkspaceMenu(): void {
  // Read the token before anything below clears it (and, on desktop, the server URL).
  endServerSession();
  // Deliberate sign-out: which chats had a new answer must not outlive the
  // session. A session that merely expires keeps them.
  discardAllChatUnread();
  // Same for unsent chat text; an expired session keeps its drafts, so nothing
  // typed is lost.
  discardAllChatDrafts();
  if (typeof window !== 'undefined' && isElectron()) {
    useAuthStore.getState().logout();
    clearElectronLogoutServerState();
    window.dispatchEvent(new CustomEvent(ELECTRON_SERVER_URL_NAVIGATION_EVENT));
    return;
  }
  // Web path is identical to the 401 / session-expiry flow — delegate so the
  // two paths stay in lockstep.
  logoutAndRedirect();
}

/** One workspace per sign-in in this edition, so there is nothing to switch to. */
export function switchToSignedInWorkspace(_orgId: string): boolean {
  return false;
}

// Selectors for common access patterns
export const selectAccessToken = (state: AuthStore) => state.accessToken;
export const selectUser = (state: AuthStore) => state.user;
export const selectIsAuthenticated = (state: AuthStore) => state.isAuthenticated;
export const selectIsHydrated = (state: AuthStore) => state.isHydrated;
