/** The desktop's local mode: a refresh waits for this launch's server, and the session can end while it waits. */
import { beforeEach, expect, it, vi } from 'vitest';
import { installMemoryStorage, jsonResponse } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();
installMemoryStorage('sessionStorage');

let ready: () => void = () => {};
vi.mock('@/lib/electron/api-base-url-storage', async (original) => ({
  ...(await original<typeof import('@/lib/electron/api-base-url-storage')>()),
  whenApiBaseUrlReady: () => new Promise<void>((resolve) => { ready = resolve; }),
}));

const { abandonSessionRequests, requestAccessToken } = await import('@/lib/auth/session-credential');
const fetchMock = vi.fn<typeof fetch>();

beforeEach(() => {
  fetchMock.mockReset().mockImplementation(async () => jsonResponse(200, { accessToken: 'new' }));
  vi.stubGlobal('fetch', fetchMock);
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
