/**
 * Personal access tokens: a call the server refuses says why. One toast shows at
 * a time, so the panel's own "Failed to …" toast must carry the server's reason
 * (or put its title over the API client's toast) instead of replacing it, and a
 * quiet call's reason must be shown by the panel itself. The backend is faked at
 * the axios adapter, so every error is the `ProcessedError` the real `apiClient`
 * rejects with.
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
vi.mock('@/chat/components/chat-panel/expansion-panels/connectors-collections', () => ({
  CollectionsTab: () => null,
}));

const { en } = await import('@/lib/__tests__/test-i18n');
const { useAuthStore } = await import('@/lib/store/auth-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useToastStore } = await import('@/lib/store/toast-store');
const { installBrowserShims, renderInTheme } = await import('@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness');
const { EditPatAccessPanel } = await import('../components/edit-pat-access-panel');
const { CreatePatPanel } = await import('../components/create-pat-panel');
const { AgentSignIns } = await import('../components/agent-sign-ins');

const text = en.workspace.personalAccessTokens;
const refusal = (status: number, message: string, requestId = 'req-9') => ({
  status,
  data: { error: { code: 'HTTP_REFUSED', message, requestId } },
});

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description }));

const token = {
  id: 't1',
  name: 'CI token',
  scopes: ['kb:read'],
  createdAt: '2026-01-01',
  expiresAt: '2026-06-01',
  knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: [] },
};

beforeEach(() => {
  installBrowserShims();
  useToastStore.getState().clearAll();
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600, { userId: 'u1', orgId: 'o1' }) });
});

afterEach(() => cleanup());

describe('Change access (a quiet call): a refused save', () => {
  async function saveEverything() {
    renderInTheme(
      <EditPatAccessPanel token={token} onOpenChange={() => {}} onSaved={() => {}} onReload={() => Promise.resolve()} />
    );
    fireEvent.click(document.getElementById('pat-access-knowledge-limit-everything') as HTMLInputElement);
    fireEvent.click(screen.getByRole('button', { name: text.access.save }));
  }

  it("shows the server's reason and reference under the panel's title", async () => {
    fakeApi({ 'PATCH /api/v1/personal-access-tokens/t1': refusal(403, 'Only the token owner can change it') });
    await saveEverything();

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.access.errorTitle,
          description: 'Only the token owner can change it. Reference: req-9',
        },
      ])
    );
  });

  it("falls back to 'nothing changed' when the server's words are not for a reader", async () => {
    fakeApi({
      'PATCH /api/v1/personal-access-tokens/t1': { status: 400, data: { message: 'TypeError: x is undefined' } },
    });
    await saveEverything();

    await waitFor(() =>
      expect(shown()).toEqual([
        { variant: 'error', title: text.access.errorTitle, description: text.access.errorDescription },
      ])
    );
  });
});

describe('Create token: a refused create', () => {
  it("keeps the server's reason under the panel's title, in one toast", async () => {
    fakeApi({
      'GET /api/v1/personal-access-tokens/scopes': {
        status: 200,
        data: { scopes: [{ name: 'kb:read', description: 'Read', category: 'Knowledge Base' }] },
      },
      'POST /api/v1/personal-access-tokens': refusal(400, 'You already have 20 tokens; revoke one first'),
    });
    renderInTheme(<CreatePatPanel open onOpenChange={() => {}} />);
    fireEvent.change(await screen.findByLabelText(/^Token name/), { target: { value: 'CI token' } });
    await screen.findByText('kb:read');
    fireEvent.click(screen.getByRole('button', { name: text.create.createButton }));

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: text.create.errorCreateTitle,
          description: 'You already have 20 tokens; revoke one first. Reference: req-9',
        },
      ])
    );
  });

  it('says why the permissions did not load, next to Retry', async () => {
    fakeApi({ 'GET /api/v1/personal-access-tokens/scopes': refusal(403, 'Personal access tokens are turned off') });
    renderInTheme(<CreatePatPanel open onOpenChange={() => {}} />);

    expect(
      await screen.findByText(
        `${text.create.scopesLoadError} Personal access tokens are turned off. Reference: req-9`
      )
    ).toBeTruthy();
  });
});

describe('Agent sign-ins', () => {
  it('says why the list did not load', async () => {
    fakeApi({ 'GET /api/v1/agent/registrations': refusal(403, 'Agent sign-in is turned off for this organization') });
    renderInTheme(<AgentSignIns />);

    expect(
      await screen.findByText(
        `${en.workspace.agentSignIns.loadError} Agent sign-in is turned off for this organization. Reference: req-9`
      )
    ).toBeTruthy();
  });
});
