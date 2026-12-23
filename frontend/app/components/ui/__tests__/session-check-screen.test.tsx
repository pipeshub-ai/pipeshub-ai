import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const replace = vi.fn();
const getOrgExists = vi.fn(async () => ({ exists: true }));
const retrySessionCheck = vi.fn();
const logoutFromWorkspaceMenu = vi.fn();
const auth = {
  isHydrated: false,
  isAuthenticated: false,
  sessionCheck: null as 'waiting' | 'slow' | 'stopped' | null,
  retrySessionCheck,
};
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace }) }));
vi.mock('@/config', () => ({
  useAuthStore: (pick: (s: typeof auth) => unknown) => pick(auth),
  logoutFromWorkspaceMenu: () => logoutFromWorkspaceMenu(),
}));
vi.mock('@/lib/api/org-exists-public', () => ({ getOrgExists: () => getOrgExists() }));
vi.mock('../lottie-loader', () => ({ LottieLoader: () => null }));

import { AuthGuard } from '../auth-guard';

const open = (sessionCheck: typeof auth.sessionCheck) => {
  auth.sessionCheck = sessionCheck;
  render(<AuthGuard>private page</AuthGuard>);
};

describe('a page whose session cannot be checked yet', () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(cleanup);

  it.each(['waiting', 'slow', 'stopped'] as const)('%s: shows nothing of the page and does not go to sign-in', async (state) => {
    open(state);
    await Promise.resolve();
    expect(screen.queryByText('private page')).toBeNull();
    expect(getOrgExists).not.toHaveBeenCalled();
    expect(replace).not.toHaveBeenCalled();
  });

  it('a short wait shows only the loader', () => {
    open('waiting');
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('a longer one says so; the button waits while it asks on its own', () => {
    open('slow');
    expect(screen.getByRole('heading', { name: 'Reconnecting…' })).toBeTruthy();
    // The button's spinner is a status too.
    expect(screen.getAllByRole('status')[0].textContent).toContain('Reconnecting…');
    // Still focusable: a disabled button would drop the keyboard focus of the person who pressed it.
    const again = screen.getByRole('button', { name: /Try again/ }) as HTMLButtonElement;
    expect(again.getAttribute('aria-disabled')).toBe('true');
    expect(again.disabled).toBe(false);
  });

  it('after it stopped, Try again asks, and there is a way out', () => {
    open('stopped');
    fireEvent.click(screen.getByRole('button', { name: /Try again/ }));
    expect(retrySessionCheck).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Log out' }));
    expect(logoutFromWorkspaceMenu).toHaveBeenCalledTimes(1);
  });
});
