/**
 * A request refused for the app's own session is renewed and repeated by the API client (a stream is
 * renewed for, never repeated, by `streaming.ts`), and nowhere else: a caller that does it too multiplies the sends and the refreshes. A second renewer can hide the
 * refusal code and the helper's name, but not that it asks for a new token, so that is scanned as well.
 *
 * Not caught, because a rule for them would mostly raise false alarms: a helper in a folder named
 * `tests` or `__tests__` (not told apart from test code), and one that builds the name of the refresh
 * function or its address at run time.
 */
import { existsSync, readdirSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import { sourcesMatching } from './source-scan';

const DIRS = ['app', 'lib', 'electron'];

/** Source folders, new ones included. A folder under a licence of its own is left to the checks kept inside it. */
const SKIP = new Set(['node_modules', 'public', 'tests', 'docs', 'scripts', 'eslint-rules', 'out', 'dist', 'coverage']);
const ALL_DIRS = readdirSync(process.cwd(), { withFileTypes: true })
  .filter((d) => d.isDirectory() && !d.name.startsWith('.') && !SKIP.has(d.name) && !existsSync(`${d.name}/LICENSE`))
  .map((d) => d.name);

describe('one place renews a refused session', () => {
  it('only the renewal reads the refusal code', () => {
    expect(sourcesMatching(DIRS, /APP_SESSION_REQUIRED/)).toEqual(['lib/api/app-session-renewal.ts']);
  });

  it('only the two ways of sending ask for the renewal: the API client and the streams', () => {
    expect(sourcesMatching(DIRS, /from '[^']*app-session-renewal'/)).toEqual([
      'lib/api/axios-instance.ts',
      'lib/api/streaming.ts',
    ]);
  });

  it('only the session code asks for a refresh or for the renewal', () => {
    expect(sourcesMatching(ALL_DIRS, /\b(refreshAccessToken|refreshOrSignOut|requestAccessToken|REFRESH_TOKEN_ENDPOINT)\b|refresh\/token|app-session-renewal\b/)).toEqual([
      'lib/api/app-session-renewal.ts',
      'lib/api/axios-instance.ts',
      'lib/api/streaming.ts',
      'lib/api/token-refresh-scheduler.ts',
      'lib/api/token-refresh.ts',
      'lib/auth/session-credential.ts',
      'lib/store/auth-store.ts',
    ]);
  });
});
