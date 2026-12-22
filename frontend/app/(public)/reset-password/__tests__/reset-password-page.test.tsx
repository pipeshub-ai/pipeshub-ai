import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';

const replace = vi.fn();
const push = vi.fn();
const logout = vi.fn();
const discardDrafts = vi.fn();
const discardUnread = vi.fn();
const authState = { isHydrated: true, isAuthenticated: false, logout };

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace, push }),
}));

vi.mock('@/config', () => ({
  useAuthStore: Object.assign(
    (selector?: (s: typeof authState) => unknown) => (selector ? selector(authState) : authState),
    { getState: () => authState },
  ),
}));

vi.mock('@/lib/storage/chat-drafts', () => ({ discardAllChatDrafts: () => discardDrafts() }));
vi.mock('@/lib/storage/chat-unread', () => ({ discardAllChatUnread: () => discardUnread() }));
vi.mock('@/lib/hooks/use-breakpoint', () => ({ useAuthWideLayout: () => false }));
vi.mock('../../components/auth-hero', () => ({ default: () => null }));
vi.mock('../../components/form-panel', () => ({
  default: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('../../components/password-reset-success', () => ({
  default: ({ joining }: { joining?: boolean }) => <div>reset-success{joining ? ':joining' : ''}</div>,
}));
vi.mock('../../components/password-reset-failure', () => ({
  default: ({ variant }: { variant: string }) => <div>reset-failure:{variant}</div>,
}));
vi.mock('../../forms/change-password', () => ({
  default: ({
    token,
    onSuccess,
    onInvalidToken,
    joining,
  }: {
    token: string;
    onSuccess: () => void;
    onInvalidToken?: () => void;
    joining?: boolean;
  }) => (
    <div>
      <span>reset-form:{token}</span>
      {joining && <span>joining</span>}
      <button type="button" onClick={onSuccess}>
        submit-ok
      </button>
      <button type="button" onClick={onInvalidToken}>
        submit-invalid
      </button>
    </div>
  ),
}));

import ResetPasswordPage from '../page';

function makeToken(claims: Record<string, unknown>): string {
  const encode = (value: unknown) =>
    btoa(JSON.stringify(value)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  return `${encode({ alg: 'HS256' })}.${encode(claims)}.signature`;
}

const nowSeconds = () => Math.floor(Date.now() / 1000);

// A password-reset token lives 20 minutes; an invite lives 48 hours.
const validResetToken = () =>
  makeToken({ userEmail: 'a@example.com', iat: nowSeconds(), exp: nowSeconds() + 20 * 60 });
const expiredResetToken = () =>
  makeToken({
    userEmail: 'a@example.com',
    iat: nowSeconds() - 3600,
    exp: nowSeconds() - 60,
  });
const validInviteToken = () =>
  makeToken({ userEmail: 'a@example.com', iat: nowSeconds(), exp: nowSeconds() + 48 * 3600 });
const expiredInviteToken = () =>
  makeToken({
    userEmail: 'a@example.com',
    iat: nowSeconds() - 3 * 24 * 3600,
    exp: nowSeconds() - 3600,
  });

function openLink(token: string | null) {
  window.location.hash = token ? `#token=${encodeURIComponent(token)}` : '';
}

describe('ResetPasswordPage', () => {
  beforeEach(() => {
    replace.mockReset();
    push.mockReset();
    logout.mockReset();
    discardDrafts.mockReset();
    discardUnread.mockReset();
    authState.isHydrated = true;
    authState.isAuthenticated = false;
  });

  afterEach(() => {
    cleanup();
    window.location.hash = '';
  });

  describe('signed out', () => {
    it('shows the form for a valid link', () => {
      const token = validResetToken();
      openLink(token);
      render(<ResetPasswordPage />);

      expect(screen.getByText(`reset-form:${token}`)).toBeTruthy();
      expect(replace).not.toHaveBeenCalled();
    });

    it('does not sign anyone out when the password changes', () => {
      openLink(validResetToken());
      render(<ResetPasswordPage />);

      fireEvent.click(screen.getByText('submit-ok'));

      expect(screen.getByText('reset-success')).toBeTruthy();
      expect(logout).not.toHaveBeenCalled();
    });

    it('drops a session that another tab stored while the request was pending', () => {
      openLink(validResetToken());
      render(<ResetPasswordPage />);

      authState.isAuthenticated = true;
      fireEvent.click(screen.getByText('submit-ok'));

      expect(logout).toHaveBeenCalledTimes(1);
      expect(discardDrafts).toHaveBeenCalledTimes(1);
      expect(discardUnread).toHaveBeenCalledTimes(1);
      expect(screen.getByText('reset-success')).toBeTruthy();
    });
  });

  describe('signed in to a workspace', () => {
    beforeEach(() => {
      authState.isAuthenticated = true;
    });

    it('still shows the form instead of redirecting into the app', () => {
      const token = validResetToken();
      openLink(token);
      render(<ResetPasswordPage />);

      expect(screen.getByText(`reset-form:${token}`)).toBeTruthy();
      expect(replace).not.toHaveBeenCalled();
      expect(push).not.toHaveBeenCalled();
      expect(logout).not.toHaveBeenCalled();
    });

    it('drops the stored session once the password changes, so Sign In reaches the login page', () => {
      openLink(validResetToken());
      render(<ResetPasswordPage />);

      fireEvent.click(screen.getByText('submit-ok'));

      expect(logout).toHaveBeenCalledTimes(1);
      expect(screen.getByText('reset-success')).toBeTruthy();
      expect(screen.queryByText(/^reset-form:/)).toBeNull();
    });

    it('discards unsent chat text and unread flags before it signs out', () => {
      openLink(validResetToken());
      render(<ResetPasswordPage />);

      fireEvent.click(screen.getByText('submit-ok'));

      expect(discardDrafts).toHaveBeenCalledTimes(1);
      expect(discardUnread).toHaveBeenCalledTimes(1);
      expect(discardDrafts.mock.invocationCallOrder[0]).toBeLessThan(logout.mock.invocationCallOrder[0]);
    });

    it('keeps the session when the submit is rejected', () => {
      openLink(validResetToken());
      render(<ResetPasswordPage />);

      fireEvent.click(screen.getByText('submit-invalid'));

      expect(logout).not.toHaveBeenCalled();
      expect(discardDrafts).not.toHaveBeenCalled();
      expect(screen.getByText('reset-failure:reset-expired')).toBeTruthy();
    });

    it('explains a missing token instead of redirecting', () => {
      openLink(null);
      render(<ResetPasswordPage />);

      expect(screen.getByText('reset-failure:missing-token')).toBeTruthy();
      expect(replace).not.toHaveBeenCalled();
    });

    it('explains an expired link instead of redirecting', () => {
      openLink(expiredResetToken());
      render(<ResetPasswordPage />);

      expect(screen.getByText('reset-failure:reset-expired')).toBeTruthy();
      expect(replace).not.toHaveBeenCalled();
    });
  });

  describe('invite links', () => {
    it('asks an invited person to join, and welcomes them once the password is set', () => {
      openLink(validInviteToken());
      render(<ResetPasswordPage />);
      expect(screen.getByText('joining')).toBeTruthy();

      fireEvent.click(screen.getByText('submit-ok'));
      expect(screen.getByText('reset-success:joining')).toBeTruthy();
    });

    it('keeps the change-password wording for a reset link', () => {
      openLink(validResetToken());
      render(<ResetPasswordPage />);
      expect(screen.queryByText('joining')).toBeNull();

      fireEvent.click(screen.getByText('submit-ok'));
      expect(screen.getByText('reset-success')).toBeTruthy();
    });
  });

  describe('failure screens', () => {
    it('shows the invite variant for an expired invite link', () => {
      openLink(expiredInviteToken());
      render(<ResetPasswordPage />);

      expect(screen.getByText('reset-failure:invite-expired')).toBeTruthy();
    });

    it('shows the missing-token screen when there is no token in the hash', () => {
      openLink(null);
      render(<ResetPasswordPage />);

      expect(screen.getByText('reset-failure:missing-token')).toBeTruthy();
    });

    it('swaps to the expired screen when the server rejects the token on submit', () => {
      openLink(validResetToken());
      render(<ResetPasswordPage />);

      fireEvent.click(screen.getByText('submit-invalid'));

      expect(screen.getByText('reset-failure:reset-expired')).toBeTruthy();
    });
  });

  it('renders nothing until the auth store has hydrated', () => {
    authState.isHydrated = false;
    openLink(validResetToken());
    const { container } = render(<ResetPasswordPage />);

    expect(container.textContent).toBe('');
  });
});
