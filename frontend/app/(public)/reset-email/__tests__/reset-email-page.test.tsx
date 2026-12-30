import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, waitFor } from '@testing-library/react';
import { networkFailure, serverRefusal } from '@/lib/api/__tests__/public-errors';

const { replace, validateEmailChange } = vi.hoisted(() => ({ replace: vi.fn(), validateEmailChange: vi.fn() }));

vi.mock('next/navigation', () => ({ useRouter: () => ({ replace, push: vi.fn() }) }));
vi.mock('@/config', () => {
  const state = { isHydrated: true, logout: vi.fn() };
  const useAuthStore = (fn: (s: typeof state) => unknown) => fn(state);
  useAuthStore.getState = () => state;
  return { useAuthStore };
});
vi.mock('@/lib/hooks/use-breakpoint', () => ({ useAuthWideLayout: () => false }));
vi.mock('../../components/auth-hero', () => ({ default: () => null }));
vi.mock('../../components/form-panel', () => ({ default: ({ children }: { children: React.ReactNode }) => children }));
vi.mock('../../api', () => ({ AuthApi: { validateEmailChange: (...a: unknown[]) => validateEmailChange(...a) } }));

import ResetEmailPage from '../page';

/** Where the page sent the reader, as the login page will read it. */
async function landing(hash = '#token=tok'): Promise<URLSearchParams> {
  window.location.hash = hash;
  render(<ResetEmailPage />);
  await waitFor(() => expect(replace).toHaveBeenCalled());
  return new URLSearchParams(String(replace.mock.calls[0][0]).split('?')[1]);
}

describe('email change verification failures', () => {
  beforeEach(() => vi.clearAllMocks());
  afterEach(() => cleanup());

  it.each([
    [401, 'link_expired'],
    [400, 'email_in_use'],
    [409, 'email_in_use'],
  ])('sends the login page a code for a %s, not the words of the answer', async (status, code) => {
    validateEmailChange.mockRejectedValue(serverRefusal(status, { error: { message: 'Some server text.' } }));
    const params = await landing();
    expect(params.get('email_verify')).toBe('error');
    expect(params.get('email_verify_code')).toBe(code);
    expect(params.toString()).not.toContain('server');
  });

  it('says so when the link has no token', async () => {
    const params = await landing('');
    expect(params.get('email_verify_code')).toBe('missing_token');
    expect(validateEmailChange).not.toHaveBeenCalled();
  });

  it('leaves the reason to the login page, in the reader\'s language, when no answer came', async () => {
    validateEmailChange.mockRejectedValue(networkFailure());
    const params = await landing();
    expect(params.get('email_verify')).toBe('error');
    expect(params.has('email_verify_code')).toBe(false);
  });

  it('leaves the reason to the login page when the server answered without one', async () => {
    validateEmailChange.mockRejectedValue(serverRefusal(502, '<html>Bad Gateway</html>'));
    const params = await landing();
    expect(params.has('email_verify_code')).toBe(false);
  });
});
