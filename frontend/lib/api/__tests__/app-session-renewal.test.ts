/**
 * A session signed in before the server started telling an app session apart is refused with
 * `403 APP_SESSION_REQUIRED` on the actions only the app may take. The API client renews it once, with
 * the ordinary refresh, and repeats the request once. The server is faked at the axios adapter and the
 * refresh and stream calls at `fetch`; the fake runs its handler only for a token the refresh issued,
 * as the server's guard runs before the handler.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';
import deDE from '@/lib/i18n/locales/de-DE.json';
import { installMemoryStorage, jsonResponse, jwtExpiringIn } from './sse-response';
import type { FakeReply } from './fake-api';

installMemoryStorage();
installMemoryStorage('sessionStorage');

const logoutAndRedirect = vi.fn();
vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return {
    useAuthStore: auth.useAuthStore,
    logoutAndRedirect: () => {
      logoutAndRedirect();
      auth.useAuthStore.getState().logout();
    },
  };
});

// One attempt per refresh here; the retry cycle has its own tests.
vi.mock('../refresh-retry', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../refresh-retry')>()),
  REFRESH_MAX_TOTAL_WAIT_MS: 0,
  REFRESH_LAST_ASK_MS: 0,
}));

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('./fake-api');
const { apiClient } = await import('../axios-instance');
const { ErrorType } = await import('../api-error');
const { REFRESH_TOKEN_ENDPOINT } = await import('../token-refresh');
const { streamSSERequest, streamSSEUpload } = await import('../streaming');
const { useToastStore } = await import('@/lib/store/toast-store');
const { i18n } = await import('@/lib/i18n');

const account = { userId: 'u1', orgId: 'o1' };
/** A token from before the update: no `tokenClass` claim. */
const oldToken = () => jwtExpiringIn(3600, { ...account, n: 'old' });
const sessionToken = (n = 'new') => jwtExpiringIn(3600, { ...account, tokenClass: 'session', n });

const bearer = (config: InternalAxiosRequestConfig) => AxiosHeaders.from(config.headers).get('Authorization') as string;
const claimsOf = (header: string) =>
  JSON.parse(atob(header.split('.')[1].replace(/-/g, '+').replace(/_/g, '/'))) as { tokenClass?: string };

const refusal = {
  status: 403,
  data: { error: { code: 'APP_SESSION_REQUIRED', message: 'This can be done only in the PipesHub app' } },
};

/** A route behind the app-session guard: `ran` counts what reached the handler. */
function guarded() {
  const route = {
    ran: 0,
    reply: (config: InternalAxiosRequestConfig): FakeReply => {
      if (claimsOf(bearer(config)).tokenClass !== 'session') return refusal;
      route.ran += 1;
      return { status: 200, data: { ok: true } };
    },
  };
  return route;
}

const fetchMock = vi.fn<typeof fetch>();
const refreshCalls = () => fetchMock.mock.calls.filter(([url]) => String(url).endsWith(REFRESH_TOKEN_ENDPOINT));
const refreshIssues = (token: string) => fetchMock.mockResolvedValueOnce(jsonResponse(200, { accessToken: token }));
const errorToasts = () => useToastStore.getState().toasts.filter((t) => t.variant === 'error');
const toastText = () => errorToasts().map((t) => `${t.title} ${t.description ?? ''}`).join('\n');

const PATS = '/api/v1/personal-access-tokens';

beforeEach(() => {
  fetchMock.mockReset();
  logoutAndRedirect.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  useAuthStore.setState({ accessToken: oldToken(), isAuthenticated: true });
  useToastStore.setState({ toasts: [] });
  vi.spyOn(console, 'log').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  vi.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('a session from before the update', () => {
  it('renews once and repeats a refused POST once; the handler runs once', async () => {
    const route = guarded();
    const api = fakeApi({ [`POST ${PATS}`]: route.reply });
    const fresh = sessionToken();
    refreshIssues(fresh);

    const { data } = await apiClient.post(PATS, { name: 'ci' });

    expect(data).toEqual({ ok: true });
    expect(route.ran).toBe(1);
    expect(refreshCalls()).toHaveLength(1);
    expect(api.sent.map((r) => r.body)).toEqual([{ name: 'ci' }, { name: 'ci' }]);
    expect(bearer(api.sent[1].config)).toBe(`Bearer ${fresh}`);
    expect(errorToasts()).toHaveLength(0);
  });

  it('says to sign in again when the renewed session is refused too, and tries no third time', async () => {
    const api = fakeApi({ [`POST ${PATS}`]: refusal });
    refreshIssues(sessionToken());

    await expect(apiClient.post(PATS, {})).rejects.toMatchObject({
      type: ErrorType.AUTHORIZATION_ERROR,
      statusCode: 403,
      code: 'APP_SESSION_REQUIRED',
      message: i18n.t('apiError.appSessionSignInAgain'),
    });

    expect(api.sent).toHaveLength(2);
    expect(refreshCalls()).toHaveLength(1);
    expect(toastText()).toContain(i18n.t('apiError.appSessionSignInAgain'));
    expect(errorToasts()).toHaveLength(1);
    expect(logoutAndRedirect).not.toHaveBeenCalled();
  });

  it('says it in the person\'s language', async () => {
    const before = i18n.language;
    await i18n.changeLanguage('de-DE');
    try {
      fakeApi({ [`POST ${PATS}`]: refusal });
      refreshIssues(sessionToken());
      await expect(apiClient.post(PATS, {})).rejects.toMatchObject({
        message: deDE.apiError.appSessionSignInAgain,
      });
    } finally {
      await i18n.changeLanguage(before);
    }
  });

  it('renews once for ten requests refused at once', async () => {
    const route = guarded();
    const api = fakeApi({ [`POST ${PATS}`]: route.reply });
    let answer!: (r: Response) => void;
    fetchMock.mockReturnValueOnce(new Promise((r) => (answer = r)));

    const calls = Array.from({ length: 10 }, (_, i) => apiClient.post(PATS, { i }));
    await vi.waitFor(() => expect(api.sent).toHaveLength(10));
    answer(jsonResponse(200, { accessToken: sessionToken() }));
    await Promise.all(calls);

    expect(refreshCalls()).toHaveLength(1);
    expect(route.ran).toBe(10);
    expect(api.sent).toHaveLength(20);
  });

  it('uses a token renewed while the request was out, without renewing again', async () => {
    const route = guarded();
    let release!: () => void;
    const held = new Promise<void>((r) => (release = r));
    const api = fakeApi({
      [`POST ${PATS}`]: async (config) => {
        const reply = route.reply(config);
        if (reply.status === 403) await held;
        return reply;
      },
    });

    const call = apiClient.post(PATS, {});
    await vi.waitFor(() => expect(api.sent).toHaveLength(1));
    useAuthStore.getState().setAccessToken(sessionToken('by the timer'));
    release();
    await call;

    expect(refreshCalls()).toHaveLength(0);
    expect(route.ran).toBe(1);
  });
});

describe('what renewal leaves alone', () => {
  it.each([
    ['another code', { error: { code: 'HTTP_FORBIDDEN', message: 'Admin access required' } }],
    ['no code', { message: 'Admin access required' }],
    ['the reason in words only', { error: 'APP_SESSION_REQUIRED' }],
  ])('a 403 with %s is shown as it is', async (_name, data) => {
    const api = fakeApi({ [`POST ${PATS}`]: { status: 403, data } });

    await expect(apiClient.post(PATS, {})).rejects.toMatchObject({ statusCode: 403 });

    expect(api.sent).toHaveLength(1);
    expect(refreshCalls()).toHaveLength(0);
    expect(errorToasts()).toHaveLength(1);
  });

  it('the same code on another status renews nothing', async () => {
    const api = fakeApi({ [`POST ${PATS}`]: { ...refusal, status: 409 } });
    await expect(apiClient.post(PATS, {})).rejects.toMatchObject({ statusCode: 409 });
    expect(api.sent).toHaveLength(1);
    expect(refreshCalls()).toHaveLength(0);
  });

  it('a refresh with no answer says the session cannot be checked, in the person\'s language', async () => {
    const api = fakeApi({ [`POST ${PATS}`]: refusal });
    fetchMock.mockResolvedValueOnce(jsonResponse(500, {}));

    await expect(apiClient.post(PATS, {})).rejects.toMatchObject({
      type: ErrorType.SERVER_ERROR,
      statusCode: 503,
      message: i18n.t('errorToast.sessionUnavailable'),
    });

    expect(api.sent).toHaveLength(1);
    expect(toastText()).not.toContain('PipesHub app');
    expect(logoutAndRedirect).not.toHaveBeenCalled();
  });

  it('a refused refresh signs out, as any refused refresh does, and repeats nothing', async () => {
    const api = fakeApi({ [`POST ${PATS}`]: refusal });
    fetchMock.mockResolvedValueOnce(jsonResponse(401, {}));

    void apiClient.post(PATS, {});

    await vi.waitFor(() => expect(logoutAndRedirect).toHaveBeenCalledTimes(1));
    expect(api.sent).toHaveLength(1);
    expect(errorToasts()).toHaveLength(0);
  });

  it('does not repeat as another account', async () => {
    const assign = vi.fn();
    vi.stubGlobal('location', { ...window.location, assign });
    const api = fakeApi({ [`POST ${PATS}`]: refusal });
    refreshIssues(jwtExpiringIn(3600, { userId: 'u2', orgId: 'o1', tokenClass: 'session' }));

    await expect(apiClient.post(PATS, {})).rejects.toMatchObject({ type: ErrorType.REQUEST_CANCELLED });

    expect(api.sent).toHaveLength(1);
  });

  it('a request already repeated after a 401 is not renewed a second time', async () => {
    const api = fakeApi({ 'GET /api/v1/org/magic-links': [{ status: 401 }, refusal] });
    refreshIssues(sessionToken());

    await expect(apiClient.get('/api/v1/org/magic-links')).rejects.toMatchObject({ statusCode: 403 });

    expect(api.sent).toHaveLength(2);
    expect(refreshCalls()).toHaveLength(1);
  });
});

describe('bodies that are not repeated', () => {
  const UPLOAD = '/api/v1/users/bulk/invite/upload';

  it.each([
    ['a form with a file', () => {
      const form = new FormData();
      form.append('file', new Blob(['a@example.com']), 'people.csv');
      return form;
    }],
    ['a blob', () => new Blob(['a@example.com'])],
  ])('%s: the session is renewed and the person asked to try again', async (_name, body) => {
    const route = guarded();
    const api = fakeApi({ [`POST ${UPLOAD}`]: route.reply });
    // The fake parses a string body as JSON; these are not strings.
    refreshIssues(sessionToken());

    await expect(
      apiClient.post(UPLOAD, body(), { headers: { 'Content-Type': 'multipart/form-data' } }),
    ).rejects.toMatchObject({ type: ErrorType.CONFLICT, statusCode: 403, message: i18n.t('apiError.appSessionRenewed') });

    expect(api.sent).toHaveLength(1);
    expect(route.ran).toBe(0);
    expect(refreshCalls()).toHaveLength(1);
    expect(toastText()).toContain(i18n.t('apiError.appSessionRenewed'));
    expect(toastText()).toContain(i18n.t('errorToast.actionRequired'));
    expect(toastText()).not.toContain(i18n.t('errorToast.accessDenied'));

    // The next try goes through on the renewed session.
    await apiClient.post(UPLOAD, body(), { headers: { 'Content-Type': 'multipart/form-data' } });
    expect(route.ran).toBe(1);
  });

  it('a refused stream is not repeated', async () => {
    fetchMock.mockResolvedValue(jsonResponse(403, refusal.data));
    const onError = vi.fn();

    await streamSSERequest('/api/v1/conversations/stream', {}, { onEvent: vi.fn(), onError });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledTimes(1);
  });

  it('a refused streamed upload is not repeated', async () => {
    fetchMock.mockResolvedValue(jsonResponse(403, refusal.data));
    const onError = vi.fn();

    await streamSSEUpload('/api/v1/knowledgeBase/kb1/upload', new FormData(), { onEvent: vi.fn(), onError });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onError).toHaveBeenCalledTimes(1);
  });
});

describe('the desktop app', () => {
  it('renews with the token the keychain holds, and repeats once', async () => {
    const desktop = window as unknown as { electronAPI?: unknown };
    let held = 'sealed-refresh-token';
    desktop.electronAPI = {
      isElectron: true,
      session: {
        readRefreshToken: async () => held,
        writeRefreshToken: async (token: string) => {
          held = token;
          return true;
        },
        clearRefreshToken: async () => true,
      },
    };
    try {
      const route = guarded();
      fakeApi({ [`POST ${PATS}`]: route.reply });
      fetchMock.mockResolvedValueOnce(
        jsonResponse(200, { accessToken: sessionToken(), refreshToken: 'next-refresh-token' }),
      );

      await apiClient.post(PATS, {});

      const init = refreshCalls()[0][1] as RequestInit;
      expect((init.headers as Record<string, string>).Authorization).toBe('Bearer sealed-refresh-token');
      expect(held).toBe('next-refresh-token');
      expect(route.ran).toBe(1);
    } finally {
      delete desktop.electronAPI;
    }
  });
});
