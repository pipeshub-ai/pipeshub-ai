/**
 * A sign-in started from an emailed connect link has no login behind it. The key the server gave this browser when it
 * started shows, when the source comes back, that the same browser finishes: the sign-in URL passed on to somebody
 * else must not connect their account as the link's user.
 */
const KEY = 'pipeshub:connectSignIn:';

/** Keeps the key for the sign-in this URL starts. */
export function keepLinkSignIn(authorizationUrl: string, browserKey: string): void {
  try {
    const state = new URL(authorizationUrl).searchParams.get('state') ?? '';
    // localStorage, not sessionStorage: a source may come back in another tab of the same browser.
    localStorage.setItem(KEY + state, browserKey);
  } catch {
    // Without storage the callback has no key, and the page then says to start again.
  }
}

/** The key kept for this sign-in, used once; undefined in a browser that did not start it. */
export function takeLinkSignIn(state: string): string | undefined {
  try {
    const browserKey = localStorage.getItem(KEY + state) ?? undefined;
    localStorage.removeItem(KEY + state);
    return browserKey;
  } catch {
    return undefined;
  }
}
