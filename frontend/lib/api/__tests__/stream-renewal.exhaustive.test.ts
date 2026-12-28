/**
 * Two streams one after the other, with every pair of answers and every refresh result, for all four kinds of stream.
 * A stream is sent once, whatever happens; a refusal asks for at most one refresh; a refusal that ends in a sign-out,
 * or whose body arrives after one, says nothing; after a renewal the words that reach the chat row are the client's own.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { installMemoryStorage, jsonResponse, jwtExpiringIn, sseResponse } from './sse-response';

installMemoryStorage();
installMemoryStorage('sessionStorage');
vi.mock('@/lib/api/refresh-retry', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/refresh-retry')>()),
  REFRESH_MAX_TOTAL_WAIT_MS: 0,
  REFRESH_LAST_ASK_MS: 0,
}));
vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: () => auth.useAuthStore.getState().logout() };
});
const { useAuthStore } = await import('@/lib/store/auth-store');
const { streamRequest, streamSSERequest, streamSSEGet, streamSSEUpload } = await import('../streaming');
const { REFRESH_TOKEN_ENDPOINT, isRefreshInProgress } = await import('../token-refresh');
const { failedRowText } = await import('@/app/(main)/chat/stream-error');
const { i18n } = await import('@/lib/i18n');

type Say = (e: Error) => void;
const URL_ = '/api/v1/conversations/stream';
const KINDS: Record<string, (onError: Say, signal?: AbortSignal) => Promise<void>> = {
  chat: (onError, signal) => streamSSERequest(URL_, {}, { onEvent: vi.fn(), onError, signal }),
  text: (onError, signal) => streamRequest(URL_, {}, { onChunk: vi.fn(), onComplete: vi.fn(), onError, signal }),
  get: (onError, signal) => streamSSEGet(URL_, { onEvent: vi.fn(), onError, signal }),
  upload: (onError, signal) => streamSSEUpload(URL_, new FormData(), { onEvent: vi.fn(), onError, signal }),
};
let n = 0;
const token = (extra = {}) => jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1', n: (n += 1), ...extra });
const code = (c: string) => ({ error: { code: c, message: 'Words of the server.' } });
const html = () => new Response('<html>403</html>', { status: 403, headers: { 'content-type': 'text/html' } });
const ANSWERS: Record<string, () => Response> = {
  ok: () => sseResponse([]),
  refused: () => jsonResponse(403, code('APP_SESSION_REQUIRED')),
  forbidden: () => jsonResponse(403, code('FORBIDDEN')),
  html,
  empty: () => new Response('', { status: 403 }),
  'refusal as 400': () => jsonResponse(400, code('APP_SESSION_REQUIRED')),
  unauthorized: () => jsonResponse(401, {}),
  failed: () => jsonResponse(500, {}),
};
const REFRESH: Record<string, () => Response> = {
  renews: () => jsonResponse(200, { accessToken: token({ tokenClass: 'session' }) }),
  'renews without the class': () => jsonResponse(200, { accessToken: token() }),
  'is refused': () => jsonResponse(401, {}),
  'gets no answer': () => { throw new TypeError('Failed to fetch'); },
};
const fetchMock = vi.fn<typeof fetch>();
const store = () => useAuthStore.getState();
const signIn = () => useAuthStore.setState({ accessToken: token(), isAuthenticated: true });

beforeEach(() => {
  vi.stubGlobal('fetch', fetchMock);
  vi.stubGlobal('location', { ...window.location, assign: vi.fn(), replace: vi.fn(), reload: vi.fn() });
  for (const m of ['log', 'warn', 'error'] as const) vi.spyOn(console, m).mockImplementation(() => {});
});
const serve = (answers: string[], refresh: string, sent: string[]) => {
  let refreshes = 0;
  fetchMock.mockReset().mockImplementation(async (url, init) => {
    if (String(url).endsWith(REFRESH_TOKEN_ENDPOINT)) { refreshes += 1; return REFRESH[refresh](); }
    const name = answers[sent.length] ?? 'ok';
    sent.push(String((init?.headers as Record<string, string>).Authorization));
    return ANSWERS[name]();
  });
  return () => refreshes;
};

describe.each(Object.keys(KINDS))('%s streams', (kind) => {
  it.each(Object.keys(REFRESH))('two in a row, a refresh that %s', async (refresh) => {
    const names = Object.keys(ANSWERS);
    let cases = 0;
    for (const a of names) for (const b of names) {
      const order = [a, b];
      signIn();
      const sent: string[] = [];
      const refreshes = serve(order, refresh, sent);
      let refused = 0;
      for (const [i, name] of order.entries()) {
        const tokenBefore = store().accessToken;
        const asked = refreshes();
        const onError = vi.fn();
        await KINDS[kind](onError);
        if (!tokenBefore) break;
        const say = `${order.join(' > ')} (${refresh}), stream ${i + 1}`;
        cases += 1;
        expect(sent.length, say).toBe(i + 1);
        expect(sent[i], say).toBe(`Bearer ${tokenBefore}`);
        const text = onError.mock.calls[0] ? failedRowText(onError.mock.calls[0][0], 'GENERIC', () => false) : null;
        if (name !== 'refused') { expect(refreshes(), say).toBe(asked); expect(text === null, say).toBe(name === 'ok'); continue; }
        refused += 1;
        expect(refreshes() - asked, say).toBeLessThanOrEqual(1);
        if (refresh === 'is refused') expect(text, say).toBeNull();
        else if (refresh === 'gets no answer') expect(text, say).toBeTruthy();
        else expect(text, say).toBe(i18n.t(refused === 1 ? 'apiError.appSessionRenewed' : 'apiError.appSessionSignInAgain'));
        if (refused === 1 && refresh.startsWith('renews')) expect(store().accessToken, say).not.toBe(tokenBefore);
      }
    }
    expect(cases).toBeGreaterThan(60);
  }, 60_000);

  it('eight refused at once: each sent once, one refresh, each told to try again', async () => {
    signIn();
    const sent: string[] = [];
    const refreshes = serve(Array(8).fill('refused'), 'renews', sent);
    const says = Array.from({ length: 8 }, () => vi.fn());
    await Promise.all(says.map((s) => KINDS[kind](s)));
    expect(sent).toHaveLength(8);
    expect(refreshes()).toBe(1);
    for (const s of says) expect((s.mock.calls[0][0] as Error).message).toBe(i18n.t('apiError.appSessionRenewed'));
    // What the chat and the upload rows read: the status, and that the words may be shown as they are.
    for (const s of says) { const e = s.mock.calls[0][0]; expect(e.status).toBe(403); if ('serverText' in e) expect(e.serverText).toBe(true); }
  });

  // Found by `app-session-renewal.generated.test.ts` (seed 384384735). Real timers decide its order, so the order is fixed here:
  // the stream waits for the refresh another stream asked for, and the sign-in comes in the steps after that succeeded.
  it.each(['u1', 'u2'])('a sign-in as %s just after the refresh it waited for: nothing said of the stream before it', async (userId) => {
    for (let steps = 0; steps < 16; steps += 1) {
      signIn();
      const sent: string[] = [];
      serve(['refused', 'refused'], 'renews', sent);
      let left = steps;
      let over = false;
      const signInNext = () => {
        if (left-- > 0) return queueMicrotask(signInNext);
        over = true;
        store().logout();
        useAuthStore.setState({ accessToken: token({ userId }), isAuthenticated: true });
      };
      const stop = useAuthStore.subscribe(() => { stop(); signInNext(); });
      const first = KINDS[kind](vi.fn());
      while (!isRefreshInProgress()) await Promise.resolve();
      const late: string[] = [];
      await KINDS[kind]((e) => { if (over) late.push(e.message); });
      await first;
      // How many steps a stream takes depends on the Node version: in the late rounds it can end before the sign-in.
      for (let i = 0; !over && i <= steps; i += 1) await Promise.resolve();
      expect(over, 'the sign-in happened').toBe(true);
      expect(late, `${steps} steps after`).toEqual([]);
      if (steps === 0) expect(sent, 'the second is not sent in the next session').toHaveLength(1);
    }
  });

  it('a stream that starts while the session is being renewed is sent with the new token and ends as usual', async () => {
    signIn();
    const sent: string[] = [];
    const refreshes = serve(['refused', 'ok'], 'renews', sent);
    const before = store().accessToken;
    const first = KINDS[kind](vi.fn());
    while (!isRefreshInProgress()) await Promise.resolve();
    const onError = vi.fn();
    await KINDS[kind](onError);
    await first;
    expect(refreshes()).toBe(1);
    expect(store().accessToken).not.toBe(before);
    expect(sent).toEqual([`Bearer ${before}`, `Bearer ${store().accessToken}`]);
    expect(onError).not.toHaveBeenCalled();
  });

  it('a body that is still arriving when the person signs out: no refresh, nothing said', async () => {
    signIn();
    const calls: string[] = [];
    fetchMock.mockReset().mockImplementation(async (url) => {
      calls.push(String(url));
      const body = new ReadableStream({
        async start(c) {
          await new Promise((r) => setTimeout(r, 5));
          store().logout();
          c.enqueue(new TextEncoder().encode(JSON.stringify(code('APP_SESSION_REQUIRED')))); c.close();
        },
      });
      return new Response(body, { status: 403, headers: { 'content-type': 'application/json' } });
    });
    const onError = vi.fn();
    await KINDS[kind](onError);
    expect(onError).not.toHaveBeenCalled();
    expect(calls.filter((u) => u.endsWith(REFRESH_TOKEN_ENDPOINT))).toHaveLength(0);
  });
});
