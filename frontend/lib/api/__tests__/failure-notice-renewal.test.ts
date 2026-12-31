/**
 * The same failure from the same request renews the notice that is there or waiting, instead of queueing one for
 * each attempt, and that request succeeding ends it. The backend is faked at the axios adapter.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn } from './sse-response';
import type { FakeReply } from './fake-api';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('./fake-api');
const { apiClient } = await import('../axios-instance');
const { toastApiFailure } = await import('../error-toast');
const { toast, useToastStore } = await import('@/lib/store/toast-store');

let attempt = 0;
const down = (): FakeReply => ({
  status: 500,
  data: { error: { message: 'The job queue is full', requestId: `req-${++attempt}` } },
});
const OK: FakeReply = { status: 200 };

const notices = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting && t.variant === 'error')
    .map((t) => ({ title: t.title, description: t.description, waiting: !!t.isWaiting }));

async function call(url: string, config: Record<string, unknown> = {}): Promise<unknown> {
  try {
    await apiClient.post(url, {}, config);
    return undefined;
  } catch (error) {
    return error;
  }
}

beforeEach(() => {
  vi.useFakeTimers();
  attempt = 0;
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});

afterEach(() => {
  useToastStore.getState().clearAll();
  vi.useRealTimers();
});

describe('a failure that happens again', () => {
  it('renews its notice: one, with the newest reference, for its full time again', async () => {
    fakeApi({ 'POST /jobs/1': down });
    await call('/jobs/1');
    await vi.advanceTimersByTimeAsync(5000);
    await call('/jobs/1');
    expect(notices()).toHaveLength(1);
    expect(notices()[0].description).toContain('req-2');
    await vi.advanceTimersByTimeAsync(5000);
    expect(notices()).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(2000);
    expect(notices()).toHaveLength(0);
  });

  it("renews the caller's own notice for a quiet call, which has a new reference each time", async () => {
    fakeApi({ 'POST /jobs/1': down });
    for (let i = 0; i < 5; i += 1) {
      toastApiFailure(await call('/jobs/1', { suppressErrorToast: true }), "Couldn't start the job");
    }
    expect(notices()).toEqual([
      { title: "Couldn't start the job", description: 'The job queue is full. Reference: req-5', waiting: false },
    ]);
  });

  it("renews the notice a caller has put its title on", async () => {
    fakeApi({ 'POST /jobs/1': down });
    for (let i = 0; i < 4; i += 1) toastApiFailure(await call('/jobs/1'), "Couldn't start the job");
    expect(notices().map((n) => n.title)).toEqual(["Couldn't start the job"]);
  });

  it('renews one that is still waiting for a place', async () => {
    fakeApi({ 'POST /jobs/1': down });
    for (const title of ['first', 'second', 'third']) toast.error(title);
    await call('/jobs/1');
    await call('/jobs/1');
    expect(notices().filter((n) => n.waiting)).toHaveLength(1);
  });

  it.each([
    ['its own', {}],
    ["the caller's", { suppressErrorToast: true }],
  ])('is ended by the request succeeding: %s notice', async (_name, config) => {
    fakeApi({ 'POST /jobs/1': [down(), OK], 'POST /jobs/2': OK });
    const error = await call('/jobs/1', config);
    if ('suppressErrorToast' in config) toastApiFailure(error, "Couldn't start the job");
    await call('/jobs/2');
    expect(notices()).toHaveLength(1);
    await call('/jobs/1');
    expect(notices()).toHaveLength(0);
  });

  it('stays while another request with the same words still fails', async () => {
    fakeApi({ 'POST /jobs/1': [{ status: 500 }, OK], 'POST /jobs/2': [{ status: 500 }, OK] });
    await call('/jobs/1');
    await call('/jobs/2');
    expect(notices()).toHaveLength(1);
    await call('/jobs/1');
    expect(notices()).toHaveLength(1);
    await call('/jobs/2');
    expect(notices()).toHaveLength(0);
  });
});
