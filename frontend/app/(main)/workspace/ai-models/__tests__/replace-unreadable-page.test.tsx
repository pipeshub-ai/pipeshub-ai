import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

// The real AIModelsApi, SWR cache, hook and page run; only the HTTP calls are stubbed.
const api = vi.hoisted(() => ({
  getRegistry: vi.fn(),
  getAllModels: vi.fn(),
  addProvider: vi.fn(),
}));
const state = vi.hoisted(() => ({ isAdmin: true, dialog: null as null | Record<string, any> }));
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  apiClient: {
    get: async (url: string, config?: { params?: unknown }) => ({
      data: await (url.endsWith('/ai-models/registry') ? api.getRegistry(config?.params) : api.getAllModels()),
    }),
    post: async (url: string, body: unknown) => ({ data: await api.addProvider(url, body) }),
  },
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn() }) }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (select: (s: unknown) => unknown) => select({}),
  selectIsAdmin: () => state.isAdmin,
  selectIsProfileInitialized: () => true,
}));
vi.mock('@/app/components/ui/service-gate', () => ({ ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</> }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/(main)/workspace/components', () => ({ DestructiveTypedConfirmationDialog: () => null }));
vi.mock('../components/rotate-credentials-dialog', () => ({ RotateCredentialsDialog: () => null }));
vi.mock('../components/identity-forwarding-dialog', () => ({ IdentityForwardingDialog: () => null }));
vi.mock('../components/identity-policy-dialog', () => ({ IdentityPolicyDialog: () => null }));
vi.mock('../components/model-config-dialog', () => ({
  ModelConfigDialog: (props: Record<string, any>) => {
    state.dialog = props;
    return props.open ? <div data-testid="dialog" data-replace={String(props.replaceUnreadable)} /> : null;
  },
}));
vi.mock('../components', () => ({
  ModelRolesSection: () => <div data-testid="roles" />,
  ProviderGrid: ({
    providers,
    onAdd,
    belowHeader,
  }: {
    providers: { providerId: string }[];
    onAdd: (p: unknown, c: string) => void;
    belowHeader?: React.ReactNode;
  }) => (
    <>
      {belowHeader}
      <button data-testid="grid-add" onClick={() => onAdd(providers[0], 'text_generation')}>
        add
      </button>
    </>
  ),
}));

import AIModelsPage from '../aiModelsPage';
import { AIModelsApi } from '../api';
import { clearSessionCache } from '@/lib/api/session-cache';

const unreadable = {
  type: 'SERVER_ERROR',
  statusCode: 503,
  originalError: { response: { status: 503, data: { error: { code: 'CONFIG_UNREADABLE' } } } },
};
const page = () =>
  render(
    <Theme>
      <AIModelsPage />
    </Theme>,
  );

beforeEach(() => {
  // Each test is a new session: nothing cached from another test answers for it.
  clearSessionCache();
  state.isAdmin = true;
  state.dialog = null;
  api.getRegistry.mockResolvedValue({ providers: [{ providerId: 'openAI', fields: {} }] });
});
afterEach(() => {
  cleanup();
  api.getRegistry.mockReset();
  api.getAllModels.mockReset();
  api.addProvider.mockReset();
});

describe('AI models page: explicit replace of stored models that cannot be read', () => {
  it('offers "Replace stored settings", which opens the provider grid and then the add dialog in replace mode', async () => {
    api.getAllModels.mockRejectedValue(unreadable);
    page();
    await screen.findByTestId('stored-settings-banner');
    expect(screen.queryByTestId('grid-add')).toBeNull();

    fireEvent.click(screen.getByTestId('stored-settings-replace'));
    fireEvent.click(await screen.findByTestId('grid-add'));

    const dialog = await screen.findByTestId('dialog');
    expect(dialog.getAttribute('data-replace')).toBe('true');
    expect(state.dialog?.mode).toBe('add');
    expect(screen.queryByTestId('roles')).toBeNull(); // nothing that edits the unreadable models is offered
  });

  it('a normal add (models readable) is not a replacement', async () => {
    api.getAllModels.mockResolvedValue({ models: {} });
    page();
    fireEvent.click(await screen.findByTestId('grid-add'));
    expect((await screen.findByTestId('dialog')).getAttribute('data-replace')).toBe('false');
    expect(screen.queryByTestId('stored-settings-replace')).toBeNull();
  });

  it('a non-admin sees neither the page nor the button', async () => {
    state.isAdmin = false;
    api.getAllModels.mockRejectedValue(unreadable);
    page();
    await waitFor(() => expect(screen.queryByTestId('stored-settings-replace')).toBeNull());
    expect(screen.queryByTestId('stored-settings-banner')).toBeNull();
  });

  it('after a successful replacement the models are reloaded and the banner goes away', async () => {
    api.getAllModels.mockRejectedValueOnce(unreadable).mockResolvedValue({ models: {} });
    page();
    fireEvent.click(await screen.findByTestId('stored-settings-replace'));
    fireEvent.click(await screen.findByTestId('grid-add'));
    await screen.findByTestId('dialog');

    // What the dialog does on a successful save: the real API call, then onSaved.
    api.addProvider.mockResolvedValue({});
    const loadsBeforeSave = api.getAllModels.mock.calls.length;
    await act(async () => {
      await AIModelsApi.addProvider({
        modelType: 'llm',
        provider: 'openAI',
        configuration: { apiKey: 'fresh' },
        replaceUnreadable: state.dialog?.replaceUnreadable,
      });
      state.dialog?.onSaved({ mode: 'add', modelName: 'm', modelCategory: 'llm' });
    });

    expect(api.addProvider.mock.calls[0][1]).toMatchObject({ replaceUnreadable: true });
    await waitFor(() => expect(screen.queryByTestId('stored-settings-banner')).toBeNull());
    // Reloaded after the save (the write revalidates the models), and the reloads settle.
    expect(api.getAllModels.mock.calls.length).toBeGreaterThan(loadsBeforeSave);
    const settled = api.getAllModels.mock.calls.length;
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(api.getAllModels.mock.calls.length).toBe(settled);
    // Replace mode is over: the normal page is back, and the next add is an ordinary one.
    expect(screen.getByTestId('roles')).toBeTruthy();
    expect(screen.getByTestId('dialog').getAttribute('data-replace')).toBe('false');
  });
});
