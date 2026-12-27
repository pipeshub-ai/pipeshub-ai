import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import en from '@/lib/i18n/locales/en-US.json';
import { networkFailure, serverRefusal } from '@/lib/api/__tests__/public-errors';

const { signInWithPassword, signInWithGoogle, forgotPassword, generateLoginOtp, toastError } = vi.hoisted(() => ({
  signInWithPassword: vi.fn(),
  signInWithGoogle: vi.fn(),
  forgotPassword: vi.fn(),
  generateLoginOtp: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), replace: vi.fn() }) }));
vi.mock('@/config', () => ({
  useAuthStore: (fn: (s: Record<string, unknown>) => unknown) => fn({ setTokens: vi.fn(), setUser: vi.fn() }),
  takeSignInRefusal: () => false,
}));
vi.mock('@/lib/store/toast-store', () => ({
  toast: { error: (...a: unknown[]) => toastError(...a), success: vi.fn(), info: vi.fn() },
}));
vi.mock('@/lib/auth/hydrate-user', () => ({ fetchAndSetCurrentUser: vi.fn() }));
vi.mock('../../api', () => ({
  AuthApi: {
    signInWithPassword: (...a: unknown[]) => signInWithPassword(...a),
    signInWithGoogle: (...a: unknown[]) => signInWithGoogle(...a),
    forgotPassword: (...a: unknown[]) => forgotPassword(...a),
    generateLoginOtp: (...a: unknown[]) => generateLoginOtp(...a),
  },
}));

import { useAuthActions } from '../use-auth-actions';

const AXIOS_TEXT = /status code|Network Error|timeout of/;

function shown(): string {
  return JSON.stringify(toastError.mock.calls);
}

describe('public sign-in errors read the server, not axios', () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows the server's reason for a 502 sign-in failure", async () => {
    signInWithPassword.mockRejectedValue(
      serverRefusal(502, { error: { code: 'HTTP_BAD_GATEWAY', message: 'Sign-in is briefly unavailable. Try again in a minute.' } }),
    );
    const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
    await act(() => result.current.signInWithPassword('pw'));
    expect(toastError).toHaveBeenCalledWith('Sign-in is briefly unavailable. Try again in a minute.', expect.anything());
    expect(result.current.error?.message).toBe('Sign-in is briefly unavailable. Try again in a minute.');
  });

  it("never shows axios's text when a sign-in 500 carries no reason", async () => {
    signInWithPassword.mockRejectedValue(serverRefusal(500));
    const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
    await act(() => result.current.signInWithPassword('pw'));
    expect(toastError).toHaveBeenCalled();
    expect(shown()).not.toMatch(AXIOS_TEXT);
    expect(result.current.error?.message ?? '').not.toMatch(AXIOS_TEXT);
  });

  it('treats the cooldown marker as a lock even when the words are not the English ones checked', async () => {
    signInWithPassword.mockRejectedValue(
      serverRefusal(400, { error: { message: 'Sign-in paused. [blockedUntil:2026-12-02T10:00:00.000Z]' } }),
    );
    const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
    await act(() => result.current.signInWithPassword('pw'));
    expect(result.current.error?.type).toBe('accessRevoked');
    expect(toastError).toHaveBeenCalledWith(
      'Sign-in paused.',
      expect.objectContaining({ description: expect.stringMatching(/2026/) }),
    );
  });

  it('treats the cooldown marker as a lock on Google sign-in too, whatever the status', async () => {
    signInWithGoogle.mockRejectedValue(
      serverRefusal(401, { error: { message: 'Sign-in paused. [blockedUntil:2026-12-02T10:00:00.000Z]' } }),
    );
    const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
    await act(() => result.current.signInWithGoogle('id-token'));
    expect(result.current.error?.type).toBe('accessRevoked');
    expect(toastError).toHaveBeenCalledWith('Sign-in paused.', expect.objectContaining({ duration: null }));
  });

  it("puts the server's reason under the forgot-password title", async () => {
    forgotPassword.mockRejectedValue(
      serverRefusal(500, { error: { code: 'HTTP_INTERNAL_SERVER_ERROR', message: 'Email is not configured for this workspace.' } }),
    );
    const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
    await act(() => result.current.forgotPassword());
    expect(toastError).toHaveBeenCalledWith(en.auth.toasts.resetRequestFailed, {
      description: 'Email is not configured for this workspace.',
    });
  });

  it("says the connection failed, not axios's 'Network Error', when no answer came", async () => {
    forgotPassword.mockRejectedValue(networkFailure());
    const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
    await act(() => result.current.forgotPassword());
    expect(toastError).toHaveBeenCalledWith(en.auth.toasts.resetRequestFailed, {
      description: 'Network error. Please check your connection.',
    });
  });

  it("never shows axios's text when sending a sign-in code fails", async () => {
    generateLoginOtp.mockRejectedValue(serverRefusal(500));
    const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
    await act(async () => {
      await result.current.sendLoginOtp();
    });
    expect(toastError).toHaveBeenCalledWith(en.auth.toasts.otpSendFailed, expect.anything());
    expect(shown()).not.toMatch(AXIOS_TEXT);
  });

  it.each(['smtp_not_configured', 'email_turned_off'])(
    'says email is off, ask an admin, when a reset link is refused with %s',
    async (reasonCode) => {
      forgotPassword.mockRejectedValue(serverRefusal(400, { error: { code: 'HTTP_BAD_REQUEST', message: 'x', reasonCode } }));
      const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
      await act(() => result.current.forgotPassword());
      expect(toastError).toHaveBeenCalledWith(en.setupRequired.emailOff.title, expect.objectContaining({
        description: en.setupRequired.emailOff.body,
      }));
    },
  );

  it('says email is off when a sign-in code is refused for it', async () => {
    generateLoginOtp.mockRejectedValue(serverRefusal(400, { error: { message: 'x', reasonCode: 'email_turned_off' } }));
    const { result } = renderHook(() => useAuthActions({ email: 'mo@acme.example' }));
    let sent: unknown;
    await act(async () => {
      sent = await result.current.sendLoginOtp();
    });
    expect(sent).toBe(false);
    expect(toastError).toHaveBeenCalledWith(en.setupRequired.emailOff.title, expect.anything());
  });
});
