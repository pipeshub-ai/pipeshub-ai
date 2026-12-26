import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor, act } from '@testing-library/react';

import '@/lib/__tests__/test-i18n';

vi.mock('@/lib/electron', () => ({
  applyElectronOverrides: (config: unknown) => config,
  buildDesktopRedirectUri: vi.fn(),
  DesktopOAuthError: class DesktopOAuthError extends Error {},
  desktopOAuthErrorMessage: vi.fn(),
  isElectron: () => false,
  makeDesktopState: (state: string) => state,
  runDesktopOAuth: vi.fn(),
}));
vi.mock('../provider-button', () => ({
  default: ({ onClick }: { onClick: () => void }) => (
    <button type="button" onClick={onClick}>
      Google
    </button>
  ),
}));

import GoogleSignInButton from '../google-sign-in-button';

const tokenWith = (claims: object) => `e30.${btoa(JSON.stringify(claims))}.sig`;

describe('Google sign-in in the pop-up', () => {
  const onSuccess = vi.fn();
  const onError = vi.fn();

  beforeEach(() => {
    onSuccess.mockReset();
    onError.mockReset();
    vi.stubGlobal('open', vi.fn(() => ({ closed: false })));
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  /** Starts a sign-in and answers it as the callback page does; `claims` gets the nonce the button sent to Google. */
  async function signIn(claims: (nonce: string) => object) {
    render(<GoogleSignInButton clientId="client" onSuccess={onSuccess} onError={onError} />);
    fireEvent.click(screen.getByRole('button', { name: 'Google' }));
    await waitFor(() => expect(window.open).toHaveBeenCalled());
    const sent = new URL(String(vi.mocked(window.open).mock.calls[0][0])).searchParams.get('nonce') ?? '';
    const idToken = tokenWith(claims(sent));
    act(() => {
      window.dispatchEvent(
        new MessageEvent('message', { origin: window.location.origin, data: { type: 'GOOGLE_AUTH_SUCCESS', idToken } }),
      );
    });
    return idToken;
  }

  it('takes the token of the sign-in it started', async () => {
    const idToken = await signIn((nonce) => ({ nonce }));
    expect(onSuccess).toHaveBeenCalledWith(idToken);
    expect(onError).not.toHaveBeenCalled();
  });

  it.each([['another nonce', () => ({ nonce: 'of-another-sign-in' })], ['no nonce', () => ({})]])(
    'refuses a token with %s',
    async (_name, claims) => {
      await signIn(claims);
      expect(onSuccess).not.toHaveBeenCalled();
      expect(onError).toHaveBeenCalledTimes(1);
    },
  );
});
