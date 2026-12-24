import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/react';
import { peekReturnTo } from '@/lib/auth/post-sign-in-return';

const replace = vi.fn();
const getOrgExists = vi.fn();
const auth = { isHydrated: true, isAuthenticated: false };
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace }) }));
vi.mock('@/config', () => ({ useAuthStore: (pick: (s: typeof auth) => unknown) => pick(auth) }));
vi.mock('@/lib/api/org-exists-public', () => ({ getOrgExists: () => getOrgExists() }));
vi.mock('../loader-mark', () => ({ LoaderMark: () => null }));

import { AuthGuard } from '../auth-guard';

const PAGE = '/workspace/users?page=2#row-7';

describe('AuthGuard and the address a sign-in comes back to', () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.history.replaceState(null, '', PAGE);
    auth.isAuthenticated = false;
    getOrgExists.mockResolvedValue({ exists: true });
  });
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it('remembers the address opened while signed out, also when the server did not answer', async () => {
    render(<AuthGuard>page</AuthGuard>);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/login'));
    expect(peekReturnTo()).toBe(PAGE);

    cleanup();
    window.sessionStorage.clear();
    replace.mockClear();
    getOrgExists.mockRejectedValue(new Error('Network Error'));
    render(<AuthGuard>page</AuthGuard>);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/login'));
    expect(peekReturnTo()).toBe(PAGE);
  });

  it('remembers nothing for a first sign-up', async () => {
    getOrgExists.mockResolvedValue({ exists: false });
    render(<AuthGuard>page</AuthGuard>);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/sign-up'));
    expect(peekReturnTo()).toBeNull();
  });

  it('forgets it once signed in, and a sign-out on the page remembers nothing', async () => {
    window.sessionStorage.setItem('pipeshub.postSignInReturnTo', PAGE);
    auth.isAuthenticated = true;
    const { rerender } = render(<AuthGuard>page</AuthGuard>);
    expect(peekReturnTo()).toBeNull();

    auth.isAuthenticated = false;
    rerender(<AuthGuard>page</AuthGuard>);
    await waitFor(() => expect(replace).toHaveBeenCalledWith('/login'));
    expect(peekReturnTo()).toBeNull();
  });
});
