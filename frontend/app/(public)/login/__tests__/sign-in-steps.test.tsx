/** A sign-in policy of several steps: each answer that asks for another step shows that step's form. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { en } from '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({
  initAuth: vi.fn(),
  signInWithPassword: vi.fn(),
  signInWithOtp: vi.fn(),
  generateLoginOtp: vi.fn(),
}));
const { push, setTokens } = vi.hoisted(() => ({ push: vi.fn(), setTokens: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push }),
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock('@/config', () => ({
  useAuthStore: (fn: (s: Record<string, unknown>) => unknown) =>
    fn({ isHydrated: true, setTokens, setUser: vi.fn(), logout: vi.fn() }),
  GuestGuard: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  SignInNotices: () => null,
  takeSignInRefusal: () => false,
}));
vi.mock('@/lib/api/org-exists-public', () => ({
  getOrgExists: () => Promise.resolve({ exists: true }),
  invalidateOrgExistsCache: vi.fn(),
}));
vi.mock('../../api', () => ({ AuthApi: api }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { error: vi.fn(), success: vi.fn(), info: vi.fn() } }));
vi.mock('@/lib/hooks/use-breakpoint', () => ({ useAuthWideLayout: () => false }));
vi.mock('@/app/components/ui/auth-guard', () => ({ LoadingScreen: () => <div>loading</div> }));
vi.mock('../../components/auth-hero', () => ({ default: () => null }));
vi.mock('../../components/auth-title-section', () => ({ default: () => null }));

import LoginPage from '../loginPage';

const EMAIL = 'mo@acme.example';
const SESSION = { accessToken: 'at', refreshToken: 'rt' };
const signIn = en.auth.common.signIn;

const email = () => screen.getByLabelText(en.auth.common.emailLabel) as HTMLInputElement;
const password = () => screen.getByLabelText(en.auth.common.passwordLabel) as HTMLInputElement;
const code = () => screen.getByLabelText('OTP') as HTMLInputElement;
const fill = (field: HTMLInputElement, value: string) => fireEvent.change(field, { target: { value } });
const submit = () => fireEvent.click(screen.getByRole('button', { name: signIn }));

function open(firstStep: string) {
  api.initAuth.mockResolvedValue({ allowedMethods: [firstStep], authProviders: {} });
  render(
    <Theme>
      <LoginPage />
    </Theme>,
  );
}

describe('sign-in in more than one step', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    window.sessionStorage.clear();
  });
  afterEach(cleanup);

  it('password, then code: asks for the code with the same email', async () => {
    api.signInWithPassword.mockResolvedValue({ status: 'success', nextStep: 1, allowedMethods: ['otp'], authProviders: {} });
    api.signInWithOtp.mockResolvedValue(SESSION);
    open('password');

    await screen.findByLabelText(en.auth.common.passwordLabel);
    fill(email(), EMAIL);
    fill(password(), 'pw');
    submit();

    await screen.findByLabelText('OTP');
    expect(screen.queryByLabelText(en.auth.common.passwordLabel)).toBeNull();
    expect(email().value).toBe(EMAIL);
    expect(email().readOnly).toBe(true);
    expect(document.activeElement).toBe(code());
    expect(setTokens).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: en.auth.common.sendOtp }));
    await waitFor(() => expect(api.generateLoginOtp).toHaveBeenCalledWith(EMAIL));
    fill(code(), '123456');
    submit();

    await waitFor(() => expect(push).toHaveBeenCalledWith('/chat'));
    expect(api.signInWithOtp).toHaveBeenCalledWith(EMAIL, '123456');
    expect(setTokens).toHaveBeenCalledTimes(1);
    // The same sign-in session carries both steps.
    expect(api.initAuth).toHaveBeenCalledTimes(1);
  });

  it('code, then password: asks for the password with the same email', async () => {
    api.signInWithOtp.mockResolvedValue({ status: 'success', nextStep: 1, allowedMethods: ['password'], authProviders: {} });
    api.signInWithPassword.mockResolvedValue(SESSION);
    open('otp');

    await screen.findByLabelText('OTP');
    fill(email(), EMAIL);
    fill(code(), '123456');
    submit();

    await screen.findByLabelText(en.auth.common.passwordLabel);
    expect(email().value).toBe(EMAIL);
    fill(password(), 'pw');
    submit();

    await waitFor(() => expect(push).toHaveBeenCalledWith('/chat'));
    expect(api.signInWithPassword).toHaveBeenCalledWith(EMAIL, 'pw');
  });

  it('offers every method of the next step, and a way back to the first one', async () => {
    api.signInWithPassword.mockResolvedValue({
      nextStep: 1,
      allowedMethods: ['otp', 'google'],
      authProviders: { google: { clientId: 'g' } },
    });
    open('password');

    await screen.findByLabelText(en.auth.common.passwordLabel);
    expect(screen.queryByRole('button', { name: en.resetPassword.failure.backToSignIn })).toBeNull();
    fill(email(), EMAIL);
    fill(password(), 'pw');
    submit();

    await screen.findByText(en.auth.login.tabEmailOtp);
    expect(screen.getByText('Google')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: en.resetPassword.failure.backToSignIn }));
    await screen.findByLabelText(en.auth.common.passwordLabel);
    expect(api.initAuth).toHaveBeenCalledTimes(2);
    expect(password().value).toBe('');
  });

  it('one step: signs in as before', async () => {
    api.signInWithPassword.mockResolvedValue(SESSION);
    open('password');

    await screen.findByLabelText(en.auth.common.passwordLabel);
    fill(email(), EMAIL);
    fill(password(), 'pw');
    submit();

    await waitFor(() => expect(push).toHaveBeenCalledWith('/chat'));
  });
});
