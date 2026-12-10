/**
 * A desktop SAML sign-in belongs to the form that started it. When the form goes (the person
 * switches to another sign-in tab), the deep-link wait is cancelled, and a code exchange that
 * was already under way signs nobody in.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';

const { setTokens, push, exchange, runDesktopOAuth, createPkcePair } = vi.hoisted(() => ({
  setTokens: vi.fn(),
  push: vi.fn(),
  exchange: vi.fn(),
  runDesktopOAuth: vi.fn(),
  createPkcePair: vi.fn(),
}));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push, replace: vi.fn() }) }));
vi.mock('@/config', () => ({
  useAuthStore: (fn: (s: Record<string, unknown>) => unknown) =>
    fn({ setTokens, setUser: vi.fn(), logout: vi.fn() }),
  takeSignInRefusal: () => false,
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn() } }));
vi.mock('@/lib/auth/hydrate-user', () => ({ fetchAndSetCurrentUser: vi.fn().mockResolvedValue(true) }));
vi.mock('@/lib/electron', () => ({ isElectron: () => true, desktopOAuthErrorMessage: () => null, getElectronApiBaseUrl: () => 'http://api.test', runDesktopOAuth }));
vi.mock('@/lib/auth/desktop-oauth', () => ({
  createPkcePair,
  makeDesktopState: (random: string) => random,
}));
vi.mock('../../api', () => ({ AuthApi: { exchangeSamlDesktopCode: exchange } }));

import { useAuthActions } from '../use-auth-actions';

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

describe('desktop SAML sign-in when its form goes', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    createPkcePair.mockResolvedValue({ verifier: 'v', challenge: 'c' });
  });

  it('starts nothing when the form goes while the PKCE pair is being made', async () => {
    const pkce = deferred<{ verifier: string; challenge: string }>();
    createPkcePair.mockReturnValue(pkce.promise);
    const { result, unmount } = renderHook(() => useAuthActions({ email: 'asha@acme.example' }));
    act(() => {
      result.current.redirectToSSO();
    });

    unmount();
    await act(async () => {
      pkce.resolve({ verifier: 'v', challenge: 'c' });
      await new Promise((r) => setTimeout(r, 0));
    });

    expect(runDesktopOAuth).not.toHaveBeenCalled();
    expect(setTokens).not.toHaveBeenCalled();
  });

  it('cancels the wait for the deep link', async () => {
    const cancel = vi.fn();
    runDesktopOAuth.mockReturnValue({ promise: new Promise(() => {}), cancel });
    const { result, unmount } = renderHook(() => useAuthActions({ email: 'asha@acme.example' }));
    await act(async () => {
      result.current.redirectToSSO();
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(runDesktopOAuth).toHaveBeenCalledTimes(1);

    unmount();

    expect(cancel).toHaveBeenCalledTimes(1);
  });

  it('signs nobody in when an exchange already under way finishes after it', async () => {
    const link = deferred<{ code: string }>();
    const exchanged = deferred<{ accessToken: string; refreshToken: string }>();
    runDesktopOAuth.mockReturnValue({ promise: link.promise, cancel: vi.fn() });
    exchange.mockReturnValue(exchanged.promise);
    const { result, unmount } = renderHook(() => useAuthActions({ email: 'asha@acme.example' }));
    await act(async () => {
      result.current.redirectToSSO();
      await new Promise((r) => setTimeout(r, 0));
    });
    await act(async () => {
      link.resolve({ code: 'one-time' });
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(exchange).toHaveBeenCalledWith('one-time', 'v');

    unmount();
    await act(async () => {
      exchanged.resolve({ accessToken: 'at', refreshToken: 'rt' });
      await new Promise((r) => setTimeout(r, 0));
    });

    expect(setTokens).not.toHaveBeenCalled();
    expect(push).not.toHaveBeenCalled();
  });

  it('still signs in while the form is there', async () => {
    runDesktopOAuth.mockReturnValue({ promise: Promise.resolve({ code: 'one-time' }), cancel: vi.fn() });
    exchange.mockResolvedValue({ accessToken: 'at', refreshToken: 'rt' });
    const { result } = renderHook(() => useAuthActions({ email: 'asha@acme.example' }));
    await act(async () => {
      result.current.redirectToSSO();
      await new Promise((r) => setTimeout(r, 0));
    });

    expect(setTokens).toHaveBeenCalledWith('at', 'rt');
    expect(push).toHaveBeenCalled();
  });
});
