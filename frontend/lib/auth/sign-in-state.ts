/**
 * The `state` values of the Google and Microsoft sign-ins this browser has started, each under a key of its own: two
 * sign-in windows open at once must not overwrite or remove each other's.
 */
type Provider = 'google' | 'microsoft';

/** A sign-in given up without its window's close being seen leaves its state behind; the next start removes it after this. */
const LEFT_BEHIND_MS = 24 * 60 * 60 * 1000;

const prefixOf = (provider: Provider) => `${provider}_oauth_state:`;

export function rememberSignInState(provider: Provider, state: string): void {
  const prefix = prefixOf(provider);
  for (const key of Object.keys(localStorage)) {
    if (key.startsWith(prefix) && !(Date.now() - Number(localStorage.getItem(key)) < LEFT_BEHIND_MS)) {
      localStorage.removeItem(key);
    }
  }
  localStorage.setItem(prefix + state, String(Date.now()));
}

/** Whether this browser started the sign-in that came back with `state`. Each state is good for one return. */
export function takeSignInState(provider: Provider, state: string | null): boolean {
  if (!state) return false;
  const key = prefixOf(provider) + state;
  const started = localStorage.getItem(key) !== null;
  localStorage.removeItem(key);
  return started;
}
