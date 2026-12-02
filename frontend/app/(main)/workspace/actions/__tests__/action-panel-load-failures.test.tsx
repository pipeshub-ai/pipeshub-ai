import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import testI18n from '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { BuilderSidebarToolset, RegistryToolsetRow } from '@/app/(main)/toolsets/api';

const api = vi.hoisted(() => ({
  getToolsetRegistrySchema: vi.fn(),
  listToolsetOAuthConfigs: vi.fn(async () => []),
  createToolsetInstance: vi.fn(async () => ({})),
  updateToolsetInstance: vi.fn(async () => ({ instance: { auth: {} } })),
  getToolsetInstance: vi.fn(),
}));

vi.mock('@/app/(main)/toolsets/api', async (importOriginal) => ({
  ...(await importOriginal<object>()),
  ToolsetsApi: api,
}));
vi.mock('@/config', () => ({ ToolsetToolRulesDialog: () => null, useAuthStore: () => null }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui', () => ({ ConnectorIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/lib/hooks/use-secret-reveal-available', () => ({
  useSecretRevealAvailable: () => false,
  useRevealScope: () => () => () => true,
}));
vi.mock('@/lib/hooks/use-frontend-public-url', () => ({ useFrontendPublicUrl: () => 'https://ph.example.com' }));
vi.mock('@/app/(main)/agents/agent-builder/hooks/use-toolset-oauth-popup-flow', () => ({
  useToolsetOauthPopupFlow: () => ({ authenticating: false, beginOAuth: vi.fn(), stopOAuthUi: () => {} }),
}));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/lib/api', () => ({ apiClient: { post: vi.fn(() => new Promise(() => {})) }, isProcessedError: () => false }));

import { ActionSetupPanel } from '@/app/(main)/workspace/actions/components/action-setup-panel';
import { AdminManageActionPanel } from '@/app/(main)/workspace/actions/components/admin-manage-action-panel';

const SCHEMA = {
  toolset: {
    config: {
      auth: {
        schemas: {
          API_TOKEN: { fields: [{ name: 'baseUrl', displayName: 'Base URL', fieldType: 'URL', required: true, usage: 'CONFIGURE' }] },
        },
      },
    },
  },
};
const REGISTRY: RegistryToolsetRow = {
  name: 'jira', displayName: 'Jira', description: '', category: 'app', appGroup: '', iconPath: '',
  supportedAuthTypes: ['API_TOKEN'], toolCount: 1,
};

function instance(overrides: Partial<BuilderSidebarToolset> = {}): BuilderSidebarToolset {
  return {
    name: 'jira', normalized_name: 'jira', displayName: 'Jira', description: '', iconPath: '', category: 'app',
    toolCount: 1, tools: [], isConfigured: true, isAuthenticated: true, isFromRegistry: false,
    instanceId: 'inst-1', instanceName: 'Team Jira', toolsetType: 'jira', authType: 'API_TOKEN',
    auth: { baseUrl: 'https://old.example.com' }, ...overrides,
  } as BuilderSidebarToolset;
}

const schemaError = () =>
  screen.queryByText(testI18n.t('workspace.actions.errors.schemaLoadFailed', { name: 'Jira' }));
const savedError = () => screen.queryByText(testI18n.t('workspace.actions.errors.savedSettingsLoadFailed'));
const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement;
const field = () => document.querySelector('[data-ph-field="baseUrl"] input') as HTMLInputElement;

const manage = (row = instance()) =>
  renderInTheme(<AdminManageActionPanel instance={row} onClose={vi.fn()} onSaved={vi.fn()} onDeleted={vi.fn()} />);
const rename = () =>
  fireEvent.change(screen.getByDisplayValue('Team Jira'), { target: { value: 'Renamed' } });

beforeEach(() => {
  installBrowserShims();
  api.getToolsetRegistrySchema.mockResolvedValue(SCHEMA);
  api.getToolsetInstance.mockResolvedValue({ auth: { baseUrl: 'https://saved.example.com' } });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('action setup panel', () => {
  const setup = (props: Partial<React.ComponentProps<typeof ActionSetupPanel>> = {}) =>
    renderInTheme(
      <ActionSetupPanel open registryRow={REGISTRY} onOpenChange={vi.fn()} onCreated={vi.fn()} {...props} />,
    );

  it('says the setup fields did not load and does not create without them', async () => {
    api.getToolsetRegistrySchema.mockRejectedValue({ message: 'boom' });
    setup();

    await waitFor(() => expect(schemaError()).toBeTruthy());
    expect(screen.queryByText(testI18n.t('agentBuilder.noCredentialFields'))).toBeNull();
    expect(button('Create').disabled).toBe(true);
    fireEvent.click(button('Create'));
    expect(api.createToolsetInstance).not.toHaveBeenCalled();
  });

  it('creates as before when the fields load', async () => {
    setup();
    await waitFor(() => expect(field()).toBeTruthy());

    expect(schemaError()).toBeNull();
    fireEvent.change(field(), { target: { value: 'https://new.example.com' } });
    fireEvent.click(button('Create'));
    await waitFor(() => expect(api.createToolsetInstance).toHaveBeenCalledWith(
      expect.objectContaining({ authConfig: { baseUrl: 'https://new.example.com' } }),
    ));
  });

  it('does not save a personal edit whose saved settings did not load', async () => {
    api.getToolsetInstance.mockRejectedValue({ message: 'boom' });
    setup({ scope: 'personal', editInstance: instance() });

    await waitFor(() => expect(savedError()).toBeTruthy());
    await waitFor(() => expect(field()).toBeTruthy());
    fireEvent.change(field(), { target: { value: 'https://new.example.com' } });
    expect(button('Save').disabled).toBe(true);
    fireEvent.click(button('Save'));
    expect(api.updateToolsetInstance).not.toHaveBeenCalled();
  });

  it('holds a personal edit until its saved settings arrive', async () => {
    let arrive: (v: unknown) => void = () => {};
    api.getToolsetInstance.mockReturnValue(new Promise((resolve) => { arrive = resolve; }));
    setup({ scope: 'personal', editInstance: instance() });

    await waitFor(() => expect(field()).toBeTruthy());
    expect(button('Save').disabled).toBe(true);
    arrive({ auth: { baseUrl: 'https://saved.example.com' } });
    await waitFor(() => expect(button('Save').disabled).toBe(false));
    expect(field().value).toBe('https://saved.example.com');
  });
});

describe('admin manage action panel', () => {
  it('does not save while the saved settings are still loading', async () => {
    api.getToolsetInstance.mockReturnValue(new Promise(() => {}));
    manage();

    await waitFor(() => expect(api.getToolsetInstance).toHaveBeenCalled());
    rename();
    expect(button('Save').disabled).toBe(true);
    fireEvent.click(button('Save'));
    expect(api.updateToolsetInstance).not.toHaveBeenCalled();
  });

  it('does not save over settings it could not read', async () => {
    api.getToolsetInstance.mockRejectedValue({ message: 'boom' });
    manage();

    await waitFor(() => expect(savedError()).toBeTruthy());
    await waitFor(() => expect(field()).toBeTruthy());
    rename();
    expect(button('Save').disabled).toBe(true);
    fireEvent.click(button('Save'));
    expect(api.updateToolsetInstance).not.toHaveBeenCalled();
  });

  it('says the setup fields did not load, and a rename still saves without touching credentials', async () => {
    api.getToolsetRegistrySchema.mockRejectedValue({ message: 'boom' });
    manage();

    await waitFor(() => expect(schemaError()).toBeTruthy());
    expect(screen.queryByText(testI18n.t('workspace.actions.manage.nonOAuthHint'))).toBeNull();
    rename();
    await waitFor(() => expect(button('Save').disabled).toBe(false));
    fireEvent.click(button('Save'));
    await waitFor(() => expect(api.updateToolsetInstance).toHaveBeenCalledWith('inst-1', { instanceName: 'Renamed' }));
  });

  it('does not send an OAuth save built without its setup fields', async () => {
    api.getToolsetRegistrySchema.mockRejectedValue({ message: 'boom' });
    manage(instance({ authType: 'OAUTH' }));

    await waitFor(() => expect(schemaError()).toBeTruthy());
    rename();
    expect(button('Save').disabled).toBe(true);
  });

  it('saves as before when both load', async () => {
    manage();
    await waitFor(() => expect(field()?.value).toBe('https://saved.example.com'));

    expect(savedError()).toBeNull();
    expect(schemaError()).toBeNull();
    rename();
    fireEvent.click(button('Save'));
    await waitFor(() => expect(api.updateToolsetInstance).toHaveBeenCalledWith('inst-1', {
      instanceName: 'Renamed', authConfig: { baseUrl: 'https://saved.example.com' },
    }));
  });

  it('leaves an OAuth action saveable when the instance read fails', async () => {
    api.getToolsetInstance.mockRejectedValue({ message: 'boom' });
    manage(instance({ authType: 'OAUTH' }));

    await waitFor(() => expect(api.getToolsetInstance).toHaveBeenCalled());
    rename();
    await waitFor(() => expect(button('Save').disabled).toBe(false));
    expect(savedError()).toBeNull();
  });
});

describe('admin manage action panel, OAuth', () => {
  it('does not save while the setup fields are still loading', async () => {
    api.getToolsetRegistrySchema.mockReturnValue(new Promise(() => {}));
    manage(instance({ authType: 'OAUTH' }));

    await waitFor(() => expect(api.getToolsetRegistrySchema).toHaveBeenCalled());
    rename();
    expect(button('Save').disabled).toBe(true);
    fireEvent.click(button('Save'));
    expect(api.updateToolsetInstance).not.toHaveBeenCalled();
  });
});
