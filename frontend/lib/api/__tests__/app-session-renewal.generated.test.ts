/** Random sequences through the shared client; `RENEWAL_SEED` replays one, `RENEWAL_ROUNDS` sets how many. */
import { afterAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { installMemoryStorage } from './sse-response';

installMemoryStorage();
installMemoryStorage('sessionStorage');
vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: () => auth.useAuthStore.getState().logout() };
});
vi.mock('../refresh-retry', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../refresh-retry')>()),
  REFRESH_MAX_TOTAL_WAIT_MS: 0,
  REFRESH_LAST_ASK_MS: 0,
}));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { apiClient } = await import('../axios-instance');
const { refreshOrSignOut } = await import('../token-refresh');
const { play, tokenFor } = await import('./renewal-sequences');
import type { Account, Totals } from './renewal-sequences';

const ACCOUNTS: Account[] = [{ userId: 'u1', orgId: 'o1' }, { userId: 'u2', orgId: 'o1' }, { userId: 'u1', orgId: 'o2' }];
const totals: Totals = { sent: 0, repeats: 0, dropped: 0, cancelled: 0, signInAgain: 0, refreshes: 0, streams: 0, streamsRenewed: 0, rightAfter: 0 };
const base = Number(process.env.RENEWAL_SEED ?? Date.now() % 1_000_000_007);
const rounds = process.env.RENEWAL_SEED ? 1 : Number(process.env.RENEWAL_ROUNDS ?? 100);

beforeEach(() => {
  for (const m of ['log', 'warn', 'error'] as const) vi.spyOn(console, m).mockImplementation(() => {});
  vi.stubGlobal('location', { href: 'http://x/', origin: 'http://x', pathname: '/', search: '', hash: '', assign: vi.fn() });
});
afterAll(() => vi.unstubAllGlobals());

async function problemsFrom(from: number, count: number): Promise<string[]> {
  const problems: string[] = [];
  for (let i = 0; i < count; i += 1) {
    let cookie: Account | null = ACCOUNTS[0];
    const signIn = (a: Account) => {
      useAuthStore.getState().logout();
      cookie = a;
      useAuthStore.setState({ accessToken: tokenFor(a, false), isAuthenticated: true });
    };
    signIn(ACCOUNTS[0]);
    const world = {
      clients: [apiClient],
      refreshedAs: () => cookie,
      token: () => useAuthStore.getState().accessToken,
      actions: {
        // The scheduler runs only while the page holds a token.
        timer: () => {
          const token = useAuthStore.getState().accessToken;
          return token ? refreshOrSignOut(token) : undefined;
        },
        'sign out': () => { cookie = null; useAuthStore.getState().logout(); },
        'sign in 1': () => signIn(ACCOUNTS[0]),
        'sign in 2': () => signIn(ACCOUNTS[1]),
        'another tab signs in': () => { cookie = ACCOUNTS[2]; },
      },
    };
    problems.push(...(await play(from + i, world, (f) => vi.stubGlobal('fetch', f), totals)));
  }
  return problems;
}

describe('random sequences', () => {
  // Seeds that failed before: a sign-in in the last steps of a refresh a stream waited for. 1353 failed each time,
  // 384384735 once (the real timers decide its order).
  it.each([1353, 384384735])('hold for seed %i', async (seed) => {
    expect(await problemsFrom(seed, 1)).toEqual([]);
  });

  it(`hold for ${rounds} seeds from ${base}`, async () => {
    const problems = await problemsFrom(base, rounds);
    process.stdout.write(`shared base=${base} ${JSON.stringify(totals)}\n`);
    expect(problems.slice(0, 5)).toEqual([]);
    if (rounds > 50) for (const n of Object.values(totals)) expect(n).toBeGreaterThan(0);
  }, 240_000);
});
