import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { RegistryToolsetRow } from '@/app/(main)/toolsets/api';

/** Toolset instances and OAuth apps recover from stored settings that cannot be read through an explicit replace. */

const api = vi.hoisted(() => ({
  getToolsetRegistrySchema: vi.fn(),
  listToolsetOAuthConfigs: vi.fn(async () => [{ _id: 'old-app', oauthInstanceName: 'Old app' }]),
  createToolsetInstance: vi.fn(async (body: Record<string, unknown>) => ({ _id: 'new-1', ...body })),
  getRegistryToolsets: vi.fn(),
}));

vi.mock('@/app/(main)/toolsets/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/toolsets/api')>()),
  ToolsetsApi: api,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui', () => ({ ConnectorIcon: () => null }));
vi.mock('@/lib/branding', () => ({ useBrand: () => ({ docsHref: () => 'https://docs.example' }) }));
vi.mock('@/lib/api', () => ({ apiClient: { post: vi.fn(() => new Promise(() => {})) }, isProcessedError: () => false }));

import { ActionSetupPanel } from '../components/action-setup-panel';
import { ActionTypeDetailsLayout } from '../components/action-type-details-layout';
import { ReplaceTypePicker } from '../components/replace-type-picker';
import { useActionsStore } from '../store';

const JIRA = {
  toolset: {
    config: {
      auth: {
        schemas: {
          API_TOKEN: {
            fields: [
              { name: 'baseUrl', displayName: 'Base URL', fieldType: 'URL', required: true, usage: 'CONFIGURE' },
              { name: 'apiToken', displayName: 'API token', fieldType: 'PASSWORD', required: true, usage: 'CONFIGURE', isSecret: true },
              // An optional secret: the server's replacement table does not require it, so neither does the form.
              { name: 'proxyPassword', displayName: 'Proxy password', fieldType: 'PASSWORD', required: false, usage: 'CONFIGURE', isSecret: true },
            ],
          },
        },
      },
    },
  },
};
const GMAIL = {
  toolset: {
    config: {
      auth: {
        schemas: {
          OAUTH: {
            fields: [
              { name: 'clientId', displayName: 'Client ID', fieldType: 'TEXT', required: true, usage: 'BOTH' },
              { name: 'clientSecret', displayName: 'Client secret', fieldType: 'PASSWORD', required: true, usage: 'BOTH', isSecret: true },
            ],
          },
        },
      },
    },
  },
};

const row = (name: string, auth: string[]): RegistryToolsetRow => ({
  name, displayName: name === 'jira' ? 'Jira' : 'Gmail', description: '', category: 'app', appGroup: '',
  iconPath: '', supportedAuthTypes: auth, toolCount: 1,
});

const field = (name: string): HTMLInputElement => document.querySelector(`[data-ph-field="${name}"] input`) as HTMLInputElement;

async function panel(props: Partial<React.ComponentProps<typeof ActionSetupPanel>>) {
  renderInTheme(
    <ActionSetupPanel open registryRow={row('jira', ['API_TOKEN'])} onOpenChange={vi.fn()} onCreated={vi.fn()} {...props} />,
  );
  await waitFor(() => expect(document.querySelector('[data-ph-field]')).toBeTruthy());
}

const unreadable = { response: { status: 503, data: { error: { code: 'CONFIG_UNREADABLE' } } } };

beforeEach(() => {
  installBrowserShims();
  api.getToolsetRegistrySchema.mockImplementation(async (type: string) => (type === 'jira' ? JIRA : GMAIL));
  api.getRegistryToolsets.mockResolvedValue({ toolsets: [row('jira', ['API_TOKEN']), row('gmail', ['OAUTH'])], hasNext: false, total: 2 });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useActionsStore.getState().reset();
});

describe('the banner on the type page offers the replace to admins only', () => {
  const layout = (onReplaceStoredSettings?: () => void) =>
    render(
      <Theme>
        <ActionTypeDetailsLayout
          scope="team" registryRow={null} instances={[]} isLoading={false} onBack={() => undefined}
          onAddInstance={() => undefined} onAuthenticateInstance={() => undefined} onConfigureInstance={() => undefined}
          storedSettingsError="unreadable" onReplaceStoredSettings={onReplaceStoredSettings}
        />
      </Theme>,
    );

  it('shows "Replace stored settings" and calls the handler', () => {
    const onReplace = vi.fn();
    layout(onReplace);
    fireEvent.click(screen.getByTestId('stored-settings-replace'));
    expect(onReplace).toHaveBeenCalledOnce();
  });

  it('shows no button without the handler (not an admin)', () => {
    layout(undefined);
    expect(screen.queryByTestId('stored-settings-replace')).toBeNull();
  });
});

describe('the setup form in replace mode', () => {
  it('requires the registry\'s required secret, and sends nothing without it', async () => {
    await panel({ replaceUnreadable: true });
    expect(screen.getByTestId('stored-settings-replacing').textContent).toContain('every required secret');
    fireEvent.change(field('baseUrl'), { target: { value: 'https://me.atlassian.net' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(screen.getAllByText(/required/i).length).toBeGreaterThan(0));
    expect(api.createToolsetInstance).not.toHaveBeenCalled();
  });

  it('sends replaceUnreadable: true with every required secret supplied, the optional one left blank', async () => {
    await panel({ replaceUnreadable: true });
    fireEvent.change(field('baseUrl'), { target: { value: 'https://me.atlassian.net' } });
    fireEvent.change(field('apiToken'), { target: { value: 'fresh-token' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(api.createToolsetInstance).toHaveBeenCalledOnce());
    expect(api.createToolsetInstance.mock.calls[0][0]).toMatchObject({
      toolsetType: 'jira', authType: 'API_TOKEN', replaceUnreadable: true,
      authConfig: { baseUrl: 'https://me.atlassian.net', apiToken: 'fresh-token' },
    });
  });

  it('an ordinary save never carries the flag', async () => {
    await panel({});
    expect(screen.queryByTestId('stored-settings-replacing')).toBeNull();
    fireEvent.change(field('baseUrl'), { target: { value: 'https://me.atlassian.net' } });
    fireEvent.change(field('apiToken'), { target: { value: 'token' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(api.createToolsetInstance).toHaveBeenCalledOnce());
    expect(api.createToolsetInstance.mock.calls[0][0]).not.toHaveProperty('replaceUnreadable');
  });

  it('enters a new OAuth app in full instead of picking the unreadable list, and sends the flag', async () => {
    await panel({ registryRow: row('gmail', ['OAUTH']), replaceUnreadable: true });
    expect(screen.queryByText('Old app')).toBeNull();
    fireEvent.change(field('clientId'), { target: { value: 'new-client' } });
    fireEvent.change(field('clientSecret'), { target: { value: 'new-secret' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(api.createToolsetInstance).toHaveBeenCalledOnce());
    expect(api.createToolsetInstance.mock.calls[0][0]).toMatchObject({
      authType: 'OAUTH', replaceUnreadable: true, authConfig: { clientId: 'new-client', clientSecret: 'new-secret' },
    });
    expect(api.createToolsetInstance.mock.calls[0][0]).not.toHaveProperty('oauthConfigId');
  });

  it('a save that fails because the OAuth apps cannot be read offers the replace, and the retry carries the flag', async () => {
    api.createToolsetInstance.mockRejectedValueOnce(unreadable);
    await panel({});
    fireEvent.change(field('baseUrl'), { target: { value: 'https://me.atlassian.net' } });
    fireEvent.change(field('apiToken'), { target: { value: 'fresh-token' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));
    fireEvent.click(await screen.findByTestId('stored-settings-replace'));
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));
    await waitFor(() => expect(api.createToolsetInstance).toHaveBeenCalledTimes(2));
    expect(api.createToolsetInstance.mock.calls[0][0]).not.toHaveProperty('replaceUnreadable');
    expect(api.createToolsetInstance.mock.calls[1][0]).toMatchObject({ replaceUnreadable: true });
  });
});

describe('the store and the catalog picker', () => {
  it('opens the setup form in replace mode only when asked', () => {
    useActionsStore.getState().openSetupPanel(row('jira', ['API_TOKEN']));
    expect(useActionsStore.getState().replaceUnreadable).toBe(false);
    useActionsStore.getState().openSetupPanel(row('jira', ['API_TOKEN']), { replaceUnreadable: true });
    expect(useActionsStore.getState().replaceUnreadable).toBe(true);
    useActionsStore.getState().closeSetupPanel();
    expect(useActionsStore.getState().replaceUnreadable).toBe(false);
  });

  it('lists the actions that take credentials, from the registry, and hands the chosen one back', async () => {
    api.getRegistryToolsets.mockResolvedValue({
      toolsets: [row('jira', ['API_TOKEN']), row('gmail', ['OAUTH']), { ...row('calculator', ['NONE']), displayName: 'Calculator' }],
      hasNext: false, total: 3,
    });
    const onPick = vi.fn();
    renderInTheme(<ReplaceTypePicker onPick={onPick} />);
    expect(await screen.findByTestId('replace-type-picker')).toBeTruthy();
    await waitFor(() => expect(api.getRegistryToolsets).toHaveBeenCalled());
    fireEvent.click(screen.getByTestId('replace-type-trigger'));
    expect(await screen.findByRole('option', { name: 'Jira' })).toBeTruthy();
    expect(screen.queryByRole('option', { name: 'Calculator' })).toBeNull();
    fireEvent.click(screen.getByRole('option', { name: 'Gmail' }));
    expect(onPick).toHaveBeenCalledWith(expect.objectContaining({ name: 'gmail' }));
  });
});
