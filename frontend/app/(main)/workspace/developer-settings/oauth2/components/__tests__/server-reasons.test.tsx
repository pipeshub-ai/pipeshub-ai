/**
 * OAuth applications: a call the server refuses says why. One toast shows at a
 * time, so the panel's own "Failed to …" toast must not replace the API
 * client's toast, which carries the server's reason; and a load that failed
 * says why next to its Retry. The backend is faked at the axios adapter, so
 * every error is the `ProcessedError` the real `apiClient` rejects with.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/chat/components/chat-panel/expansion-panels/connectors-collections', () => ({
  CollectionsTab: () => null,
}));

const { en } = await import('@/lib/__tests__/test-i18n');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { useUserStore } = await import('@/lib/store/user-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { installBrowserShims, renderInTheme } = await import('@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness');
const { ManageOAuthApplicationPanel } = await import('../manage-oauth-application-panel');
const { CreateOAuthApplicationPanel } = await import('../create-oauth-application-panel');
const { default: Oauth2Page } = await import('../../page');

const ME = '507f1f77bcf86cd799439011';
const text = en.workspace.oauth2;
const APP = {
  id: 'a1',
  clientId: 'cid',
  name: 'Payroll',
  redirectUris: ['https://app.example/cb'],
  allowedGrantTypes: ['authorization_code'],
  allowedScopes: ['kb:read'],
  status: 'active',
  createdBy: ME,
};
const SCOPES = {
  status: 200,
  data: {
    scopes: {
      'Knowledge Base': [{ name: 'kb:read', description: 'Read', category: 'Knowledge Base', requiresUserConsent: false }],
    },
  },
};
const refusal = (status: number, message: string) => ({
  status,
  data: { error: { code: 'HTTP_REFUSED', message, requestId: 'req-3' } },
});

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description }));

beforeEach(() => {
  installBrowserShims();
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: ME, orgId: 'o1' }) });
  useUserStore.setState({
    profile: {
      userId: ME,
      firstName: null,
      lastName: null,
      fullName: 'Admin',
      email: 'admin@example.com',
      isAdmin: true,
      avatarUrl: null,
      hasLoggedIn: true,
    },
  });
});

afterEach(() => {
  cleanup();
  useUserStore.setState({ profile: null, isInitialized: false });
});

describe('Manage OAuth application', () => {
  it("a refused update: the panel's title over the server's reason and reference, in one toast", async () => {
    fakeApi({
      'GET /api/v1/oauth-clients/a1': { status: 200, data: APP },
      'GET /api/v1/oauth-clients/scopes': SCOPES,
      'PUT /api/v1/oauth-clients/a1': refusal(400, 'Redirect URIs must use https outside localhost'),
    });
    renderInTheme(<ManageOAuthApplicationPanel open onOpenChange={() => {}} clientId="a1" onSaved={() => {}} />);
    fireEvent.change(await screen.findByDisplayValue('Payroll'), { target: { value: 'Payroll v2' } });
    fireEvent.click(screen.getByRole('button', { name: text.manageApplication.saveChanges }));

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.manageApplication.saveErrorTitle,
          description: 'Redirect URIs must use https outside localhost. Reference: req-3',
        },
      ])
    );
  });

  it('a refused load says why, next to Try again', async () => {
    fakeApi({
      'GET /api/v1/oauth-clients/a1': refusal(404, 'This application was deleted'),
      'GET /api/v1/oauth-clients/scopes': SCOPES,
    });
    renderInTheme(<ManageOAuthApplicationPanel open onOpenChange={() => {}} clientId="a1" onSaved={() => {}} />);

    expect(
      await screen.findByText(`${text.manageApplication.loadError} This application was deleted. Reference: req-3`)
    ).toBeTruthy();
  });
});

describe('Create OAuth application', () => {
  it("a refused create: the panel's title over the server's reason and reference, in one toast", async () => {
    fakeApi({
      'GET /api/v1/oauth-clients/scopes': SCOPES,
      'POST /api/v1/oauth-clients': refusal(409, 'An application named My app already exists'),
    });
    renderInTheme(<CreateOAuthApplicationPanel open onOpenChange={() => {}} />);
    await screen.findAllByRole('tab');
    fireEvent.change(screen.getByLabelText(/^App name/), { target: { value: 'My app' } });
    fireEvent.change(screen.getByPlaceholderText('https://yourapp.com/callback'), {
      target: { value: 'https://example.com/callback' },
    });
    fireEvent.click(screen.getByRole('button', { name: text.create.next }));
    await screen.findByText('kb:read');
    await waitFor(() =>
      expect((screen.getByRole('button', { name: text.create.next }) as HTMLButtonElement).disabled).toBe(false)
    );
    fireEvent.click(screen.getByRole('button', { name: text.create.next }));
    fireEvent.click(await screen.findByRole('button', { name: text.create.createApp }));

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.create.errorCreateTitle,
          description: 'An application named My app already exists. Reference: req-3',
        },
      ])
    );
  });
});

describe('OAuth applications page', () => {
  it('a refused list says why, next to Try again', async () => {
    fakeApi({ 'GET /api/v1/oauth-clients': refusal(403, 'Only an administrator can see OAuth applications') });
    // The page waits for the signed-in profile before it asks for the list.
    useUserStore.setState({ isInitialized: true });
    renderInTheme(<Oauth2Page />);

    expect(
      await screen.findByText(
        `${text.errorGeneric}. Only an administrator can see OAuth applications. Reference: req-3`
      )
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: en.action.tryAgain })).toBeTruthy();
  });
});
