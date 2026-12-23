/**
 * R41OPS-FU-7 (ADR-WEB-02): the access token lives in memory and the refresh
 * token where no script can read it. A reload signs the person back in from
 * the session; an older build's localStorage tokens are moved over once.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { installMemoryStorage, jsonResponse } from '@/lib/api/__tests__/sse-response';

const storage = installMemoryStorage();
installMemoryStorage('sessionStorage');

const electron = { on: false };
vi.mock('@/lib/electron', () => ({
  isElectron: () => electron.on,
  applyElectronOverrides: (c: unknown) => c,
  getElectronApiBaseUrl: () => 'http://server.test',
}));

const fetchMock = vi.fn<typeof fetch>();

function tokenFor(userId: string, secondsFromNow = 3600): string {
  const claims = { exp: Math.floor(Date.now() / 1000) + secondsFromNow, userId, orgId: 'o1' };
  return `header.${btoa(JSON.stringify(claims)).replace(/=+$/, '')}.signature`;
}

/** A fresh page load: the store module runs its restore as it loads. Returns once the server gave its first answer. */
async function loadPage() {
  // The page that was open before is gone, its next attempt with it.
  vi.clearAllTimers();
  vi.resetModules();
  const store = await import('@/lib/store/auth-store');
  await vi.waitFor(() => {
    const { isHydrated, sessionCheck } = store.useAuthStore.getState();
    expect(isHydrated || sessionCheck !== null).toBe(true);
  });
  return store.useAuthStore;
}

/** What the guards read: still asking, so neither the page nor the sign-in page is shown. */
const STILL_ASKING = { accessToken: null, isAuthenticated: false, isHydrated: false };

const vault = { token: null as string | null, read: vi.fn(), write: vi.fn(), clear: vi.fn() };
const sent = (i = 0) => fetchMock.mock.calls[i][1] as RequestInit & { headers: Record<string, string> };
const nothingSecretStored = (...secrets: string[]) => {
  const stored = [...storage.values()].join('\n');
  for (const secret of secrets) expect(stored).not.toContain(secret);
};

beforeEach(() => {
  // A restore without a verdict asks again later: dropped with the fake timers, so it cannot reach the next test.
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
  storage.clear();
  electron.on = false;
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vault.token = null;
  vault.read.mockImplementation(async () => vault.token);
  vault.write.mockImplementation(async (t: string) => { vault.token = t; return true; });
  vault.clear.mockImplementation(async () => { vault.token = null; return true; });
  (window as unknown as { electronAPI?: unknown }).electronAPI = {
    session: { readRefreshToken: vault.read, writeRefreshToken: vault.write, clearRefreshToken: vault.clear },
  };
  vi.spyOn(console, 'log').mockImplementation(() => {});
});

afterEach(() => {
  delete (window as unknown as { electronAPI?: unknown }).electronAPI;
  window.history.replaceState(null, '', '/');
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('a reload on the web', () => {
  it('with nobody signed in, finishes at once without a request', async () => {
    const auth = await loadPage();
    expect(auth.getState().isHydrated).toBe(true);
    expect(auth.getState().isAuthenticated).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('signs the person back in from the HttpOnly cookie and keeps the token in memory only', async () => {
    const access = tokenFor('user-a');
    storage.set('pipeshub_signed_in', 'user-a:o1');
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: access }));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject({ accessToken: access, isAuthenticated: true, isHydrated: true });
    expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/userAccount/refresh/token');
    expect(sent().credentials).toBe('include');
    expect(sent().headers.Authorization).toBeUndefined();
    nothingSecretStored(access);
  });

  it('a session the server ended reads as signed out, and the next load asks nothing', async () => {
    storage.set('pipeshub_signed_in', 'user-a:o1');
    fetchMock.mockResolvedValueOnce(jsonResponse(401, {}));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject({ isAuthenticated: false, isHydrated: true });
    expect(storage.has('pipeshub_signed_in')).toBe(false);
  });

  it.each([429, 503])('a restore answered %s (no verdict) keeps the signed-in mark', async (status) => {
    storage.set('pipeshub_signed_in', 'user-a:o1');
    fetchMock.mockResolvedValueOnce(jsonResponse(status, {}));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject(STILL_ASKING);
    expect(storage.get('pipeshub_signed_in')).toBe('user-a:o1');
  });

  it('a sign-out in another tab while the restore was out wins: the late token is dropped and the mark stays gone (R48MIGFIX-3)', async () => {
    storage.set('pipeshub_signed_in', 'user-a:o1');
    let answer: (r: Response) => void = () => {};
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { answer = resolve; }));
    vi.resetModules();
    const store = await import('@/lib/store/auth-store');
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    storage.delete('pipeshub_signed_in');
    answer(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    await vi.waitFor(() => expect(store.useAuthStore.getState().isHydrated).toBe(true));
    expect(store.useAuthStore.getState()).toMatchObject({ accessToken: null, isAuthenticated: false });
    expect(storage.get('pipeshub_signed_in')).toBeUndefined();
  });

  it('a server that cannot be reached keeps the mark and is asked again', async () => {
    storage.set('pipeshub_signed_in', 'user-a:o1');
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject(STILL_ASKING);
    expect(storage.get('pipeshub_signed_in')).toBe('user-a:o1');
  });

  it('a restore whose answer is cut off after the server said yes keeps the mark, so the next load restores (CJ-5, round 3)', async () => {
    storage.set('pipeshub_signed_in', 'user-a:o1');
    const cutOff = new Response(
      new ReadableStream({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('{"accessTo'));
          controller.error(new DOMException('The user aborted a request.', 'AbortError'));
        },
      }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    );
    fetchMock.mockResolvedValueOnce(cutOff);
    const first = await loadPage();
    expect(first.getState()).toMatchObject(STILL_ASKING);
    expect(storage.get('pipeshub_signed_in')).toBe('user-a:o1');

    const access = tokenFor('user-a');
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: access }));
    const next = await loadPage();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(next.getState()).toMatchObject({ accessToken: access, isAuthenticated: true });
  });

  it('a 200 without an access token is still a refusal', async () => {
    storage.set('pipeshub_signed_in', 'user-a:o1');
    fetchMock.mockResolvedValueOnce(jsonResponse(200, {}));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject({ isAuthenticated: false, isHydrated: true });
    expect(storage.has('pipeshub_signed_in')).toBe(false);
  });

  it('a sign-in stores no token in the page storage, only which account is signed in', async () => {
    const auth = await loadPage();
    const access = tokenFor('user-a');
    auth.getState().setTokens(access);
    expect(storage.get('pipeshub_signed_in')).toBe('user-a:o1');
    nothingSecretStored(access);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe('the server gives no verdict while the page loads', () => {
  const MARK = 'pipeshub_signed_in';
  const answers = (status: number, headers: Record<string, string> = {}) => async () => jsonResponse(status, {}, headers);

  beforeEach(() => {
    storage.set(MARK, 'user-a:o1');
  });

  it.each([408, 429, 500, 502, 503, 504])('one %s keeps the session: the next answer opens the page', async (status) => {
    const access = tokenFor('user-a');
    fetchMock.mockImplementationOnce(answers(status)).mockResolvedValueOnce(jsonResponse(200, { accessToken: access }));
    const auth = await loadPage();
    const sentToSignIn = vi.fn();
    auth.subscribe((s) => { if (s.isHydrated && !s.isAuthenticated) sentToSignIn(); });
    await vi.advanceTimersByTimeAsync(1_000);
    await vi.waitFor(() =>
      expect(auth.getState()).toMatchObject({ accessToken: access, isAuthenticated: true, isHydrated: true, sessionCheck: null }),
    );
    expect(sentToSignIn).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('waits as long as Retry-After says, and says that it is reconnecting', async () => {
    fetchMock
      .mockImplementationOnce(answers(429, { 'Retry-After': '20' }))
      .mockResolvedValueOnce(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject({ ...STILL_ASKING, sessionCheck: 'slow' });
    await vi.advanceTimersByTimeAsync(18_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(3_000);
    await vi.waitFor(() => expect(auth.getState().isAuthenticated).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('stops after the cycle without a sign-out or a request storm, then asks again on its own', async () => {
    fetchMock.mockImplementation(answers(503));
    const auth = await loadPage();
    await vi.advanceTimersByTimeAsync(51_000);
    expect(auth.getState()).toMatchObject({ ...STILL_ASKING, sessionCheck: 'stopped' });
    expect(storage.get(MARK)).toBe('user-a:o1');
    const asked = fetchMock.mock.calls.length;
    expect(asked).toBeLessThanOrEqual(11);

    fetchMock.mockReset();
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    await vi.advanceTimersByTimeAsync(60_000);
    await vi.waitFor(() =>
      expect(auth.getState()).toMatchObject({ isAuthenticated: true, isHydrated: true, sessionCheck: null }),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('a server that stays down is asked a bounded number of times', async () => {
    fetchMock.mockImplementation(answers(503));
    const auth = await loadPage();
    await vi.advanceTimersByTimeAsync(20 * 60_000);
    const asked = fetchMock.mock.calls.length;
    await vi.advanceTimersByTimeAsync(60 * 60_000);
    expect(fetchMock).toHaveBeenCalledTimes(asked);
    expect(auth.getState()).toMatchObject({ ...STILL_ASKING, sessionCheck: 'stopped' });
  });

  it('"Try again" asks at once, and only after it stopped', async () => {
    fetchMock.mockImplementation(answers(429, { 'Retry-After': '60' }));
    const auth = await loadPage();
    expect(auth.getState().sessionCheck).toBe('stopped');
    fetchMock.mockReset();
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    auth.getState().retrySessionCheck();
    expect(auth.getState().sessionCheck).toBe('slow');
    auth.getState().retrySessionCheck();
    await vi.waitFor(() => expect(auth.getState().isAuthenticated).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('a refusal after the wait ends the session', async () => {
    fetchMock.mockImplementationOnce(answers(503)).mockImplementationOnce(answers(401));
    const auth = await loadPage();
    await vi.advanceTimersByTimeAsync(1_000);
    await vi.waitFor(() =>
      expect(auth.getState()).toMatchObject({ isAuthenticated: false, isHydrated: true, sessionCheck: null }),
    );
    expect(storage.has(MARK)).toBe(false);
  });

  it('a sign-out during the wait settles at once and nothing more is asked', async () => {
    fetchMock.mockImplementation(answers(503));
    const auth = await loadPage();
    auth.getState().logout();
    expect(auth.getState()).toMatchObject({ isAuthenticated: false, isHydrated: true, sessionCheck: null });
    await vi.advanceTimersByTimeAsync(120_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('another account that signs in during the wait is the one restored', async () => {
    fetchMock.mockImplementationOnce(answers(503));
    const auth = await loadPage();
    storage.set(MARK, 'user-b:o1');
    const theirs = tokenFor('user-b');
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: theirs }));
    await vi.advanceTimersByTimeAsync(1_000);
    await vi.waitFor(() => expect(auth.getState().accessToken).toBe(theirs));
    expect(storage.get(MARK)).toBe('user-b:o1');
  });

  it('the token of the account that was replaced while its refresh was out is dropped', async () => {
    let answer: (r: Response) => void = () => {};
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { answer = resolve; }));
    vi.resetModules();
    const { useAuthStore: auth } = await import('@/lib/store/auth-store');
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    storage.set(MARK, 'user-b:o1');
    const theirs = tokenFor('user-b');
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: theirs }));
    const held: Array<string | null> = [];
    auth.subscribe((s) => held.push(s.accessToken));
    answer(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    await vi.waitFor(() => expect(auth.getState().isAuthenticated).toBe(true));
    expect(held.filter(Boolean).every((token) => token === theirs)).toBe(true);
  });

  it.each(['/login/', '/sign-up', '/auth/sign-in/samlSso/success'])('the sign-in page %s asks once and shows its form', async (page) => {
    window.history.replaceState(null, '', page);
    fetchMock.mockImplementation(answers(503));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject({ isAuthenticated: false, isHydrated: true, sessionCheck: null });
    await vi.advanceTimersByTimeAsync(120_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(storage.get(MARK)).toBe('user-a:o1');
  });

  it('a sign-out on the desktop while the refresh is out drops the late token', async () => {
    storage.delete(MARK);
    electron.on = true;
    vault.token = 'desktop-refresh';
    let answer: (r: Response) => void = () => {};
    fetchMock.mockImplementationOnce(() => new Promise<Response>((resolve) => { answer = resolve; }));
    vi.resetModules();
    const { useAuthStore: auth } = await import('@/lib/store/auth-store');
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    auth.getState().logout();
    answer(jsonResponse(200, { accessToken: tokenFor('user-a'), refreshToken: 'renewed' }));
    await vi.waitFor(() => expect(auth.getState().isHydrated).toBe(true));
    await vi.advanceTimersByTimeAsync(0);
    expect(auth.getState()).toMatchObject({ accessToken: null, isAuthenticated: false });
    expect(vault.token).toBeNull();
    expect(vault.write).not.toHaveBeenCalledWith('renewed');
  });

  it('a first attempt that hangs says so after 5 s, and Log out works meanwhile', async () => {
    fetchMock.mockImplementation(() => new Promise<Response>(() => {}));
    vi.resetModules();
    const { useAuthStore: auth } = await import('@/lib/store/auth-store');
    await vi.advanceTimersByTimeAsync(4_900);
    expect(auth.getState().sessionCheck).toBeNull();
    await vi.advanceTimersByTimeAsync(200);
    expect(auth.getState()).toMatchObject({ ...STILL_ASKING, sessionCheck: 'slow' });
    auth.getState().logout();
    expect(auth.getState()).toMatchObject({ isAuthenticated: false, isHydrated: true, sessionCheck: null });
  });

  it('a refusal keeps the page for the same person only', async () => {
    window.history.replaceState(null, '', '/workspace/users?page=2');
    fetchMock.mockImplementation(answers(401));
    const auth = await loadPage();
    const { peekReturnTo } = await import('@/lib/auth/post-sign-in-return');
    expect(peekReturnTo()).toBe('/workspace/users?page=2');
    auth.getState().setTokens(tokenFor('user-b'));
    expect(peekReturnTo()).toBeNull();
  });

  it('a refusal keeps no page when the mark does not name an account', async () => {
    storage.set(MARK, 'signed-in');
    window.history.replaceState(null, '', '/workspace/users?page=2');
    fetchMock.mockImplementation(answers(401));
    await loadPage();
    const { peekReturnTo } = await import('@/lib/auth/post-sign-in-return');
    expect(peekReturnTo()).toBeNull();
  });

  it('a sign-out during the wait keeps no page, also when a guard then notes the open one', async () => {
    window.history.replaceState(null, '', '/chat/?conversationId=c1');
    fetchMock.mockImplementation(answers(503));
    const auth = await loadPage();
    const { peekReturnTo, rememberReturnTo } = await import('@/lib/auth/post-sign-in-return');
    auth.getState().logout();
    rememberReturnTo('/chat/?conversationId=c1');
    expect(peekReturnTo()).toBeNull();
  });

  it('an older build’s tokens are asked for again too', async () => {
    storage.delete(MARK);
    storage.set('jwt_refresh_token', 'legacy-refresh');
    fetchMock
      .mockImplementationOnce(answers(503))
      .mockResolvedValueOnce(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject(STILL_ASKING);
    await vi.advanceTimersByTimeAsync(1_000);
    await vi.waitFor(() => expect(auth.getState().isAuthenticated).toBe(true));
    expect(storage.has('jwt_refresh_token')).toBe(false);
  });
});

describe('moving an older build’s localStorage tokens (the migration)', () => {
  it('moves the refresh token into the cookie, then deletes both keys', async () => {
    const fresh = tokenFor('user-a');
    storage.set('jwt_access_token', tokenFor('user-a', 10));
    storage.set('jwt_refresh_token', 'legacy-refresh');
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: fresh }));
    const auth = await loadPage();
    expect(sent().headers.Authorization).toBe('Bearer legacy-refresh');
    expect(sent().headers['x-pipeshub-session']).toBe('cookie');
    expect(sent().credentials).toBe('include');
    expect(auth.getState()).toMatchObject({ accessToken: fresh, isAuthenticated: true });
    expect(storage.has('jwt_access_token')).toBe(false);
    expect(storage.has('jwt_refresh_token')).toBe(false);
    nothingSecretStored('legacy-refresh', fresh);
  });

  it('keeps a still-good old access token for this page when the server will not take the refresh token', async () => {
    const old = tokenFor('user-a');
    storage.set('jwt_access_token', old);
    storage.set('jwt_refresh_token', 'legacy-refresh');
    fetchMock.mockResolvedValueOnce(jsonResponse(401, {}));
    const auth = await loadPage();
    expect(auth.getState()).toMatchObject({ accessToken: old, isAuthenticated: true });
    expect(storage.has('jwt_refresh_token')).toBe(false);
    expect(storage.has('jwt_access_token')).toBe(false);
  });

  it('drops an expired old access token', async () => {
    storage.set('jwt_access_token', tokenFor('user-a', -60));
    const auth = await loadPage();
    expect(auth.getState().isAuthenticated).toBe(false);
    expect(storage.has('jwt_access_token')).toBe(false);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('leaves the keys for the next load when the server cannot be reached', async () => {
    storage.set('jwt_access_token', tokenFor('user-a', -60));
    storage.set('jwt_refresh_token', 'legacy-refresh');
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await loadPage();
    expect(storage.get('jwt_refresh_token')).toBe('legacy-refresh');
  });

  it('sign-out removes any old key left behind', async () => {
    const auth = await loadPage();
    storage.set('jwt_refresh_token', 'left-over');
    auth.getState().logout();
    expect(storage.has('jwt_refresh_token')).toBe(false);
  });
});

describe('the desktop app keeps its refresh token in the OS keychain', () => {
  it('a sign-in seals the refresh token through the bridge, never in localStorage', async () => {
    electron.on = true;
    fetchMock.mockResolvedValue(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    const auth = await loadPage();
    const calls = fetchMock.mock.calls.length;
    auth.getState().setTokens(tokenFor('user-a'), 'desktop-refresh');
    await vi.waitFor(() => expect(vault.write).toHaveBeenCalledWith('desktop-refresh'));
    nothingSecretStored('desktop-refresh');
    expect(fetchMock.mock.calls.length, 'the sign-in already gave the access token').toBe(calls);
  });

  it('a restart restores from the keychain with a bearer request', async () => {
    electron.on = true;
    vault.token = 'desktop-refresh';
    const access = tokenFor('user-a');
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: access }));
    const auth = await loadPage();
    expect(sent().headers.Authorization).toBe('Bearer desktop-refresh');
    expect(auth.getState().accessToken).toBe(access);
  });

  it('moves an older build’s token into the keychain and deletes the keys', async () => {
    electron.on = true;
    storage.set('jwt_refresh_token', 'legacy-refresh');
    fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    const auth = await loadPage();
    expect(vault.token).toBe('legacy-refresh');
    expect(storage.has('jwt_refresh_token')).toBe(false);
    expect(auth.getState().isAuthenticated).toBe(true);
  });

  it('sign-out clears the keychain', async () => {
    electron.on = true;
    vault.token = 'desktop-refresh';
    fetchMock.mockResolvedValue(jsonResponse(200, { accessToken: tokenFor('user-a') }));
    const auth = await loadPage();
    auth.getState().logout();
    await vi.waitFor(() => expect(vault.clear).toHaveBeenCalled());
  });
});

describe('signing in asks for the cookie', () => {
  it('the web app sends the delivery header; the desktop does not', async () => {
    const { sessionDeliveryHeaders } = await import('@/lib/auth/session-credential');
    expect(sessionDeliveryHeaders()).toEqual({ 'x-pipeshub-session': 'cookie' });
    electron.on = true;
    expect(sessionDeliveryHeaders()).toEqual({});
  });
});
