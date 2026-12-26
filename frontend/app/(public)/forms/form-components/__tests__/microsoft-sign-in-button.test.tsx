import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup, waitFor, act } from '@testing-library/react';

import '@/lib/__tests__/test-i18n';
import en from '@/lib/i18n/locales/en-US.json';

vi.mock('@/lib/electron', () => ({
  buildDesktopRedirectUri: vi.fn(),
  DesktopOAuthError: class DesktopOAuthError extends Error {},
  desktopOAuthErrorMessage: vi.fn(),
  exchangeOAuthTokenViaMain: vi.fn(),
  isElectron: () => false,
  runDesktopOAuth: vi.fn(),
}));
vi.mock('../provider-button', () => ({
  default: ({ onClick }: { onClick: () => void }) => (
    <button type="button" onClick={onClick}>
      Microsoft
    </button>
  ),
}));

import MicrosoftSignInButton from '../microsoft-sign-in-button';
import { microsoftErrorReason } from '../microsoft-error-message';

const FAILED = en.auth.toasts.microsoftSignInFailed;
const AADSTS_WITH_IDS =
  "AADSTS50011: The redirect URI 'https://app.example/auth/microsoft/callback' specified in the request does not match the redirect URIs configured for the application 'f81d4fae-7dec-11d0-a765-00a0c91e6bf6'.\r\nTrace ID: 0a1b2c3d-1111-2222-3333-444455556666\r\nCorrelation ID: 9f8e7d6c-1111-2222-3333-444455556666\r\nTimestamp: 2026-12-02 10:00:00Z";
const AADSTS_READABLE =
  'AADSTS700016: The sign-in was cancelled because your organisation requires a managed device. Trace ID: 0a1b2c3d-1111-2222-3333-444455556666 Correlation ID: 9f8e7d6c-1111-2222-3333-444455556666 Timestamp: 2026-12-02 10:00:00Z';

async function startPopup(onError: (m: string) => void) {
  render(<MicrosoftSignInButton clientId="client" onSuccess={vi.fn()} onError={onError} />);
  fireEvent.click(screen.getByRole('button', { name: 'Microsoft' }));
  await waitFor(() => expect(window.open).toHaveBeenCalled());
}

function postFromCallback(data: Record<string, unknown>) {
  act(() => {
    window.dispatchEvent(new MessageEvent('message', { origin: window.location.origin, data }));
  });
}

describe('Microsoft sign-in failures', () => {
  beforeEach(() => {
    vi.stubGlobal('open', vi.fn(() => ({ closed: false })));
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('never shows AADSTS codes or trace ids when Microsoft refuses in the popup', async () => {
    const onError = vi.fn();
    await startPopup(onError);
    postFromCallback({ type: 'MICROSOFT_AUTH_ERROR', error: AADSTS_WITH_IDS });
    await waitFor(() => expect(onError).toHaveBeenCalled());
    expect(onError).toHaveBeenCalledWith(FAILED);
  });

  it("keeps Microsoft's reason when it reads as a sentence, without the code and ids", async () => {
    const onError = vi.fn();
    await startPopup(onError);
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ error: 'invalid_grant', error_description: AADSTS_READABLE }), { status: 400 })));
    postFromCallback({ type: 'MICROSOFT_AUTH_SUCCESS', code: 'c' });
    await waitFor(() => expect(onError).toHaveBeenCalled());
    expect(onError).toHaveBeenCalledWith(
      `${FAILED} The sign-in was cancelled because your organisation requires a managed device.`,
    );
  });

  it("says sign-in failed, not 'Failed to fetch', when Microsoft cannot be reached", async () => {
    const onError = vi.fn();
    await startPopup(onError);
    vi.stubGlobal('fetch', vi.fn(async () => {
      throw new TypeError('Failed to fetch');
    }));
    postFromCallback({ type: 'MICROSOFT_AUTH_SUCCESS', code: 'c' });
    await waitFor(() => expect(onError).toHaveBeenCalled());
    expect(onError).toHaveBeenCalledWith(FAILED);
  });
});

describe('microsoftErrorReason', () => {
  it('drops bare codes, fetch failures and empty input', () => {
    expect(microsoftErrorReason('invalid_grant')).toBe('');
    expect(microsoftErrorReason(new TypeError('NetworkError when attempting to fetch resource.'))).toBe('');
    expect(microsoftErrorReason(undefined)).toBe('');
    expect(microsoftErrorReason('AADSTS90072: Trace ID: 0a1b')).toBe('');
  });

  it('keeps an app-written sentence as it is', () => {
    expect(microsoftErrorReason(new Error('No id token received from Microsoft.'))).toBe(
      'No id token received from Microsoft.',
    );
  });
});
