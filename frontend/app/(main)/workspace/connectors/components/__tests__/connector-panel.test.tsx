import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, screen, fireEvent, cleanup, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({
  getConnectorSchema: vi.fn(),
  getConnectorConfig: vi.fn(),
  createConnectorInstance: vi.fn(),
  saveAuthConfig: vi.fn(),
  saveFiltersSyncConfig: vi.fn(),
  toggleConnector: vi.fn(),
  getOAuthAuthorizationUrl: vi.fn(),
  listOAuthConfigs: vi.fn(),
  getOAuthConfig: vi.fn(),
  getFilterFieldOptions: vi.fn(),
}));
vi.mock('../../api', () => ({ ConnectorsApi: api }));

const routerPush = vi.fn();
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: routerPush, replace: vi.fn() }),
}));

// The reveal hook reaches '@/lib/api', which loads '@/config' while the mock below is still being built.
vi.mock('@/lib/hooks/use-secret-reveal-available', () => ({
  REVEAL_PARAMS: { reveal: 'true' },
  useSecretRevealAvailable: () => false,
  useRevealScope: () => () => () => true,
}));

vi.mock('@/config', async () => {
  const { OAuthAppSelector } = await import('../authenticate-tab/oauth-app-selector');
  return { OAuthAppSelector, PermissionLockIcon: () => null, ConnectorConfigureExtras: () => null };
});
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/ConnectorIcon', () => ({ ConnectorIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({
  LottieLoader: ({ label }: { label?: string }) => <div role="status">{label}</div>,
}));
vi.mock('next/link', () => ({
  default: ({ href, children }: { href: string; children: React.ReactNode }) => (
    <a href={href}>{children}</a>
  ),
}));

import { ConnectorPanel } from '../connector-panel';
import { useConnectorsStore } from '../../store';
import type { AuthSchemaField } from '../../types';
import {
  installDomShims,
  renderInTheme,
  signInAs,
  inputByLabel,
  makeConnector,
  makeSchema,
  makeConfig,
  makeInstance,
  toasts,
  clearToasts,
} from '../../__tests__/fixtures';

const SECRET = 'tok_live_do_not_log';

const nextButton = () => screen.getByRole('button', { name: /^(Next|Create connector)$/ });
const saveButton = () => screen.getByRole('button', { name: 'Save configuration' });

function startCreate(connector = makeConnector()) {
  useConnectorsStore.getState().openPanel(connector, undefined, 'team');
  return renderInTheme(<ConnectorPanel />);
}

async function startEdit(overrides: Parameters<typeof makeInstance>[0] = {}) {
  const instance = makeInstance(overrides);
  useConnectorsStore.getState().openPanel(instance, instance._key, 'team');
  const view = renderInTheme(<ConnectorPanel />);
  await waitFor(() => expect(screen.queryByText('Loading configuration…')).toBeNull());
  return view;
}

function fillCredentials(values: { name?: string; url?: string; email?: string; token?: string }) {
  if (values.name !== undefined) {
    fireEvent.change(screen.getByPlaceholderText('e.g. Production Jira'), {
      target: { value: values.name },
    });
  }
  if (values.url !== undefined) {
    const url = inputByLabel('Site URL');
    fireEvent.change(url, { target: { value: values.url } });
    fireEvent.blur(url);
  }
  if (values.email !== undefined) {
    fireEvent.change(inputByLabel('Account email'), { target: { value: values.email } });
  }
  if (values.token !== undefined) {
    fireEvent.change(inputByLabel('API token'), { target: { value: values.token } });
  }
}

beforeEach(() => {
  installDomShims();
  useConnectorsStore.getState().reset();
  clearToasts();
  signInAs('admin');
  routerPush.mockReset();
  for (const fn of Object.values(api)) fn.mockReset();
  api.getConnectorSchema.mockResolvedValue({ success: true, schema: makeSchema() });
  api.getConnectorConfig.mockResolvedValue(makeConfig());
  api.createConnectorInstance.mockResolvedValue({ connector: { connectorId: 'new-1' } });
  api.saveAuthConfig.mockResolvedValue({});
  api.saveFiltersSyncConfig.mockResolvedValue({});
  api.toggleConnector.mockResolvedValue({});
  api.listOAuthConfigs.mockResolvedValue({ oauthConfigs: [] });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('ConnectorPanel: opening', () => {
  it('shows a loading state until the connector schema arrives', async () => {
    let resolveSchema: (v: unknown) => void = () => {};
    api.getConnectorSchema.mockReturnValue(new Promise((r) => (resolveSchema = r)));
    startCreate();

    expect(await screen.findByRole('status')).toHaveProperty('textContent', 'Loading configuration…');
    expect(screen.getAllByText('Set up Jira').length).toBeGreaterThan(0);

    resolveSchema({ success: true, schema: makeSchema() });
    expect(await screen.findByText('API Token credentials')).toBeTruthy();
    expect(screen.queryByRole('status')).toBeNull();
    expect(api.getConnectorSchema).toHaveBeenCalledWith('Jira');
  });

  it('stops loading when the schema cannot be fetched', async () => {
    api.getConnectorSchema.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down' });
    startCreate();

    await waitFor(() => expect(screen.queryByRole('status')).toBeNull());
    expect(nextButton()).toBeTruthy();
  });

  it('keeps Configure locked while a new instance has no credentials yet', async () => {
    startCreate();
    await screen.findByText('API Token credentials');

    const configureTab = screen.getByRole('tab', { name: /Configure records/ });
    expect(configureTab.hasAttribute('disabled')).toBe(true);
  });

  it('closes when the user cancels', async () => {
    startCreate();
    await screen.findByText('API Token credentials');

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(useConnectorsStore.getState().isPanelOpen).toBe(false);
    expect(screen.queryAllByText('Set up Jira')).toEqual([]);
  });
});

describe('ConnectorPanel: validating credentials', () => {
  it("suggests the connector's name as the instance name", async () => {
    startCreate();
    await screen.findByText('API Token credentials');
    expect((screen.getByPlaceholderText('e.g. Production Jira') as HTMLInputElement).value).toBe('Jira');
  });

  it('keeps Next disabled without an instance name, and says why under the field once it is left', async () => {
    startCreate();
    await screen.findByText('API Token credentials');
    fillCredentials({ name: '   ' });

    expect((nextButton() as HTMLButtonElement).disabled).toBe(true);
    const nameInput = screen.getByPlaceholderText('e.g. Production Jira');
    fireEvent.blur(nameInput);

    expect(await screen.findByText('Enter an instance name.')).toBeTruthy();
    expect(nameInput.getAttribute('aria-invalid')).toBe('true');
    fireEvent.click(nextButton());
    expect(api.createConnectorInstance).not.toHaveBeenCalled();
  });

  it('names every missing required credential', async () => {
    startCreate();
    await screen.findByText('API Token credentials');
    fillCredentials({ name: 'Jira Eng' });

    fireEvent.click(nextButton());

    expect(await screen.findByText('Site URL is required')).toBeTruthy();
    expect(screen.getByText('Account email is required')).toBeTruthy();
    expect(screen.getByText('API token is required')).toBeTruthy();
    expect(api.createConnectorInstance).not.toHaveBeenCalled();
  });

  it('rejects a site address that is not a web URL', async () => {
    startCreate();
    await screen.findByText('API Token credentials');
    fillCredentials({ name: 'Jira Eng', url: 'ftp://files.acme.com', email: 'a@b.co', token: SECRET });

    fireEvent.click(nextButton());

    expect(await screen.findByText('Site URL must use http or https')).toBeTruthy();
    expect(api.createConnectorInstance).not.toHaveBeenCalled();
  });

  it('treats whitespace as an empty credential', async () => {
    startCreate();
    await screen.findByText('API Token credentials');
    fillCredentials({ name: 'Jira Eng', url: 'acme.atlassian.net', email: 'a@b.co', token: '   ' });

    fireEvent.click(nextButton());

    expect(await screen.findByText('API token is required')).toBeTruthy();
  });
});

describe('ConnectorPanel: creating an instance', () => {
  it('sends trimmed credentials, confirms, and moves on to Configure', async () => {
    api.getConnectorConfig.mockResolvedValue(makeConfig({ name: 'Jira Eng' }));
    startCreate();
    await screen.findByText('API Token credentials');
    fillCredentials({
      name: '  Jira Eng ',
      url: 'acme.atlassian.net',
      email: ' ops@acme.com ',
      token: ` ${SECRET} `,
    });

    fireEvent.click(nextButton());

    await waitFor(() => expect(api.createConnectorInstance).toHaveBeenCalledTimes(1));
    expect(api.createConnectorInstance).toHaveBeenCalledWith({
      connectorType: 'Jira',
      instanceName: 'Jira Eng',
      scope: 'team',
      authType: 'API_TOKEN',
      config: {
        auth: {
          baseUrl: 'https://acme.atlassian.net',
          email: 'ops@acme.com',
          apiToken: SECRET,
          connectorScope: 'team',
        },
      },
      baseUrl: window.location.origin,
    });
    await waitFor(() =>
      expect(toasts().map((t) => t.title)).toContain(
        "Connector instance 'Jira Eng' created successfully"
      )
    );
    expect(api.getConnectorConfig).toHaveBeenCalledWith('new-1');
    await waitFor(() => expect(useConnectorsStore.getState().panelActiveTab).toBe('configure'));
    expect(screen.getByRole('tab', { name: /Configure records/ }).getAttribute('aria-selected')).toBe(
      'true'
    );
  });

  it('never writes the secret to the console or the page text during the flow', async () => {
    const spies = (['log', 'info', 'debug', 'warn', 'error'] as const).map((m) =>
      vi.spyOn(console, m).mockImplementation(() => {})
    );
    startCreate();
    await screen.findByText('API Token credentials');
    fillCredentials({ name: 'Jira Eng', url: 'acme.atlassian.net', email: 'a@b.co', token: SECRET });

    fireEvent.click(nextButton());
    await waitFor(() => expect(useConnectorsStore.getState().panelActiveTab).toBe('configure'));

    const logged = spies.flatMap((s) => s.mock.calls).map((args) => {
      try {
        return JSON.stringify(args);
      } catch {
        return String(args);
      }
    });
    expect(logged.filter((line) => line.includes(SECRET))).toEqual([]);
    expect(document.body.textContent ?? '').not.toContain(SECRET);
  });

  it('stays on the credentials step and lets the user retry when creating fails', async () => {
    api.createConnectorInstance.mockRejectedValue({
      type: 'CONFLICT',
      message: 'An instance with this name already exists.',
      statusCode: 409,
    });
    startCreate();
    await screen.findByText('API Token credentials');
    fillCredentials({ name: 'Jira Eng', url: 'acme.atlassian.net', email: 'a@b.co', token: SECRET });

    fireEvent.click(nextButton());

    await waitFor(() => expect(api.createConnectorInstance).toHaveBeenCalled());
    await waitFor(() => expect(nextButton().hasAttribute('disabled')).toBe(false));
    expect(useConnectorsStore.getState().panelActiveTab).toBe('authenticate');
    expect(useConnectorsStore.getState().panelConnectorId).toBeNull();
    expect(toasts().map((t) => t.title)).not.toContain(
      "Connector instance 'Jira Eng' created successfully"
    );
    expect(inputByLabel('API token').value).toBe(SECRET);
  });

  it('moves an OAuth instance on to Authorize after it is created', async () => {
    const oauthFields: AuthSchemaField[] = [
      { name: 'clientId', displayName: 'Client ID', fieldType: 'TEXT', required: true },
      { name: 'clientSecret', displayName: 'Client secret', fieldType: 'PASSWORD', required: true },
    ];
    api.getConnectorSchema.mockResolvedValue({ success: true, schema: makeSchema({ OAUTH: oauthFields }) });
    api.getConnectorConfig.mockResolvedValue(makeConfig({ authType: 'OAUTH', isAuthenticated: false }));
    startCreate();
    await screen.findByText('OAuth 2.0 credentials');
    await waitFor(() => expect(screen.queryByText('Loading OAuth configurations…')).toBeNull());
    fillCredentials({ name: 'Jira Eng' });
    fireEvent.change(inputByLabel('Client ID'), { target: { value: 'cid' } });
    fireEvent.change(inputByLabel('Client secret'), { target: { value: SECRET } });

    fireEvent.click(nextButton());

    await waitFor(() => expect(useConnectorsStore.getState().panelActiveTab).toBe('authorize'));
    expect(api.createConnectorInstance.mock.calls[0][0]).toMatchObject({
      authType: 'OAUTH',
      config: { auth: { clientId: 'cid', clientSecret: SECRET, oauthInstanceName: 'Jira' } },
    });
    expect(await screen.findByRole('button', { name: 'Authenticate Jira to proceed' })).toBeTruthy();
  });
});

describe('ConnectorPanel: members and OAuth apps', () => {
  const oauthOnly = () =>
    makeSchema({
      OAUTH: [{ name: 'clientId', displayName: 'Client ID', fieldType: 'TEXT', required: true }],
    });

  it('requires a member to pick an OAuth app before continuing', async () => {
    signInAs('member');
    api.getConnectorSchema.mockResolvedValue({ success: true, schema: oauthOnly() });
    api.listOAuthConfigs.mockResolvedValue({
      oauthConfigs: [{ _id: 'app-1', oauthInstanceName: 'Acme Jira' }],
    });
    startCreate();
    await screen.findByText('Select an OAuth app (required)…');
    fillCredentials({ name: 'My Jira' });

    fireEvent.click(nextButton());

    expect(await screen.findByText('Please select an OAuth app.')).toBeTruthy();
    expect(api.createConnectorInstance).not.toHaveBeenCalled();
  });

  it('lets a member enter their own OAuth app on a personal connector', async () => {
    signInAs('member');
    api.getConnectorSchema.mockResolvedValue({ success: true, schema: oauthOnly() });
    useConnectorsStore.getState().openPanel(makeConnector({ scope: 'personal' }), undefined, 'personal');
    renderInTheme(<ConnectorPanel />);
    await waitFor(() => expect(screen.queryByText('Loading OAuth configurations…')).toBeNull());
    expect(screen.queryByText(/No OAuth apps are registered yet/)).toBeNull();
    expect(screen.getByText('Only you can see and use this OAuth app. You can choose it again for your other connectors of this type.')).toBeTruthy();
    fillCredentials({ name: 'My Jira' });
    fireEvent.change(inputByLabel('Client ID'), { target: { value: 'my-client' } });

    fireEvent.click(nextButton());

    await waitFor(() => expect(api.createConnectorInstance).toHaveBeenCalledTimes(1));
    expect(api.createConnectorInstance.mock.calls[0][0]).toMatchObject({
      scope: 'personal',
      config: { auth: { clientId: 'my-client', oauthInstanceName: 'Jira' } },
    });
    expect(toasts().filter((toast) => toast.variant === 'warning')).toEqual([]);
  });

  it("hides a member's own OAuth app on a team connector", async () => {
    signInAs('member');
    api.getConnectorSchema.mockResolvedValue({ success: true, schema: oauthOnly() });
    api.listOAuthConfigs.mockResolvedValue({
      oauthConfigs: [
        { _id: 'org-1', oauthInstanceName: 'Acme Jira' },
        { _id: 'own-1', oauthInstanceName: 'My Jira app', personal: true },
      ],
    });
    useConnectorsStore.getState().openPanel(makeConnector({ scope: 'personal' }), undefined, 'personal');
    const view = renderInTheme(<ConnectorPanel />);
    await waitFor(() => expect(useConnectorsStore.getState().oauthAppsList).toHaveLength(2));
    view.unmount();

    useConnectorsStore.getState().reset();
    startCreate();
    await waitFor(() => expect(useConnectorsStore.getState().oauthAppsListPhase).toBe('ready'));
    expect(useConnectorsStore.getState().oauthAppsList.map((app) => app._id)).toEqual(['org-1']);
  });
});

describe('ConnectorPanel: editing saved credentials', () => {
  const savedJiraConfig = () =>
    api.getConnectorConfig.mockResolvedValue(
      makeConfig({
        config: {
          auth: { values: { baseUrl: 'https://acme.atlassian.net', email: 'a@b.co', apiToken: 'old' } },
          sync: {},
          filters: {},
        },
      })
    );

  it('saves changed credentials for an existing instance and moves on to Configure', async () => {
    api.getConnectorConfig.mockResolvedValue(
      makeConfig({
        config: {
          auth: { values: { baseUrl: 'https://acme.atlassian.net', email: 'a@b.co', apiToken: 'old' } },
          sync: {},
          filters: {},
        },
      })
    );
    await startEdit({ isAuthenticated: false, isConfigured: false });
    expect(useConnectorsStore.getState().panelActiveTab).toBe('authenticate');

    fillCredentials({ token: 'new-token' });
    fireEvent.click(nextButton());

    await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalledTimes(1));
    expect(api.saveAuthConfig).toHaveBeenCalledWith('conn-1', {
      auth: expect.objectContaining({ apiToken: 'new-token', connectorScope: 'team' }),
      baseUrl: window.location.origin,
    });
    await waitFor(() => expect(useConnectorsStore.getState().panelActiveTab).toBe('configure'));
  });

  it('stays on Authenticate when saving credentials fails', async () => {
    api.getConnectorConfig.mockResolvedValue(
      makeConfig({
        config: {
          auth: { values: { baseUrl: 'https://acme.atlassian.net', email: 'a@b.co', apiToken: 'old' } },
          sync: {},
          filters: {},
        },
      })
    );
    api.saveAuthConfig.mockRejectedValue({ type: 'VALIDATION_ERROR', message: 'Token rejected by Jira.' });
    await startEdit({ isAuthenticated: false, isConfigured: false });

    fireEvent.click(nextButton());

    await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalled());
    await waitFor(() => expect(nextButton().hasAttribute('disabled')).toBe(false));
    expect(useConnectorsStore.getState().panelActiveTab).toBe('authenticate');
  });
  describe('on an enabled connector', () => {
    const savedJira = () =>
      api.getConnectorConfig.mockResolvedValue(
        makeConfig({
          config: {
            auth: { values: { baseUrl: 'https://acme.atlassian.net', email: 'a@b.co', apiToken: 'old' } },
            sync: {},
            filters: {},
          },
        })
      );

    it('offers to disable it, then saves what was entered', async () => {
      savedJira();
      await startEdit({ isActive: true, isAuthenticated: false, isConfigured: false });
      fillCredentials({ token: 'new-token' });

      fireEvent.click(nextButton());

      expect(
        await screen.findByText(
          '"Jira (Engineering)" is currently enabled. To save the new credentials, it will be automatically disabled first. Do you want to proceed?'
        )
      ).toBeTruthy();
      expect(api.saveAuthConfig).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: 'Disable & proceed' }));

      await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalledTimes(1));
      expect(api.toggleConnector).toHaveBeenCalledWith('conn-1', 'sync', false, undefined, { forConfigSave: true });
      expect(api.toggleConnector.mock.invocationCallOrder[0]).toBeLessThan(
        api.saveAuthConfig.mock.invocationCallOrder[0]
      );
      expect(api.saveAuthConfig).toHaveBeenCalledWith('conn-1', {
        auth: expect.objectContaining({ apiToken: 'new-token' }),
        baseUrl: window.location.origin,
      });
    });

    it('keeps what was entered when the admin cancels', async () => {
      savedJira();
      await startEdit({ isActive: true, isAuthenticated: false, isConfigured: false });
      fillCredentials({ token: 'new-token' });
      fireEvent.click(nextButton());
      await screen.findByText('Connector is currently enabled');

      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

      await waitFor(() => expect(screen.queryByText('Connector is currently enabled')).toBeNull());
      expect(api.toggleConnector).not.toHaveBeenCalled();
      expect(api.saveAuthConfig).not.toHaveBeenCalled();
      expect((inputByLabel('API token') as HTMLInputElement).value).toBe('new-token');
      expect(useConnectorsStore.getState().panelActiveTab).toBe('authenticate');
    });

    it('drops what was entered when the panel moves to another connector before confirming', async () => {
      savedJira();
      await startEdit({ isActive: true, isAuthenticated: false, isConfigured: false });
      fillCredentials({ token: 'new-token' });
      fireEvent.click(nextButton());
      await screen.findByText('Connector is currently enabled');

      act(() => {
        const other = makeInstance({ _key: 'conn-2', name: 'Jira (Sales)', isActive: true });
        useConnectorsStore.getState().closePanel();
        useConnectorsStore.getState().openPanel(other, other._key, 'team');
      });

      await waitFor(() => expect(screen.queryByText('Connector is currently enabled')).toBeNull());
      expect(api.toggleConnector).not.toHaveBeenCalled();
      expect(api.saveAuthConfig).not.toHaveBeenCalled();
    });
  });

  it('leaves the tab of a connector opened while the save ran', async () => {
    savedJiraConfig();
    let finishSave: (value: unknown) => void = () => {};
    api.saveAuthConfig.mockReturnValue(new Promise((resolve) => (finishSave = resolve)));
    await startEdit({ isAuthenticated: false, isConfigured: false });
    fillCredentials({ token: 'new-token' });
    fireEvent.click(nextButton());
    await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalledWith('conn-1', expect.anything()));

    act(() => {
      const other = makeInstance({ _key: 'conn-2', name: 'Jira (Sales)', isAuthenticated: false, isConfigured: false });
      useConnectorsStore.getState().closePanel();
      useConnectorsStore.getState().openPanel(other, other._key, 'team');
    });
    expect(useConnectorsStore.getState().panelActiveTab).toBe('authenticate');
    await act(async () => finishSave({}));

    await waitFor(() => expect(useConnectorsStore.getState().isSavingAuth).toBe(false));
    expect(useConnectorsStore.getState().panelConnectorId).toBe('conn-2');
    expect(useConnectorsStore.getState().panelActiveTab).toBe('authenticate');
  });

  it('leaves a panel reopened for the same connector while the save ran', async () => {
    savedJiraConfig();
    let finishSave: (value: unknown) => void = () => {};
    api.saveAuthConfig.mockReturnValue(new Promise((resolve) => (finishSave = resolve)));
    const instance = makeInstance({ isAuthenticated: false, isConfigured: false });
    await startEdit({ isAuthenticated: false, isConfigured: false });
    fillCredentials({ token: 'first-try' });
    fireEvent.click(nextButton());
    await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalledWith('conn-1', expect.anything()));

    act(() => useConnectorsStore.getState().closePanel());
    act(() => useConnectorsStore.getState().openPanel(instance, instance._key, 'team'));
    await waitFor(() => expect(screen.queryByText('Loading configuration…')).toBeNull());
    fillCredentials({ token: 'second-try' });
    const loadsBefore = api.getConnectorConfig.mock.calls.length;
    await act(async () => finishSave({}));

    await waitFor(() => expect(useConnectorsStore.getState().isSavingAuth).toBe(false));
    expect(api.getConnectorConfig.mock.calls.length).toBe(loadsBefore);
    expect(useConnectorsStore.getState().panelActiveTab).toBe('authenticate');
    expect((inputByLabel('API token') as HTMLInputElement).value).toBe('second-try');
  });

  it('leaves the loading and error state of a connector opened without closing the panel', async () => {
    savedJiraConfig();
    let failSave: (reason: unknown) => void = () => {};
    api.saveAuthConfig.mockReturnValue(new Promise((_, reject) => (failSave = reject)));
    await startEdit({ isAuthenticated: false, isConfigured: false });
    fillCredentials({ token: 'new-token' });
    fireEvent.click(nextButton());
    await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalledWith('conn-1', expect.anything()));
    const loadsBefore = api.getConnectorConfig.mock.calls.length;

    act(() => {
      const other = makeInstance({ _key: 'conn-2', name: 'Jira (Sales)', isAuthenticated: false, isConfigured: false });
      useConnectorsStore.getState().openPanel(other, other._key, 'team');
    });
    await waitFor(() => expect(useConnectorsStore.getState().isLoadingConfig).toBe(false));
    await act(async () => failSave({ type: 'VALIDATION_ERROR', message: 'Token rejected by Jira.' }));

    await waitFor(() => expect(useConnectorsStore.getState().isSavingAuth).toBe(false));
    const s = useConnectorsStore.getState();
    expect(s.panelConnectorId).toBe('conn-2');
    expect(s.saveError).toBeNull();
    expect(s.isLoadingConfig).toBe(false);
    expect(api.getConnectorConfig.mock.calls.slice(loadsBefore).map((call) => call[0])).not.toContain('conn-1');
  });
});

describe('ConnectorPanel: saving the sync configuration', () => {
  it('confirms a wide sync, saves, closes and shows the success step', async () => {
    await startEdit();
    expect(useConnectorsStore.getState().panelActiveTab).toBe('configure');

    fireEvent.click(saveButton());

    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByText('Start sync process?')).toBeTruthy();
    expect(within(dialog).getByText(/could sync a large number of records/)).toBeTruthy();
    expect(api.saveFiltersSyncConfig).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));

    await waitFor(() => expect(api.saveFiltersSyncConfig).toHaveBeenCalledTimes(1));
    expect(api.saveFiltersSyncConfig).toHaveBeenCalledWith('conn-1', {
      sync: { selectedStrategy: 'MANUAL', customValues: {} },
      filters: { sync: { values: {} }, indexing: { values: {} } },
      baseUrl: window.location.origin,
    });
    await waitFor(() =>
      expect(routerPush).toHaveBeenCalledWith('/workspace/connectors/team/?connectorType=Jira')
    );
    const s = useConnectorsStore.getState();
    expect(s.isPanelOpen).toBe(false);
    expect(s.showConfigSuccessDialog).toBe(true);
    expect(s.newlyConfiguredConnectorId).toBe('conn-1');
    // It was off before the save: turning it on stays the admin's choice.
    expect(s.autoStartingId).toBeNull();
  });

  it('does not save when the user backs out of the confirmation', async () => {
    await startEdit();
    fireEvent.click(saveButton());
    const dialog = await screen.findByRole('alertdialog');

    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));

    await waitFor(() => expect(screen.queryByText('Start sync process?')).toBeNull());
    expect(api.saveFiltersSyncConfig).not.toHaveBeenCalled();
    expect(useConnectorsStore.getState().isPanelOpen).toBe(true);
  });

  it('turns an enabled connector off, saves, and has it turned back on', async () => {
    await startEdit({ isActive: true });

    fireEvent.click(saveButton());

    expect(await screen.findByText('Connector is currently enabled')).toBeTruthy();
    expect(
      screen.getByText(
        '"Jira (Engineering)" is on. To save your changes, PipesHub turns it off for a moment and then on again, which starts a sync with the new settings.'
      )
    ).toBeTruthy();
    expect(screen.getByText(/could sync a large number of records/)).toBeTruthy();
    // It does not stay off, so nothing is said about sharing that stops being read.
    expect(screen.queryByText(/Changes to sharing in Jira/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Save and restart' }));

    await waitFor(() => expect(api.toggleConnector).toHaveBeenCalledWith('conn-1', 'sync', false, undefined, { forConfigSave: true }));
    await waitFor(() => expect(api.saveFiltersSyncConfig).toHaveBeenCalledTimes(1));
    expect(api.toggleConnector.mock.invocationCallOrder[0]).toBeLessThan(
      api.saveFiltersSyncConfig.mock.invocationCallOrder[0]
    );
    await waitFor(() => expect(useConnectorsStore.getState().showConfigSuccessDialog).toBe(true));
    expect(useConnectorsStore.getState().autoStartingId).toBe('conn-1');
  });

  it('still turns it back on when the panel is closed while the save is under way', async () => {
    let saved!: (value: unknown) => void;
    api.saveFiltersSyncConfig.mockReturnValueOnce(new Promise((resolve) => { saved = resolve; }));
    await startEdit({ isActive: true });
    fireEvent.click(saveButton());
    fireEvent.click(await screen.findByRole('button', { name: 'Save and restart' }));
    await waitFor(() => expect(api.saveFiltersSyncConfig).toHaveBeenCalledTimes(1));

    act(() => useConnectorsStore.getState().closePanel());
    await act(async () => saved({}));

    expect(useConnectorsStore.getState().autoStartingId).toBe('conn-1');
  });

  it('still turns it back on when the save succeeds only the second time', async () => {
    api.saveFiltersSyncConfig.mockRejectedValueOnce({ type: 'SERVER_ERROR', message: 'Could not reach the sync service.' });
    await startEdit({ isActive: true });
    fireEvent.click(saveButton());
    fireEvent.click(await screen.findByRole('button', { name: 'Save and restart' }));
    await waitFor(() => expect(api.saveFiltersSyncConfig).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(saveButton().hasAttribute('disabled')).toBe(false));

    fireEvent.click(saveButton());
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Confirm' }));

    await waitFor(() => expect(useConnectorsStore.getState().showConfigSuccessDialog).toBe(true));
    expect(useConnectorsStore.getState().autoStartingId).toBe('conn-1');
  });

  it('keeps the panel open with its changes when saving fails', async () => {
    api.saveFiltersSyncConfig.mockRejectedValue({ type: 'SERVER_ERROR', message: 'Could not reach the sync service.' });
    await startEdit();
    fireEvent.click(saveButton());
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm' }));

    await waitFor(() => expect(api.saveFiltersSyncConfig).toHaveBeenCalled());
    await waitFor(() => expect(saveButton().hasAttribute('disabled')).toBe(false));
    expect(useConnectorsStore.getState().isPanelOpen).toBe(true);
    expect(routerPush).not.toHaveBeenCalled();
  });
});

describe('ConnectorPanel: OAuth instance not yet signed in', () => {
  it('opens on Authorize and keeps Configure and Continue locked', async () => {
    api.getConnectorSchema.mockResolvedValue({
      success: true,
      schema: makeSchema({
        OAUTH: [{ name: 'clientId', displayName: 'Client ID', fieldType: 'TEXT', required: true }],
      }),
    });
    api.getConnectorConfig.mockResolvedValue(makeConfig({ authType: 'OAUTH', isAuthenticated: false }));
    await startEdit({ authType: 'OAUTH', isAuthenticated: false });

    expect(useConnectorsStore.getState().panelActiveTab).toBe('authorize');
    expect(screen.getByText('Sign in with your provider')).toBeTruthy();
    expect(screen.getByRole('tab', { name: /Configure records/ }).hasAttribute('disabled')).toBe(true);
    expect(
      screen.getByRole('button', { name: /^Continue to configuration/ }).hasAttribute('disabled')
    ).toBe(true);
  });
});

describe('ConnectorPanel: stored settings that cannot be read', () => {
  /** What the apiClient rejects with: a processed error that keeps the axios response on originalError. */
  const apiFailure = (status: number, code: string) => ({
    type: 'SERVER_ERROR',
    message: 'x',
    statusCode: status,
    originalError: { response: { status, data: { error: { code } } } },
  });

  it('says the stored settings cannot be read, and offers no save over them', async () => {
    api.getConnectorConfig.mockRejectedValue(apiFailure(503, 'CONFIG_UNREADABLE'));
    await startEdit({ isAuthenticated: false, isConfigured: false });

    const banner = await screen.findByTestId('stored-settings-banner');
    expect(banner.textContent).toContain("settings are saved but can't be read");
    expect(screen.queryByText(/not configured/i)).toBeNull();
    for (const button of screen.queryAllByRole('button', { name: /^(Next|Save configuration)$/ })) {
      expect(button.hasAttribute('disabled')).toBe(true);
    }
    expect(api.saveAuthConfig).not.toHaveBeenCalled();
  });

  it('a save that lost a race to someone else says so, instead of the server text', async () => {
    api.getConnectorConfig.mockResolvedValue(
      makeConfig({
        config: {
          auth: { values: { baseUrl: 'https://acme.atlassian.net', email: 'a@b.co', apiToken: 'old' } },
          sync: {},
          filters: {},
        },
      })
    );
    api.saveAuthConfig.mockRejectedValue(apiFailure(409, 'CONFIG_CONFLICT'));
    await startEdit({ isAuthenticated: false, isConfigured: false });

    fireEvent.click(nextButton());

    await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalled());
    expect((await screen.findAllByText('Someone else changed this. Reload and try again.')).length).toBeGreaterThan(0);
    expect(useConnectorsStore.getState().panelActiveTab).toBe('authenticate');
  });
});

describe('ConnectorPanel: replacing stored settings that cannot be read', () => {
  const unreadable = {
    type: 'SERVER_ERROR',
    message: 'x',
    statusCode: 503,
    originalError: { response: { status: 503, data: { error: { code: 'CONFIG_UNREADABLE' } } } },
  };

  async function openUnreadable(role: 'admin' | 'member' = 'admin') {
    signInAs(role);
    api.getConnectorConfig.mockRejectedValue(unreadable);
    await startEdit({ isAuthenticated: false, isConfigured: false });
    await screen.findByTestId('stored-settings-banner');
  }

  it('offers the replacement to an admin only', async () => {
    await openUnreadable('member');
    expect(screen.queryByTestId('stored-settings-replace')).toBeNull();
    cleanup();
    useConnectorsStore.getState().reset();
    await openUnreadable('admin');
    expect(screen.getByTestId('stored-settings-replace')).toBeTruthy();
  });

  it('opens the full form empty, requires every secret again, and refuses an empty secret', async () => {
    await openUnreadable();

    fireEvent.click(screen.getByTestId('stored-settings-replace'));

    expect(await screen.findByTestId('stored-settings-replacing')).toBeTruthy();
    expect((inputByLabel('API token') as HTMLInputElement).value).toBe('');
    fillCredentials({ url: 'https://acme.atlassian.net', email: 'a@b.co' });
    fireEvent.click(nextButton());

    expect((await screen.findAllByText(/is required|Required to replace/)).length).toBeGreaterThan(0);
    expect(api.saveAuthConfig).not.toHaveBeenCalled();
  });

  it('sends the full form as an explicit replacement and goes back to normal after it is saved', async () => {
    await openUnreadable();
    fireEvent.click(screen.getByTestId('stored-settings-replace'));
    await screen.findByTestId('stored-settings-replacing');
    api.getConnectorConfig.mockResolvedValue(makeConfig());

    fillCredentials({ url: 'https://acme.atlassian.net', email: 'a@b.co', token: SECRET });
    fireEvent.click(nextButton());

    await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalled());
    const [, payload] = api.saveAuthConfig.mock.calls[0];
    expect(payload.replaceUnreadable).toBe(true);
    expect(payload.auth.apiToken).toBe(SECRET);
    await waitFor(() => expect(screen.queryByTestId('stored-settings-banner')).toBeNull());
    expect(screen.queryByTestId('stored-settings-replacing')).toBeNull();
  });

  it('never sends the flag on an ordinary save', async () => {
    api.getConnectorConfig.mockResolvedValue(
      makeConfig({
        config: { auth: { values: { baseUrl: 'https://acme.atlassian.net', email: 'a@b.co', apiToken: 'old' } }, sync: {}, filters: {} },
      })
    );
    await startEdit({ isAuthenticated: false, isConfigured: false });
    fireEvent.click(nextButton());

    await waitFor(() => expect(api.saveAuthConfig).toHaveBeenCalled());
    expect(api.saveAuthConfig.mock.calls[0][1]).not.toHaveProperty('replaceUnreadable');
  });

  describe('when creating a connector', () => {
    async function createRefusedAsUnreadable(role: 'admin' | 'member' = 'admin') {
      signInAs(role);
      api.createConnectorInstance.mockRejectedValueOnce(unreadable);
      startCreate();
      await screen.findByText('API Token credentials');
      fillCredentials({ name: 'Jira Eng', url: 'acme.atlassian.net', email: 'a@b.co', token: SECRET });
      fireEvent.click(nextButton());
      await screen.findByTestId('stored-settings-banner');
    }

    it('offers the replacement to an admin only', async () => {
      await createRefusedAsUnreadable('member');
      expect(screen.queryByTestId('stored-settings-replace')).toBeNull();
      cleanup();
      useConnectorsStore.getState().reset();
      await createRefusedAsUnreadable('admin');
      expect(screen.getByTestId('stored-settings-replace')).toBeTruthy();
    });

    it('sends the next create as an explicit replacement, once', async () => {
      await createRefusedAsUnreadable();
      expect(api.createConnectorInstance.mock.calls[0][0]).not.toHaveProperty('replaceUnreadable');

      fireEvent.click(screen.getByTestId('stored-settings-replace'));
      await screen.findByTestId('stored-settings-replacing');
      fireEvent.click(nextButton());

      await waitFor(() => expect(api.createConnectorInstance).toHaveBeenCalledTimes(2));
      const payload = api.createConnectorInstance.mock.calls[1][0];
      expect(payload.replaceUnreadable).toBe(true);
      expect(payload.config.auth.apiToken).toBe(SECRET);
      await waitFor(() => expect(screen.queryByTestId('stored-settings-replacing')).toBeNull());
    });
  });
});
