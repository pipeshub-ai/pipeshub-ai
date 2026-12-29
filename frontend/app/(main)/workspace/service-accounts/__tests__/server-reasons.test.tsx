/**
 * Service accounts: a call the server refuses says why. These panels used to
 * put `err.message` under their title only when the error was an `Error`, and
 * the API client's `ProcessedError` is a plain object, so the line under the
 * title was always empty and their toast replaced the API client's (one toast
 * shows at a time). The backend is faked at the axios adapter, so every error
 * is the `ProcessedError` the real `apiClient` rejects with.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { installMemoryStorage, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  const extras = await vi.importActual<
    typeof import('@/app/(main)/workspace/service-accounts/components/service-token-extras')
  >('@/app/(main)/workspace/service-accounts/components/service-token-extras');
  return {
    useAuthStore: auth.useAuthStore,
    logoutAndRedirect: vi.fn(),
    ServiceTokenMintExtras: extras.ServiceTokenMintExtras,
    ServiceTokenRowExtras: extras.ServiceTokenRowExtras,
  };
});
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const { en } = await import('@/lib/__tests__/test-i18n');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { installBrowserShims, renderInTheme } = await import('@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness');
const { ServiceAccountTokensPanel } = await import('../components/service-account-tokens-panel');
const { CreateServiceAccountPanel } = await import('../components/create-service-account-panel');
const { ServiceAccountDelegationsPanel } = await import('../components/service-account-delegations-panel');

const text = en.workspace.serviceAccounts;
const ACCOUNT = {
  id: '507f1f77bcf86cd799439012',
  slug: 'nightly-sync',
  fullName: 'Nightly sync',
  email: 'svc-nightly-sync-org@service.pipeshub.internal',
  isDisabled: false,
};
const refusal = (status: number, message: string) => ({
  status,
  data: { error: { code: 'HTTP_REFUSED', message, requestId: 'req-5' } },
});
const SCOPES = {
  status: 200,
  data: { scopes: [{ name: 'kb:read', description: 'Read', category: 'Knowledge Base', requiresUserConsent: true }] },
};

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description }));

beforeEach(() => {
  installBrowserShims();
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});

afterEach(() => cleanup());

describe('Service account tokens', () => {
  it("a refused new token: the panel's title over the server's reason and reference, in one toast", async () => {
    fakeApi({
      'GET /api/v1/service-tokens': { status: 200, data: { tokens: [] } },
      'GET /api/v1/service-tokens/scopes': SCOPES,
      'POST /api/v1/service-tokens': refusal(400, 'This service account already holds 10 active tokens'),
    });
    renderInTheme(<ServiceAccountTokensPanel open onOpenChange={() => {}} account={ACCOUNT} />);
    fireEvent.click(await screen.findByRole('button', { name: new RegExp(text.tokens.newToken) }));
    fireEvent.change(screen.getByPlaceholderText(text.tokens.namePlaceholder), { target: { value: 'Digest job' } });
    fireEvent.click(await screen.findByRole('checkbox', { name: /kb:read/ }));
    fireEvent.click(screen.getByRole('button', { name: text.tokens.mint }));

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.tokens.mintErrorTitle,
          description: 'This service account already holds 10 active tokens. Reference: req-5',
        },
      ])
    );
  });

  it("a refused load keeps the server's reason under the panel's title", async () => {
    fakeApi({
      'GET /api/v1/service-tokens': refusal(403, 'Only an administrator can see service tokens'),
      'GET /api/v1/service-tokens/scopes': SCOPES,
    });
    renderInTheme(<ServiceAccountTokensPanel open onOpenChange={() => {}} account={ACCOUNT} />);

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.tokens.loadErrorTitle,
          description: 'Only an administrator can see service tokens. Reference: req-5',
        },
      ])
    );
  });
});

describe('New service account', () => {
  it("a refused create: the panel's title over the server's reason and reference", async () => {
    fakeApi({ 'POST /api/v1/service-accounts': refusal(409, 'A service account named nightly-sync already exists') });
    renderInTheme(<CreateServiceAccountPanel open onOpenChange={() => {}} />);
    fireEvent.change(screen.getByPlaceholderText('nightly-sync'), { target: { value: 'nightly-sync' } });
    fireEvent.click(screen.getByRole('button', { name: text.create.submit }));

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.create.errorTitle,
          description: 'A service account named nightly-sync already exists. Reference: req-5',
        },
      ])
    );
  });
});

describe('Service account delegations', () => {
  it("a refused grant: the panel's title over the server's reason and reference", async () => {
    fakeApi({
      'GET /api/v1/service-account-delegations': { status: 200, data: { delegations: [] } },
      'GET /api/v1/service-account-delegations/events': { status: 200, data: { events: [] } },
      'POST /api/v1/service-account-delegations': refusal(404, 'No user with that email in this organization'),
    });
    renderInTheme(<ServiceAccountDelegationsPanel open onOpenChange={() => {}} account={ACCOUNT} />);
    const subject = await screen.findByPlaceholderText(text.delegations.subjectPlaceholder);
    fireEvent.change(subject, { target: { value: 'someone@example.com' } });
    fireEvent.click(screen.getByRole('button', { name: text.delegations.addConfirm }));

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.delegations.grantErrorTitle,
          description: 'No user with that email in this organization. Reference: req-5',
        },
      ])
    );
  });
});
