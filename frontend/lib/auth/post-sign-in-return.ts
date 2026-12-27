import { getSafeReturnTo } from '@/lib/utils/safe-return-to';

/**
 * Where a sign-in goes when the address carries no `returnTo` (WP-54): kept in the tab's session storage, so it
 * survives an SSO/SAML round trip through the identity provider and a session that expired on the page (the app
 * then signs in at `/login` with no `returnTo`). A path only, never anything secret; used once.
 */
const KEY = 'pipeshub.postSignInReturnTo';
/** The account (`userId:orgId`) an ended session belonged to: the address is for its next sign-in only. */
const OWNER_KEY = 'pipeshub.postSignInReturnFor';

/** The page a sign-out left in this tab. A guard that sends it on to sign-in must not note it for the next person. */
let signedOutOn: string | null = null;

const addressOf = (win: Window): string | null => {
  const { pathname, search, hash } = win.location;
  return pathname ? getSafeReturnTo(`${pathname}${search}${hash}`) : null;
};

export function rememberReturnTo(path: string, win: Window = window): void {
  const safe = getSafeReturnTo(path);
  if (safe === null || (safe === signedOutOn && safe === addressOf(win))) return;
  try {
    // Noted again by a guard after the session ended: still the same account's page.
    if (win.sessionStorage.getItem(KEY) !== safe) win.sessionStorage.removeItem(OWNER_KEY);
    win.sessionStorage.setItem(KEY, safe);
  } catch {
    // Storage refused (private mode): the sign-in falls back to its default.
  }
}

/** The pages a person signs in, signs up or resets a password on. `/auth/authorize` is not one: it needs a session. */
export function isSignInPath(pathname: string): boolean {
  return /^\/(?:login|sign-up|reset-password|reset-email|auth\/(?!authorize(?:\/|$)))/.test(pathname);
}

/**
 * Notes the open page when its session ended on its own, so the sign-in that follows comes back to it. `account`
 * (`userId:orgId`) is whose session it was; when that is not known nothing is kept.
 */
export function rememberExpiredPage(account: string | null, win: Window = window): void {
  const address = addressOf(win);
  if (account === null || address === null || isSignInPath(win.location.pathname)) return;
  signedOutOn = null;
  rememberReturnTo(address, win);
  try {
    win.sessionStorage.setItem(OWNER_KEY, account);
  } catch {
    // Storage refused: nothing was noted above either.
  }
}

/** A sign-out, here or in another tab: the next sign-in in this tab starts afresh, whoever it is. */
export function leaveSignedOutPage(win: Window = window): void {
  forgetReturnTo(win);
  signedOutOn = addressOf(win);
}

/** A sign-in: the page of an ended session is kept only for the account it belonged to. */
export function keepReturnToFor(account: string | null, win: Window = window): void {
  signedOutOn = null;
  try {
    const owner = win.sessionStorage.getItem(OWNER_KEY);
    if (owner !== null && owner !== account) forgetReturnTo(win);
  } catch {
    // Nothing kept.
  }
}

/** The remembered destination, left in place; null when none, or not a path inside the app. */
export function peekReturnTo(win: Window = window): string | null {
  try {
    return getSafeReturnTo(win.sessionStorage.getItem(KEY));
  } catch {
    return null;
  }
}

/** The remembered destination, forgotten as it is read; null when none, or not a path inside the app. */
export function takeReturnTo(win: Window = window): string | null {
  try {
    const remembered = win.sessionStorage.getItem(KEY);
    win.sessionStorage.removeItem(KEY);
    win.sessionStorage.removeItem(OWNER_KEY);
    return getSafeReturnTo(remembered);
  } catch {
    return null;
  }
}

export function forgetReturnTo(win: Window = window): void {
  try {
    win.sessionStorage.removeItem(KEY);
    win.sessionStorage.removeItem(OWNER_KEY);
  } catch {
    // Nothing kept.
  }
}
