import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

import '@/lib/__tests__/test-i18n';
import { networkFailure, serverRefusal } from '@/lib/api/__tests__/public-errors';

const { resetPasswordViaEmailLink, toastError } = vi.hoisted(() => ({
  resetPasswordViaEmailLink: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock('../../api', () => ({
  AuthApi: { resetPasswordViaEmailLink: (...a: unknown[]) => resetPasswordViaEmailLink(...a) },
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: { error: (...a: unknown[]) => toastError(...a) } }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('../../components/auth-title-section', () => ({ default: () => null }));

import ChangePassword from '../change-password';

const PASSWORD = 'Str0ng-Passw0rd!';

function submit(onInvalidToken = vi.fn()) {
  render(
    <Theme>
      <ChangePassword token="tok" onSuccess={vi.fn()} onInvalidToken={onInvalidToken} />
    </Theme>,
  );
  fireEvent.change(document.getElementById('new-password') as HTMLInputElement, { target: { value: PASSWORD } });
  fireEvent.change(document.getElementById('confirm-password') as HTMLInputElement, { target: { value: PASSWORD } });
  fireEvent.submit(document.querySelector('form') as HTMLFormElement);
  return onInvalidToken;
}

describe('ChangePassword errors', () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => cleanup());

  it("shows the server's words for a locked account, with when to try again", async () => {
    resetPasswordViaEmailLink.mockRejectedValue(
      serverRefusal(400, {
        error: { message: 'Your account has been disabled. Contact support. [blockedUntil:2026-12-02T10:00:00.000Z]' },
      }),
    );
    submit();
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    const [title, options] = toastError.mock.calls[0] as [string, { description: string }];
    expect(title).toBe('Your account has been disabled. Contact support.');
    expect(options.description).toMatch(/2026/);
  });

  it('treats a 403 carrying the cooldown marker as a lock, not as a dead link', async () => {
    resetPasswordViaEmailLink.mockRejectedValue(
      serverRefusal(403, { error: { message: 'Password changes are paused. [blockedUntil:2026-12-02T10:00:00.000Z]' } }),
    );
    const onInvalidToken = submit();
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toBe('Password changes are paused.');
    expect(onInvalidToken).not.toHaveBeenCalled();
  });

  it("shows the server's reason for a 5xx inline, and keeps the form", async () => {
    resetPasswordViaEmailLink.mockRejectedValue(
      serverRefusal(503, { error: { message: 'Password changes are paused for maintenance.' } }),
    );
    const onInvalidToken = submit();
    expect(await screen.findByText('Password changes are paused for maintenance.')).toBeTruthy();
    expect(onInvalidToken).not.toHaveBeenCalled();
  });

  it("never shows axios's text when no answer came", async () => {
    resetPasswordViaEmailLink.mockRejectedValue(networkFailure());
    submit();
    expect(await screen.findByText('Network error. Please check your connection.')).toBeTruthy();
    expect(screen.queryByText(/Network Error|status code/)).toBeNull();
  });
});
