/** The desktop's local mode: a refresh waits for this launch's server, and the session can end while it waits. */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { installMemoryStorage, jsonResponse } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();
installMemoryStorage('sessionStorage');

(window as unknown as { electronAPI?: unknown }).electronAPI = {
  isElectron: true,
  session: { readRefreshToken: async () => 'sealed', writeRefreshToken: async () => true, clearRefreshToken: async () => true },
};
const { setLocalModeApiBaseUrl } = await import('@/lib/electron/api-base-url-storage');
const ready = () => setLocalModeApiBaseUrl('http://127.0.0.1:41000');
const { abandonSessionRequests, requestAccessToken } = await import('@/lib/auth/session-credential');
const { REFRESH_ATTEMPT_TIMEOUT_MS } = await import('@/lib/api/refresh-retry');
const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
  fetchMock.mockReset().mockImplementation(async () => jsonResponse(200, { accessToken: 'new' }));
  vi.stubGlobal('fetch', fetchMock);
  window.localStorage.setItem('PIPESHUB_API_BASE_URL', 'http://saved.test');
  setLocalModeApiBaseUrl(null);
});

afterEach(() => {
  vi.useRealTimers();
});

it('gives up when the server does not start, and sends nothing; the next attempt works once it has', async () => {
  vi.useFakeTimers();
  const answer = requestAccessToken();
  await vi.advanceTimersByTimeAsync(REFRESH_ATTEMPT_TIMEOUT_MS);
  expect(await answer).toEqual({ outcome: 'unreachable' });
  expect(fetchMock).not.toHaveBeenCalled();
  ready();
  expect((await requestAccessToken()).outcome).toBe('issued');
  expect(String(fetchMock.mock.calls[0][0])).toContain('http://127.0.0.1:41000/');
});

it('a sign-out ends the wait at once', async () => {
  const answer = requestAccessToken();
  await new Promise((resolve) => setTimeout(resolve, 0));
  abandonSessionRequests();
  expect((await answer).outcome).toBe('unreachable');
  expect(fetchMock).not.toHaveBeenCalled();
});

it('sends nothing when the person signed out while the refresh waited for the server', async () => {
  const answer = requestAccessToken();
  await new Promise((resolve) => setTimeout(resolve, 0));
  abandonSessionRequests();
  ready();
  expect((await answer).outcome).toBe('unreachable');
  expect(fetchMock).not.toHaveBeenCalled();
});

it('sends the refresh once the server is ready when the session is the same', async () => {
  const answer = requestAccessToken();
  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(fetchMock).not.toHaveBeenCalled();
  ready();
  expect((await answer).outcome).toBe('issued');
  expect(fetchMock).toHaveBeenCalledTimes(1);
});
