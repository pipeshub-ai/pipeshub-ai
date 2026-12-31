import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, screen, fireEvent, cleanup, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({
  getRegistryConnectors: vi.fn(),
  getActiveConnectors: vi.fn(),
  getConnectorConfig: vi.fn(),
  getConnectorInstance: vi.fn(),
  toggleConnector: vi.fn(),
  resyncConnector: vi.fn(),
  getMyUserAccessConnectors: vi.fn(),
}));
vi.mock('../../api', () => ({ ConnectorsApi: api }));

const nav = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  params: new URLSearchParams(),
}));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  useSearchParams: () => nav.params,
}));

vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('../../components/connector-panel', () => ({
  ConnectorPanel: () => {
    const open = useConnectorsStore((s) => s.isPanelOpen);
    const connector = useConnectorsStore((s) => s.panelConnector);
    return open ? <div role="dialog" aria-label={`Set up ${connector?.name}`} /> : null;
  },
}));
vi.mock('../../components/instance-panel', () => ({ InstanceManagementPanel: () => null }));
vi.mock('@/config', () => ({ PermissionLockIcon: () => null, useUserPermission: () => true }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/ConnectorIcon', () => ({ ConnectorIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({
  LottieLoader: ({ label }: { label?: string }) => <div role="status">{label}</div>,
}));
vi.mock('@/lib/hooks/use-user-directory-entry', () => ({ useUserDirectoryEntry: () => null }));

import { clearSessionCache } from '@/lib/api/session-cache';
import PersonalConnectorsPage from '../connectorsPersonalPage';
import { useConnectorsStore } from '../../store';
import { useUserStore } from '@/lib/store/user-store';
import {
  installDomShims,
  renderInTheme,
  signInAs,
  makeConnector,
  makeInstance,
  makeConfig,
  toasts,
  clearToasts,
} from '../../__tests__/fixtures';

const gmail = makeConnector({ name: 'Gmail', type: 'Gmail', appGroup: 'Google Workspace', scope: 'personal' });
const localFolder = makeConnector({
  name: 'Local Folder',
  type: 'LOCAL_FS',
  appGroup: 'Local',
  scope: 'personal',
});

const toastTitles = () => toasts().map((t) => t.title);

beforeEach(() => {
  installDomShims();
  clearSessionCache();
  useConnectorsStore.getState().reset();
  clearToasts();
  signInAs('member');
  nav.push.mockReset();
  nav.replace.mockReset();
  nav.params = new URLSearchParams();
  for (const fn of Object.values(api)) fn.mockReset();
  api.getRegistryConnectors.mockResolvedValue({ connectors: [gmail, localFolder] });
  api.getActiveConnectors.mockResolvedValue({ connectors: [] });
  api.getConnectorConfig.mockResolvedValue(makeConfig());
  api.toggleConnector.mockResolvedValue({});
  api.getMyUserAccessConnectors.mockResolvedValue([]);
});
afterEach(() => cleanup());

describe('Personal connectors page', () => {
  it('lets a member browse their personal connectors', async () => {
    renderInTheme(<PersonalConnectorsPage />);

    expect(await screen.findByTestId('connector-card-Gmail')).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Your connectors' })).toBeTruthy();
    expect(api.getRegistryConnectors).toHaveBeenCalledWith('personal');
    expect(api.getActiveConnectors).toHaveBeenCalledWith('personal', 1, 100, { suppressErrorToast: true });
    expect(nav.replace).not.toHaveBeenCalled();
  });

  it('shows the connectors that need your account', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([
      { connectorId: 'c-1', name: 'Team Notion', type: 'Notion', connected: false, connection: null, signInAvailable: true },
    ]);
    renderInTheme(<PersonalConnectorsPage />);

    expect(await screen.findByRole('heading', { name: 'Connectors that need your account' })).toBeTruthy();
    expect(await screen.findByRole('button', { name: 'Connect' })).toBeTruthy();
  });

  it('filters by active and inactive instances', async () => {
    api.getActiveConnectors.mockResolvedValue({
      connectors: [makeInstance({ type: 'Gmail', name: 'Work mail', isActive: false, scope: 'personal' })],
    });
    nav.params = new URLSearchParams('tab=active');
    const { unmount } = renderInTheme(<PersonalConnectorsPage />);
    await waitFor(() => expect(screen.queryByRole('status')).toBeNull());
    expect(screen.getByText('No connectors found')).toBeTruthy();
    unmount();

    nav.params = new URLSearchParams('tab=inactive');
    renderInTheme(<PersonalConnectorsPage />);
    expect(await screen.findByTestId('connector-card-Gmail')).toBeTruthy();
    expect(screen.queryByTestId('connector-card-LOCAL_FS')).toBeNull();
  });

  it('starts personal setup for a connector', async () => {
    renderInTheme(<PersonalConnectorsPage />);
    const card = await screen.findByTestId('connector-card-Gmail');

    fireEvent.click(within(card).getByRole('button', { name: /Set up/ }));

    expect(await screen.findByRole('dialog', { name: 'Set up Gmail' })).toBeTruthy();
    expect(useConnectorsStore.getState().selectedScope).toBe('personal');
  });

  it('explains that a local folder can only be set up in the desktop app', async () => {
    renderInTheme(<PersonalConnectorsPage />);
    const card = await screen.findByTestId('connector-card-LOCAL_FS');

    fireEvent.click(within(card).getByRole('button', { name: /Set up/ }));

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0]).toMatchObject({
      variant: 'info',
      title: 'Desktop app required',
      description:
        'Local filesystem connector is only available in the PipesHub desktop app. Please use the desktop app to set up this connector.',
    });
    expect(screen.queryByRole('dialog', { name: 'Set up Local Folder' })).toBeNull();
  });

  it.each(['', 'connectorType=Gmail'])('says it could not load, instead of offering setup again, when only the own list fails (%s)', async (query) => {
    nav.params = new URLSearchParams(query);
    api.getActiveConnectors.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down' });
    renderInTheme(<PersonalConnectorsPage />);

    expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(screen.queryByTestId('connector-card-Gmail')).toBeNull();
    expect(screen.queryByRole('button', { name: /Set up/ })).toBeNull();
  });

  it('reports a failure when neither list loads', async () => {
    api.getRegistryConnectors.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down' });
    api.getActiveConnectors.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down' });
    renderInTheme(<PersonalConnectorsPage />);

    await waitFor(() => expect(toastTitles()).toContain('Failed to load connectors'));
  });

  it("puts the server's reason and reference under the failure's title", async () => {
    const refused = { type: 'AUTHORIZATION_ERROR', message: 'Personal connectors are turned off for your role', statusCode: 403, requestId: 'req-p1' };
    api.getRegistryConnectors.mockRejectedValue(refused);
    api.getActiveConnectors.mockRejectedValue(refused);
    renderInTheme(<PersonalConnectorsPage />);

    await waitFor(() =>
      expect(toasts().map((t) => [t.title, t.description])).toContainEqual([
        'Failed to load connectors',
        'Personal connectors are turned off for your role. Reference: req-p1',
      ])
    );
  });

  it('turns sync on for one of the member’s instances', async () => {
    const instance = makeInstance({ type: 'Gmail', name: 'Work mail', isActive: false, scope: 'personal' });
    nav.params = new URLSearchParams('connectorType=Gmail');
    api.getActiveConnectors.mockResolvedValue({ connectors: [instance] });
    api.getConnectorInstance.mockResolvedValue({ ...instance, isActive: true });
    renderInTheme(<PersonalConnectorsPage />);
    const toggle = await screen.findByRole('switch');
    await waitFor(() => expect(toggle.hasAttribute('disabled')).toBe(false));

    fireEvent.click(toggle);

    await waitFor(() => expect(api.toggleConnector).toHaveBeenCalledWith('conn-1', 'sync', true, undefined));
    await waitFor(() => expect(toastTitles()).toContain('Sync is on for Work mail'));
  });

  it('says why the lists did not refresh after sync is turned on, and keeps the list that did', async () => {
    const instance = makeInstance({ type: 'Gmail', name: 'Work mail', isActive: false, scope: 'personal' });
    nav.params = new URLSearchParams('connectorType=Gmail');
    api.getActiveConnectors.mockResolvedValue({ connectors: [instance] });
    api.getConnectorInstance.mockResolvedValue({ ...instance, isActive: true });
    renderInTheme(<PersonalConnectorsPage />);
    const toggle = await screen.findByRole('switch');
    await waitFor(() => expect(toggle.hasAttribute('disabled')).toBe(false));
    api.getActiveConnectors.mockRejectedValue({
      type: 'AUTHORIZATION_ERROR',
      message: 'Your access to connectors was removed',
      statusCode: 403,
      requestId: 'req-l1',
    });
    api.getRegistryConnectors.mockClear();

    fireEvent.click(toggle);

    await waitFor(() =>
      expect(toasts().map((t) => [t.title, t.description])).toContainEqual([
        'Failed to refresh connector instances',
        'Your access to connectors was removed. Reference: req-l1',
      ])
    );
    expect(api.getRegistryConnectors).toHaveBeenCalledWith('personal');
  });

  it('re-reads the connector after a failed toggle so the switch shows the real state', async () => {
    const instance = makeInstance({ type: 'Gmail', name: 'Work mail', isActive: false, scope: 'personal' });
    nav.params = new URLSearchParams('connectorType=Gmail');
    api.getActiveConnectors.mockResolvedValue({ connectors: [instance] });
    api.getConnectorInstance.mockResolvedValue({ ...instance, isActive: true });
    api.toggleConnector.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down', statusCode: 500 });
    renderInTheme(<PersonalConnectorsPage />);
    const toggle = await screen.findByRole('switch');
    await waitFor(() => expect(toggle.hasAttribute('disabled')).toBe(false));
    api.getConnectorInstance.mockClear();

    fireEvent.click(toggle);

    await waitFor(() => expect(api.getConnectorInstance).toHaveBeenCalledWith('conn-1'));
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'));
    expect(toastTitles()).not.toContain('Sync is on for Work mail');
  });

  describe('a link to a connector that is not in the personal catalog', () => {
    it('sends a member to the personal catalog instead of an empty page', async () => {
      nav.params = new URLSearchParams('connectorType=Confluence');
      renderInTheme(<PersonalConnectorsPage />);

      await waitFor(() => expect(nav.replace).toHaveBeenCalledWith('/workspace/connectors/personal/'));
    });

    it('sends an admin to the team page for that connector', async () => {
      signInAs('admin');
      nav.params = new URLSearchParams('connectorType=Confluence');
      renderInTheme(<PersonalConnectorsPage />);

      await waitFor(() =>
        expect(nav.replace).toHaveBeenCalledWith('/workspace/connectors/team/?connectorType=Confluence')
      );
    });

    it('does not redirect when the catalog did not load', async () => {
      api.getRegistryConnectors.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down' });
      nav.params = new URLSearchParams('connectorType=Gmail');
      renderInTheme(<PersonalConnectorsPage />);
      await waitFor(() => expect(api.getActiveConnectors).toHaveBeenCalled());
      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(nav.replace).not.toHaveBeenCalledWith('/workspace/connectors/personal/');
    });

    it('waits for a known role before choosing where to send the link', async () => {
      useUserStore.setState({ isInitialized: true, profile: null });
      nav.params = new URLSearchParams('connectorType=Confluence');
      renderInTheme(<PersonalConnectorsPage />);
      await waitFor(() => expect(api.getActiveConnectors).toHaveBeenCalled());
      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(nav.replace).not.toHaveBeenCalled();
    });

    it('does not redirect when the list of connected sources did not load', async () => {
      api.getActiveConnectors.mockRejectedValue({ type: 'SERVER_ERROR', message: 'down' });
      nav.params = new URLSearchParams('connectorType=Confluence');
      renderInTheme(<PersonalConnectorsPage />);
      await waitFor(() => expect(api.getRegistryConnectors).toHaveBeenCalled());
      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(nav.replace).not.toHaveBeenCalledWith('/workspace/connectors/personal/');
    });

    it('stays on the page for a personal connector', async () => {
      nav.params = new URLSearchParams('connectorType=gmail');
      renderInTheme(<PersonalConnectorsPage />);
      await waitFor(() => expect(api.getRegistryConnectors).toHaveBeenCalled());
      await waitFor(() => expect(nav.replace).toHaveBeenCalledWith('/workspace/connectors/personal/?connectorType=Gmail'));

      expect(nav.replace).not.toHaveBeenCalledWith('/workspace/connectors/personal/');
    });
  });
});

describe('Personal connectors page: refreshing, as on the team page', () => {
  const mail = makeInstance({ type: 'Gmail', name: 'Work mail', scope: 'personal', status: 'IDLE' });
  const openTypePage = (status: string) => {
    nav.params = new URLSearchParams('connectorType=Gmail');
    api.getActiveConnectors.mockResolvedValue({ connectors: [{ ...mail, status }] });
    return renderInTheme(<PersonalConnectorsPage />);
  };
  afterEach(() => vi.useRealTimers());

  it('polls a syncing instance less and less often, and keeps the cards on screen', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    api.getConnectorInstance.mockResolvedValue({ ...mail, status: 'SYNCING' });
    openTypePage('SYNCING');
    const toggle = await screen.findByRole('switch');

    await act(async () => vi.advanceTimersByTimeAsync(5_500));
    expect(api.getConnectorInstance).toHaveBeenCalledTimes(1);
    // The same card, not one rebuilt after a shimmer.
    expect(screen.getByRole('switch')).toBe(toggle);
    await act(async () => vi.advanceTimersByTimeAsync(8_000));
    expect(api.getConnectorInstance).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(3_000));
    expect(api.getConnectorInstance).toHaveBeenCalledTimes(2);
  });

  it('reads the list and configs once for a page reopened within a minute', async () => {
    const first = openTypePage('IDLE');
    await screen.findByRole('switch');
    first.unmount();
    openTypePage('IDLE');
    await screen.findByRole('switch');

    expect(api.getActiveConnectors).toHaveBeenCalledTimes(1);
    expect(api.getConnectorConfig).toHaveBeenCalledTimes(1);
  });

  it('reads the list again when the page was left during a sync the cached list does not know of', async () => {
    const first = openTypePage('IDLE');
    await screen.findByRole('switch');
    act(() => useConnectorsStore.getState().upsertConnectorInstance({ ...mail, status: 'SYNCING' }));
    first.unmount();
    openTypePage('SYNCING');

    await waitFor(() => expect(useConnectorsStore.getState().activeConnectors[0]?.status).toBe('SYNCING'));
    expect(api.getActiveConnectors).toHaveBeenCalledTimes(2);
  });
});

describe('Personal connectors page: turning sync off on a Local FS connector the desktop refuses', () => {
  it('says why instead of flipping the switch back without a word', async () => {
    const { LOCAL_FS_DESKTOP_OFFLINE } = await import('../../constants');
    const instance = makeInstance({ type: 'LOCAL_FS', name: 'Notes', isActive: true, scope: 'personal' });
    nav.params = new URLSearchParams('connectorType=LOCAL_FS');
    api.getActiveConnectors.mockResolvedValue({ connectors: [instance] });
    api.getConnectorInstance.mockResolvedValue(instance);
    // The API client shows no toast for this refusal; the page must.
    api.toggleConnector.mockRejectedValue({
      type: 'CONFLICT',
      message: 'The desktop app is not connected.',
      statusCode: 409,
      details: { code: LOCAL_FS_DESKTOP_OFFLINE, ownerDeviceName: 'Studio Mac' },
    });
    renderInTheme(<PersonalConnectorsPage />);
    const toggle = await screen.findByRole('switch');
    await waitFor(() => expect(toggle.hasAttribute('aria-disabled')).toBe(false));

    fireEvent.click(toggle);
    const dialog = await screen.findByRole('alertdialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Disable sync' }));

    await waitFor(() => expect(toasts().map((t) => t.variant)).toContain('info'));
    expect(toasts().map((t) => t.variant)).not.toContain('error');
  });
});
