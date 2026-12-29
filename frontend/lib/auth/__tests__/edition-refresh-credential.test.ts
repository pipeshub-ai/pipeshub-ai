/**
 * The edition seam on the refresh call (ADR-WEB-02): an edition whose web app keeps its own session names the
 * credential the shared refresh sends, ahead of the cookie and the desktop keychain; unset, nothing changes.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { REFRESH_ATTEMPT_TIMEOUT_MS } from '@/lib/api/refresh-retry';
import { jsonResponse } from '@/lib/api/__tests__/sse-response';

const electron = { on: false };
vi.mock('@/lib/electron', () => ({
  isElectron: () => electron.on,
  applyElectronOverrides: (c: unknown) => c,
  getElectronApiBaseUrl: () => 'http://server.test',
}));

const { abandonSessionRequests, installEditionRefreshCredential, keepRefreshToken, requestAccessToken } =
  await import('@/lib/auth/session-credential');

const fetchMock = vi.fn<typeof fetch>();
const sent = (i = 0) => fetchMock.mock.calls[i]![1] as RequestInit & { headers: Record<string, string> };

describe('edition refresh credential', () => {
  afterEach(() => {
    installEditionRefreshCredential(null);
    electron.on = false;
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
    fetchMock.mockReset();
  });

  it("sends the edition's headers instead of the cookie", async () => {
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(200, { accessToken: 'new-access' })));
    installEditionRefreshCredential(() => ({ Authorization: 'Bearer workspace-refresh' }));

    expect(await requestAccessToken()).toEqual({ outcome: 'issued', accessToken: 'new-access' });
    expect(sent().headers.Authorization).toBe('Bearer workspace-refresh');
  });

  it("an edition that names its org's cookie is answered from it and needs no keeper", async () => {
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(200, { accessToken: 'new-access' })));
    installEditionRefreshCredential(() => ({ 'x-pipeshub-session': 'cookie', 'x-pipeshub-session-org': 'org-a' }));

    expect(await requestAccessToken()).toEqual({ outcome: 'issued', accessToken: 'new-access' });
    expect(sent().credentials).toBe('include');
    expect(sent().headers['x-pipeshub-session-org']).toBe('org-a');
    expect(sent().headers.Authorization).toBeUndefined();
  });

  it('wins over the desktop keychain', async () => {
    electron.on = true;
    const readRefreshToken = vi.fn(async () => 'keychain-refresh');
    vi.stubGlobal('window', { ...window, electronAPI: { session: { readRefreshToken } } });
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(200, { accessToken: 'new-access' })));
    installEditionRefreshCredential(() => ({ Authorization: 'Bearer workspace-refresh' }));

    await requestAccessToken();
    expect(readRefreshToken).not.toHaveBeenCalled();
    expect(sent().headers.Authorization).toBe('Bearer workspace-refresh');
  });

  it('hands over what the server said when it ended the session, and nothing otherwise', async () => {
    const refused = vi.fn();
    const error = { code: 'HTTP_UNAUTHORIZED', message: 'Your account is on hold', reasonCode: 'ACCOUNT_REFUSED' };
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(503, { error })));
    installEditionRefreshCredential(() => ({ Authorization: 'Bearer workspace-refresh' }), null, refused);
    await requestAccessToken();
    expect(refused).not.toHaveBeenCalled();

    fetchMock.mockResolvedValue(jsonResponse(401, { error }));
    expect(await requestAccessToken()).toEqual({ outcome: 'refused' });
    expect(refused).toHaveBeenCalledExactlyOnceWith(error);

    fetchMock.mockResolvedValue(new Response('<html>', { status: 401 }));
    expect(await requestAccessToken()).toEqual({ outcome: 'refused' });
    expect(refused).toHaveBeenCalledTimes(1);
  });

  it.each([401, 403])('is still refused on a %i when the reader of the reason throws', async (status) => {
    const logged = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const failure = new Error('reader failed');
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(status, { error: { code: 'HTTP_FORBIDDEN' } })));
    installEditionRefreshCredential(() => ({ Authorization: 'Bearer workspace-refresh' }), null, () => {
      throw failure;
    });
    expect(await requestAccessToken()).toEqual({ outcome: 'refused' });
    expect(logged).toHaveBeenCalledExactlyOnceWith(expect.any(String), failure);
  });

  it('logs a reader that rejects, without waiting for it', async () => {
    const logged = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const failure = new Error('reader failed');
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(401, { error: { code: 'HTTP_UNAUTHORIZED' } })));
    let reject: (reason: Error) => void = () => undefined;
    installEditionRefreshCredential(
      () => ({ Authorization: 'Bearer workspace-refresh' }),
      null,
      () => new Promise<void>((_, fail) => (reject = fail)),
    );
    expect(await requestAccessToken()).toEqual({ outcome: 'refused' });
    reject(failure);
    await vi.waitFor(() => expect(logged).toHaveBeenCalledExactlyOnceWith(expect.any(String), failure));
  });

  it('says nothing to the reader when the session changed while the headers were being read', async () => {
    const refused = vi.fn();
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(401, { error: { code: 'HTTP_UNAUTHORIZED' } })));
    installEditionRefreshCredential(
      async () => {
        abandonSessionRequests();
        return { Authorization: 'Bearer earlier-session' };
      },
      null,
      refused,
    );
    expect(await requestAccessToken()).toEqual({ outcome: 'refused' });
    expect(refused).not.toHaveBeenCalled();
  });

  it('says nothing to the reader when a token the page was handed is refused', async () => {
    const refused = vi.fn();
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(401, { error: { code: 'HTTP_UNAUTHORIZED' } })));
    installEditionRefreshCredential(() => ({ Authorization: 'Bearer workspace-refresh' }), null, refused);
    expect(await keepRefreshToken('handed-over')).toEqual({ outcome: 'refused' });
    expect(refused).not.toHaveBeenCalled();
  });

  it('does not read the body of a 401 when nothing asks for the reason', async () => {
    const response = jsonResponse(401, {});
    const read = vi.spyOn(response, 'json');
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(response));
    installEditionRefreshCredential(() => ({ Authorization: 'Bearer workspace-refresh' }));
    expect(await requestAccessToken()).toEqual({ outcome: 'refused' });
    expect(read).not.toHaveBeenCalled();
  });

  it('is still refused when the body of a 401 stalls, once the attempt is cut off', async () => {
    vi.useFakeTimers();
    const refused = vi.fn();
    fetchMock.mockImplementation((_url: string, init: RequestInit) => {
      // As a browser does: aborting the request fails a body read that is still waiting.
      const response = jsonResponse(401, {});
      vi.spyOn(response, 'json').mockImplementation(
        () => new Promise((_resolve, reject) => init.signal?.addEventListener('abort', () => reject(new Error('aborted')))),
      );
      return Promise.resolve(response);
    });
    vi.stubGlobal('fetch', fetchMock);
    installEditionRefreshCredential(() => ({ Authorization: 'Bearer workspace-refresh' }), null, refused);
    const answer = requestAccessToken();
    await vi.advanceTimersByTimeAsync(REFRESH_ATTEMPT_TIMEOUT_MS);
    expect(await answer).toEqual({ outcome: 'refused' });
    expect(refused).not.toHaveBeenCalled();
  });

  it('is refused without a request when the edition holds no session', async () => {
    vi.stubGlobal('fetch', fetchMock);
    installEditionRefreshCredential(() => null);

    expect(await requestAccessToken()).toEqual({ outcome: 'refused' });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('unset, the web app sends its cookie', async () => {
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(200, { accessToken: 'new-access' })));

    await requestAccessToken();
    expect(sent().credentials).toBe('include');
    expect(sent().headers.Authorization).toBeUndefined();
  });

  // R43AUTH-FU-1 (ADR-WEB-02 D9): the server replaces the refresh token on every refresh; the edition keeps it.
  it('hands the edition the replacement refresh token, and sends it on the next refresh', async () => {
    let stored = 'workspace-refresh-1';
    const keep = vi.fn(async (token: string) => {
      stored = token;
    });
    vi.stubGlobal(
      'fetch',
      fetchMock
        .mockResolvedValueOnce(jsonResponse(200, { accessToken: 'a1', refreshToken: 'workspace-refresh-2' }))
        .mockResolvedValueOnce(jsonResponse(200, { accessToken: 'a2', refreshToken: 'workspace-refresh-3' })),
    );
    installEditionRefreshCredential(() => ({ Authorization: `Bearer ${stored}` }), keep);

    expect(await requestAccessToken()).toMatchObject({ outcome: 'issued', accessToken: 'a1' });
    expect(keep).toHaveBeenCalledWith('workspace-refresh-2');
    await requestAccessToken();
    expect(sent(1).headers.Authorization).toBe('Bearer workspace-refresh-2');
    expect(stored).toBe('workspace-refresh-3');
  });

  it('two refreshes at once read the credential one after the other, after the first kept its replacement', async () => {
    const tails: Promise<unknown>[] = [];
    Object.defineProperty(navigator, 'locks', {
      configurable: true,
      value: {
        request: (_n: string, _o: unknown, work: () => Promise<unknown>) => {
          const run = (tails.at(-1) ?? Promise.resolve()).then(work);
          tails.push(run.catch(() => undefined));
          return run;
        },
      },
    });
    let stored = 't0';
    let n = 0;
    vi.stubGlobal(
      'fetch',
      fetchMock.mockImplementation(async () => {
        n += 1;
        return jsonResponse(200, { accessToken: `a${n}`, refreshToken: `t${n}` });
      }),
    );
    installEditionRefreshCredential(() => ({ Authorization: `Bearer ${stored}` }), (t) => {
      stored = t;
    });
    await Promise.all([requestAccessToken(), requestAccessToken()]);
    expect([sent(0).headers.Authorization, sent(1).headers.Authorization]).toEqual(['Bearer t0', 'Bearer t1']);
    delete (navigator as unknown as { locks?: unknown }).locks;
  });

  it('an edition may answer its credential later (a desktop edition reading its keyed vault); a failed read sends nothing', async () => {
    vi.stubGlobal('fetch', fetchMock.mockResolvedValue(jsonResponse(200, { accessToken: 'new-access' })));
    installEditionRefreshCredential(async () => ({ Authorization: 'Bearer from-the-vault' }));
    expect(await requestAccessToken()).toEqual({ outcome: 'issued', accessToken: 'new-access' });
    expect(sent().headers.Authorization).toBe('Bearer from-the-vault');

    fetchMock.mockClear();
    installEditionRefreshCredential(async () => {
      throw new Error('the keychain is locked');
    });
    expect(await requestAccessToken()).toEqual({ outcome: 'unreachable' });
    installEditionRefreshCredential(async () => null);
    expect(await requestAccessToken()).toEqual({ outcome: 'refused' });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
