import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import en from '@/lib/i18n/locales/en-US.json';

const push = vi.fn();
const replace = vi.fn();
const setTokens = vi.fn();
const setUser = vi.fn();
const signUp = vi.fn();
const initAuth = vi.fn();
const signInWithPassword = vi.fn();
const fetchAndSetCurrentUser = vi.fn();
const getOrgExists = vi.fn();
const toastSuccess = vi.fn();
const toastError = vi.fn();

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace, push }),
}));

vi.mock('@/config', async () => ({
  useAuthStore: (fn: (s: object) => unknown) => fn({ isHydrated: true, setTokens, setUser }),
  GuestGuard: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  // The slot as an edition with this feature fills it.
  useSignUpNotice: (await import('../use-usage-notice')).useUsageNotice,
}));

vi.mock('@/lib/api/org-exists-public', () => ({
  getOrgExists: () => getOrgExists(),
}));

vi.mock('../../../api', () => ({
  AuthApi: {
    signUp: (payload: unknown) => signUp(payload),
    initAuth: () => initAuth(),
    signInWithPassword: (email: string, password: string) => signInWithPassword(email, password),
  },
}));

vi.mock('@/lib/auth/hydrate-user', () => ({
  fetchAndSetCurrentUser: () => fetchAndSetCurrentUser(),
}));
vi.mock('@/lib/store/toast-store', () => ({
  toast: {
    loading: vi.fn(() => 'toast-id'),
    dismiss: vi.fn(),
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
  },
}));
vi.mock('@/lib/hooks/use-breakpoint', () => ({ useAuthWideLayout: () => false }));
vi.mock('@/app/components/ui/auth-guard', () => ({ LoadingScreen: () => <div>loading</div> }));
vi.mock('../../../components/auth-hero', () => ({ default: () => null }));
vi.mock('../../../components/auth-title-section', () => ({ default: () => null }));
vi.mock('../../../components/form-panel', () => ({
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => {
      let cur: unknown = en;
      for (const part of key.split('.')) {
        if (typeof cur !== 'object' || cur === null || !(part in cur)) return key;
        cur = (cur as Record<string, unknown>)[part];
      }
      return typeof cur === 'string' ? cur : key;
    },
  }),
  initReactI18next: { type: '3rdParty', init: () => undefined },
}));

import SignUpPage from '../../signUpPage';

class NoopResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const EMAIL = 'first.admin@example.com';
const PASSWORD = 'Str0ng-Passw0rd!';

async function signUpThroughTheForm(beforeContinue?: () => void) {
  render(
    <Theme>
      <SignUpPage />
    </Theme>,
  );
  const fill = (id: string, value: string) =>
    fireEvent.change(document.getElementById(id) as HTMLInputElement, { target: { value } });
  await waitFor(() => expect(document.getElementById('first-name')).not.toBeNull());
  fill('signup-setup-token', '0123456789abcdef0123456789abcdef');
  fill('first-name', 'First');
  fill('last-name', 'Admin');
  fill('registered-name', 'Acme');
  fill('signup-email', EMAIL);
  fill('signup-password', PASSWORD);
  fill('signup-confirm-password', PASSWORD);
  beforeContinue?.();
  fireEvent.click(screen.getByRole('button', { name: 'Continue' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Sign up' }));
}

describe('SignUpPage: the usage notice', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('ResizeObserver', NoopResizeObserver);
    signUp.mockResolvedValue(undefined);
    initAuth.mockResolvedValue({});
    getOrgExists.mockResolvedValue({ exists: false });
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('says what telemetry shares and passes "Don\'t email me" to the sign-up when telemetry is on', async () => {
    getOrgExists.mockResolvedValue({ exists: false, telemetry: true });
    signInWithPassword.mockResolvedValue({ accessToken: 'access', refreshToken: 'refresh' });

    await signUpThroughTheForm(() => {
      expect(screen.getByText(en.auth.signUp.telemetryNotice)).toBeTruthy();
      fireEvent.click(screen.getByRole('checkbox', { name: en.auth.signUp.telemetryOptOut }));
    });

    await waitFor(() => expect(signUp).toHaveBeenCalledWith(expect.objectContaining({ contactOptOut: true })));
  });

  it('shows the telemetry notice when the deployment could not be asked whether it records telemetry', async () => {
    getOrgExists.mockRejectedValue(new Error('network'));
    signInWithPassword.mockResolvedValue({ accessToken: 'access', refreshToken: 'refresh' });

    await signUpThroughTheForm(() => {
      expect(screen.getByText(en.auth.signUp.telemetryNotice)).toBeTruthy();
      fireEvent.click(screen.getByRole('checkbox', { name: en.auth.signUp.telemetryOptOut }));
    });

    await waitFor(() => expect(signUp).toHaveBeenCalledWith(expect.objectContaining({ contactOptOut: true })));
  });

  it('shows no telemetry notice and sends no opt-out when the deployment records no telemetry', async () => {
    signInWithPassword.mockResolvedValue({ accessToken: 'access', refreshToken: 'refresh' });

    await signUpThroughTheForm(() => {
      expect(screen.queryByText(en.auth.signUp.telemetryNotice)).toBeNull();
    });

    await waitFor(() => expect(signUp).toHaveBeenCalledWith(expect.objectContaining({ contactOptOut: false })));
  });
});
