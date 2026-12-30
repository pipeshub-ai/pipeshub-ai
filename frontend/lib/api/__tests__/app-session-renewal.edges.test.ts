/** Edges of the one-time renewal through the shared client: what follows a renewal, and what a repeat carries. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';
import { installMemoryStorage, jsonResponse, jwtExpiringIn } from './sse-response';

installMemoryStorage();
installMemoryStorage('sessionStorage');
const signedOut = vi.fn();
vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: () => { signedOut(); auth.useAuthStore.getState().logout(); } };
});
vi.mock('../refresh-retry', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../refresh-retry')>()),
  REFRESH_MAX_TOTAL_WAIT_MS: 0,
  REFRESH_LAST_ASK_MS: 0,
}));
const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('./fake-api');
const { apiClient } = await import('../axios-instance');
const { oauthErrorMessage } = await import('../caught-api-error');
const { useToastStore } = await import('@/lib/store/toast-store');
const { useSetupRequiredStore } = await import('@/lib/store/setup-required-store');
const { i18n } = await import('@/lib/i18n');

const account = { userId: 'u1', orgId: 'o1' };
let n = 0;
const token = (extra = {}) => jwtExpiringIn(3600, { ...account, n: (n += 1), ...extra });
const refusal = { status: 403, data: { error: { code: 'APP_SESSION_REQUIRED', message: 'This can be done only in the PipesHub app' } } };
const fetchMock = vi.fn<typeof fetch>();
const errorToasts = () => useToastStore.getState().toasts.filter((t) => t.variant === 'error');
const PATH = '/api/v1/personal-access-tokens';
const signInAgain = () => i18n.t('apiError.appSessionSignInAgain');
const auth = (c: InternalAxiosRequestConfig) => String(AxiosHeaders.from(c.headers).get('Authorization'));

beforeEach(() => {
  fetchMock.mockReset().mockImplementation(async () => jsonResponse(200, { accessToken: token({ tokenClass: 'session' }) }));
  signedOut.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  useAuthStore.setState({ accessToken: token(), isAuthenticated: true });
  useToastStore.setState({ toasts: [] });
  for (const m of ['log', 'warn', 'error'] as const) vi.spyOn(console, m).mockImplementation(() => {});
});

describe('what the repeat carries', () => {
  it.each([
    ['JSON', { name: 'a', nested: { b: [1, 'é'] } }],
    ['a form-encoded body', new URLSearchParams({ a: '1', b: 'x y' }), 'application/x-www-form-urlencoded'],
    ['no body', undefined],
    ['bytes', new Uint8Array([1, 2, 3]).buffer],
  ])('%s, the query and the options as they were', async (_n, body, type?: string) => {
    const seen: unknown[] = [];
    apiClient.defaults.adapter = async (c) => {
      const headers = AxiosHeaders.from(c.headers);
      seen.push({ data: c.data, params: c.params, url: c.url, method: c.method, type: headers.get('Content-Type'), mine: headers.get('x-mine'), timeout: c.timeout });
      const reply = seen.length === 1 ? refusal : { status: 200, data: {} };
      const response = { ...reply, statusText: '', headers: new AxiosHeaders(), config: c };
      if (reply.status === 200) return response;
      throw new AxiosError('refused', 'ERR_BAD_REQUEST', c, null, response);
    };
    await apiClient.post(PATH, body, { params: { q: 'é' }, headers: { 'x-mine': '1', ...(type ? { 'Content-Type': type } : {}) }, timeout: 1234 });
    expect(seen).toHaveLength(2);
    expect(seen[1]).toEqual(seen[0]);
  });
});

describe('what follows a renewal', () => {
  it('a cancelled request is not repeated and shows nothing', async () => {
    const api = fakeApi({ [`POST ${PATH}`]: refusal });
    const stop = new AbortController();
    fetchMock.mockImplementationOnce(async () => {
      stop.abort();
      return jsonResponse(200, { accessToken: token({ tokenClass: 'session' }) });
    });
    // The fake adapter does not look at the signal: axios itself refuses to dispatch an aborted request.
    await expect(apiClient.post(PATH, {}, { signal: stop.signal })).rejects.toMatchObject({ type: 'REQUEST_CANCELLED' });
    expect(api.sent).toHaveLength(1);
    expect(errorToasts()).toHaveLength(0);
  });

  // None of these is sent again, so axios never gets to look at the signal.
  it.each([
    ['an upload, once the session is renewed', PATH, refusal, 'post', () => jsonResponse(200, { accessToken: token({ tokenClass: 'session' }) })],
    ['an upload, when the renewal gets no answer', PATH, refusal, 'post', () => jsonResponse(503, {})],
    ['a write answered 401, once the session is renewed', PATH, { status: 401, data: {} }, 'post', () => jsonResponse(200, { accessToken: token() })],
    ['a write answered 401, when the renewal gets no answer', PATH, { status: 401, data: {} }, 'post', () => jsonResponse(503, {})],
  ] as const)('a stopped request is cancelled quietly: %s', async (_n, path, reply, method, renewal) => {
    const api = fakeApi({ [`POST ${path}`]: reply });
    const stop = new AbortController();
    fetchMock.mockImplementation(async () => { stop.abort(); return renewal(); });
    await expect(apiClient[method](path, new FormData(), { signal: stop.signal, headers: { 'Content-Type': 'multipart/form-data' } }))
      .rejects.toMatchObject({ type: 'REQUEST_CANCELLED' });
    expect(api.sent).toHaveLength(1);
    expect(errorToasts()).toHaveLength(0);
    // The renewal is everybody's: stopping one request does not stop it.
    expect(fetchMock).toHaveBeenCalled();
    expect(useAuthStore.getState().accessToken).not.toBeNull();
  });

  it('a request stopped while an expired session is renewed is cancelled, not told the session cannot be checked', async () => {
    const api = fakeApi({ [`POST ${PATH}`]: { status: 200, data: {} } });
    useAuthStore.setState({ accessToken: jwtExpiringIn(-60, account), isAuthenticated: true });
    const stop = new AbortController();
    fetchMock.mockImplementation(async () => { stop.abort(); return jsonResponse(503, {}); });
    await expect(apiClient.post(PATH, {}, { signal: stop.signal })).rejects.toMatchObject({ type: 'REQUEST_CANCELLED' });
    expect(api.sent).toHaveLength(0);
    expect(errorToasts()).toHaveLength(0);
  });

  it('another refusal of the repeat is shown once, in the server\'s words', async () => {
    fakeApi({ [`POST ${PATH}`]: [refusal, { status: 400, data: { error: { code: 'HTTP_BAD_REQUEST', message: 'Name is taken' } } }] });
    await expect(apiClient.post(PATH, {})).rejects.toMatchObject({ statusCode: 400, message: 'Name is taken' });
    expect(errorToasts()).toHaveLength(1);
  });

  it('a repeat refused for missing setup opens the setup card, with no toast', async () => {
    useSetupRequiredStore.setState(useSetupRequiredStore.getInitialState(), true);
    fakeApi({ [`POST ${PATH}`]: [refusal, { status: 409, data: { error: { code: 'SETUP_REQUIRED', message: 'x', details: { missing: ['smtp'] } } } }] });
    await expect(apiClient.post(PATH, {})).rejects.toMatchObject({ code: 'SETUP_REQUIRED' });
    expect(errorToasts()).toHaveLength(0);
    expect(JSON.stringify(useSetupRequiredStore.getState())).toContain('smtp');
  });

  it('a session the server ends at the repeat signs out once and drops the request', async () => {
    const api = fakeApi({ [`POST ${PATH}`]: [refusal, { status: 401, data: { error: { code: 'HTTP_UNAUTHORIZED', message: 'Session expired, please login again' } } }] });
    const settled = vi.fn();
    apiClient.post(PATH, {}).then(settled, settled);
    await vi.waitFor(() => expect(signedOut).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 10));
    expect(settled).not.toHaveBeenCalled();
    expect(api.sent).toHaveLength(2);
  });

  it('a POST whose repeat gets a 401 is not sent a third time', async () => {
    const api = fakeApi({ [`POST ${PATH}`]: [refusal, { status: 401, data: {} }] });
    await expect(apiClient.post(PATH, {})).rejects.toMatchObject({ statusCode: 401 });
    expect(api.sent).toHaveLength(2);
  });

  // Two sends answer this refusal; the third is the 401 replay every GET has, which knows nothing of the code.
  it('a GET whose repeat gets a 401 is replayed at most once more, and then refused', async () => {
    const api = fakeApi({ [`GET ${PATH}`]: [refusal, { status: 401, data: {} }, refusal] });
    await expect(apiClient.get(PATH)).rejects.toMatchObject({ statusCode: 403, message: signInAgain() });
    expect(api.sent).toHaveLength(3);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('a caller that hides toasts still gets the words to show', async () => {
    fakeApi({ [`POST ${PATH}`]: refusal });
    const err: unknown = await apiClient.post(PATH, {}, { suppressErrorToast: true }).catch((e: unknown) => e);
    expect(errorToasts()).toHaveLength(0);
    expect(oauthErrorMessage(err, 'fallback')).toBe(signInAgain());
  });

  it('a refusal read as bytes renews too', async () => {
    const bytes = new TextEncoder().encode(JSON.stringify(refusal.data)).buffer;
    const tokens: string[] = [];
    fakeApi({ [`GET ${PATH}`]: (c) => (tokens.push(auth(c)) === 1 ? { status: 403, data: bytes } : { status: 200, data: {} }) });
    await apiClient.get(PATH, { responseType: 'arraybuffer' });
    expect(new Set(tokens).size).toBe(2);
  });
});

describe('a page that holds another account by the time the refusal arrives', () => {
  it.each([
    ['another person', { userId: 'u2', orgId: 'o1' }],
    ['another workspace', { userId: 'u1', orgId: 'o2' }],
  ])('%s: neither renewed nor repeated', async (_n, other) => {
    let answer!: () => void;
    const held = new Promise<void>((r) => (answer = r));
    const api = fakeApi({ [`POST ${PATH}`]: async () => (await held, refusal) });
    const call = apiClient.post(PATH, {});
    await vi.waitFor(() => expect(api.sent).toHaveLength(1));
    useAuthStore.getState().setAccessToken(jwtExpiringIn(3600, { ...other, tokenClass: 'session' }));
    answer();
    await expect(call).rejects.toMatchObject({ type: 'REQUEST_CANCELLED' });
    expect(api.sent).toHaveLength(1);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(errorToasts()).toHaveLength(0);
  });
});

describe('a renewal that does not help', () => {
  it('a request that is not an upload is still renewed when the token a renewal gave is refused', async () => {
    const api = fakeApi({ [`POST ${PATH}`]: refusal });
    await expect(apiClient.post(PATH, new FormData(), { headers: { 'Content-Type': 'multipart/form-data' } })).rejects.toBeDefined();
    await expect(apiClient.post(PATH, {})).rejects.toMatchObject({ message: signInAgain() });
    expect(api.sent).toHaveLength(3);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  // Each try is a new request, so the client remembers which token a renewal gave.
  it('an upload refused again on the renewed session says to sign in again', async () => {
    fakeApi({ [`POST ${PATH}`]: refusal });
    const upload = () => apiClient.post(PATH, new FormData(), { headers: { 'Content-Type': 'multipart/form-data' } }).catch((e: { message: string }) => e.message);
    expect(await upload()).toBe(i18n.t('apiError.appSessionRenewed'));
    expect(await upload()).toBe(signInAgain());
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('a stream body is read once, so it is not sent again', async () => {
    const api = fakeApi({ [`POST ${PATH}`]: [refusal, { status: 200, data: {} }] });
    const body = new ReadableStream({ start: (c) => c.close() });
    // The fake adapter parses string bodies only, so the stream arrives as it is.
    await expect(apiClient.post(PATH, body)).rejects.toMatchObject({ message: i18n.t('apiError.appSessionRenewed') });
    expect(api.sent).toHaveLength(1);
  });

  it('a page left with no token after the renewal repeats nothing', async () => {
    const api = fakeApi({ [`POST ${PATH}`]: refusal });
    const renewed = token({ tokenClass: 'session' });
    fetchMock.mockImplementationOnce(async () => jsonResponse(200, { accessToken: renewed }));
    const stop = useAuthStore.subscribe((state) => {
      if (state.accessToken === renewed) queueMicrotask(() => useAuthStore.setState({ accessToken: null }));
    });
    await expect(apiClient.post(PATH, {})).rejects.toMatchObject({ statusCode: 403 });
    stop();
    expect(api.sent).toHaveLength(1);
  });
});

/** Signs out in the step after `at` is first reached: where an `await` would let it in. */
const signOutNext = () => queueMicrotask(() => useAuthStore.getState().logout());
const toastsAfterSignOut = () => {
  const late: string[] = [];
  const stop = useToastStore.subscribe((state, before) => {
    if (state.toasts.length > before.toasts.length && !useAuthStore.getState().accessToken) late.push(state.toasts.at(-1)!.title);
  });
  return { late, stop };
};

describe('a sign-out right after a failure arrived', () => {
  // A spy on a spy would call itself.
  afterEach(() => vi.restoreAllMocks());

  it.each([400, 403, 500])('a %s with nothing to renew is delivered before the sign-out can happen', async (status) => {
    apiClient.defaults.adapter = async (config) => {
      let data: unknown = { error: { code: 'HTTP_ERROR', message: 'Name is taken' } };
      // Armed once the client has decoded the body: the reads of `status` after that are its own.
      let armed = false;
      const response = {
        get status() {
          if (armed) { armed = false; signOutNext(); }
          return status;
        },
        get data() { return data; },
        set data(value) { data = value; armed = true; },
        statusText: '',
        headers: new AxiosHeaders(),
        config,
      };
      throw new AxiosError('refused', 'ERR_BAD_REQUEST', config, null, response);
    };
    const toasts = toastsAfterSignOut();
    const failed = vi.fn();
    apiClient.post(PATH, {}).catch(failed);
    await new Promise((r) => setTimeout(r, 10));
    toasts.stop();
    expect(failed).toHaveBeenCalledTimes(1);
    expect(failed.mock.calls[0][0]).toMatchObject({ statusCode: status });
    expect(useAuthStore.getState().accessToken).toBeNull();
    expect(toasts.late).toEqual([]);
  });

  it.each([
    ['an upload, renewed and to be tried again', 'apiError.appSessionRenewed', () => new FormData()],
    ['a request refused twice', 'apiError.appSessionSignInAgain', () => ({})],
  ])('%s: nothing is shown and the caller hears nothing', async (_n, key, body) => {
    fakeApi({ [`POST ${PATH}`]: refusal });
    const t = i18n.t.bind(i18n);
    vi.spyOn(i18n, 't').mockImplementation(((k: string, o?: never) => {
      if (k === key) signOutNext();
      return t(k, o);
    }) as typeof i18n.t);
    const toasts = toastsAfterSignOut();
    const settled = vi.fn();
    apiClient.post(PATH, body(), body() instanceof FormData ? { headers: { 'Content-Type': 'multipart/form-data' } } : {}).then(settled, settled);
    await new Promise((r) => setTimeout(r, 30));
    toasts.stop();
    expect(useAuthStore.getState().accessToken).toBeNull();
    expect(settled).not.toHaveBeenCalled();
    expect(toasts.late).toEqual([]);
  });
});
