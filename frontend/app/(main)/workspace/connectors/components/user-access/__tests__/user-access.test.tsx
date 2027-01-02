import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, screen, fireEvent, cleanup, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { serverRefusal } from '@/lib/api/__tests__/public-errors';

const api = vi.hoisted(() => ({
  getMyUserAccessConnectors: vi.fn(),
  connectUserAccess: vi.fn(),
  startUserAccessSignIn: vi.fn(),
  getUserAccess: vi.fn(),
  disconnectUserAccess: vi.fn(),
  listUserAccessConnections: vi.fn(),
  removeUserAccessConnection: vi.fn(),
  getUserAccessRoster: vi.fn(),
  inviteUserAccess: vi.fn(),
  setUserAccessReminders: vi.fn(),
  getUserAccessLinkInfo: vi.fn(),
  authorizeUserAccessLink: vi.fn(),
  optOutUserAccessLink: vi.fn(),
  completeUserAccessLink: vi.fn(),
  completeConnectorOAuthCallback: vi.fn(),
}));
const nav = vi.hoisted(() => ({
  params: new URLSearchParams(),
  router: { replace: vi.fn(), push: vi.fn() },
}));
vi.mock('../../../api', () => ({ ConnectorsApi: api }));
vi.mock('next/navigation', () => ({
  useRouter: () => nav.router,
  usePathname: () => '/workspace/connectors/personal/',
  useSearchParams: () => nav.params,
}));
vi.mock('@/app/components/ui/ConnectorIcon', () => ({ ConnectorIcon: () => null }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));

import { CONNECTED_EVENT, ConnectAccountAction } from '../connect-account';
import { ConnectedUsers } from '../connected-users';
import { MyConnections } from '../my-connections';
import { ConnectAccountClient } from '@/app/(public)/connect-account/connect-account-client';
import { ConnectorOAuthCallbackClient } from '@/app/(public)/connectors/oauth/callback/connector-oauth-callback-client';
import { installDomShims, renderInTheme, toastTitles, toasts, clearToasts } from '../../../__tests__/fixtures';
import type { UserAccessConnection, UserAccessRoster } from '../../../types';

const connection = (over: Partial<UserAccessConnection> = {}): UserAccessConnection => ({
  userId: 'u-1',
  email: 'dana@example.com',
  sourceUserId: 'n-1',
  sourceEmail: 'dana@example.com',
  workspaceId: 'w-1',
  status: 'active',
  connectedAt: 1,
  lastCompleteListingAt: null,
  lastError: null,
  ...over,
});

beforeEach(() => {
  installDomShims();
  clearToasts();
  Object.values(api).forEach((fn) => fn.mockReset());
  nav.params = new URLSearchParams();
  nav.router.replace.mockReset();
  sessionStorage.clear();
});
afterEach(() => cleanup());

const notion = {
  connectorId: 'c-1',
  name: 'Team Notion',
  type: 'Notion',
  connected: false,
  connection: null,
  signInAvailable: true,
};

/** Opens the token dialog and picks the sign-in there. */
const signInInstead = async () => {
  fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));
  fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Sign in with Notion instead' }));
};

describe('ConnectAccountAction (the Connect button on a notification)', () => {
  afterEach(() => vi.restoreAllMocks());

  it('renders nothing when the connector is gone or no longer per-user', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([]);
    const { container } = renderInTheme(<ConnectAccountAction connectorId="c-1" />);
    await waitFor(() => expect(api.getMyUserAccessConnectors).toHaveBeenCalledWith({ silent: true }));
    expect(container.querySelector('button')).toBeNull();
  });

  it.each([
    ['Connect', notion],
    ['Reconnect', { ...notion, connection: connection({ status: 'revoked' }) }],
  ])('%s asks for a token first, also when sign-in is possible, and says what a sign-in leaves out', async (name, item) => {
    api.getMyUserAccessConnectors.mockResolvedValue([item]);
    const open = vi.spyOn(window, 'open');
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    fireEvent.click(await screen.findByRole('button', { name }));
    const dialog = await screen.findByRole('dialog');
    expect(open).not.toHaveBeenCalled();
    expect(within(dialog).getByRole('link', { name: 'Open your Notion tokens page' }).getAttribute('href')).toBe(
      'https://www.notion.so/developers/tokens'
    );
    expect(within(dialog).getByText(/Only the pages you pick are synced/)).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Sign in with Notion instead' })).toBeTruthy();
  });

  it('offers a token to someone connected by sign-in, and replaces the connection without a disconnect', async () => {
    const connected = { ...notion, connected: true };
    api.getMyUserAccessConnectors
      .mockResolvedValueOnce([{ ...connected, connection: connection({ method: 'oauth' }) }])
      .mockResolvedValue([{ ...connected, connection: connection({ method: 'token' }) }]);
    api.connectUserAccess.mockResolvedValue(connection());
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    const button = await screen.findByRole('button', { name: 'Use a token instead' });
    expect(document.getElementById(button.getAttribute('aria-describedby') ?? '')?.textContent).toMatch(
      /only the pages you picked/
    );
    fireEvent.click(button);
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Personal access token'), { target: { value: 'secret' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Connect' }));

    await waitFor(() => expect(screen.queryByRole('button', { name: 'Use a token instead' })).toBeNull());
    expect(screen.getByText('Connected as dana@example.com')).toBeTruthy();
    expect(api.connectUserAccess).toHaveBeenCalledExactlyOnceWith('c-1', 'secret');
    expect(api.disconnectUserAccess).not.toHaveBeenCalled();
  });

  it('says why when someone already connected signs in again and it fails', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([
      { ...notion, connected: true, connection: connection({ method: 'oauth' }) },
    ]);
    vi.spyOn(window, 'open').mockReturnValue(null);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Use a token instead' }));
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByRole('button', { name: 'Sign in with Notion instead' })
    );
    expect((await screen.findByRole('alert')).textContent).toMatch(/blocked the sign-in window/);
  });

  it.each([
    ['a token connector', { ...notion, signInAvailable: false }, 'Connect'],
    ['an account connected by token', { ...notion, connected: true, connection: connection({ method: 'token' }) }, 'Connected as dana@example.com'],
  ])('offers no sign-in and no switch for %s', async (_name, item, shown) => {
    api.getMyUserAccessConnectors.mockResolvedValue([item]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    expect(await screen.findByText(shown)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Use a token instead' })).toBeNull();
    const connect = screen.queryByRole('button', { name: 'Connect' });
    if (connect) fireEvent.click(connect);
    expect(screen.queryByRole('button', { name: 'Sign in with Notion instead' })).toBeNull();
  });

  it('opens the sign-in window straight from the click and shows Connected when it reports back', async () => {
    api.getMyUserAccessConnectors
      .mockResolvedValueOnce([notion])
      .mockResolvedValue([{ ...notion, connected: true, connection: connection({ method: 'oauth' }) }]);
    api.startUserAccessSignIn.mockResolvedValue('https://api.notion.com/v1/oauth/authorize?state=s');
    const popup = { closed: false, close: vi.fn(), location: { href: '' } };
    const open = vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);
    const onConnected = vi.fn();
    renderInTheme(<ConnectAccountAction connectorId="c-1" onConnected={onConnected} />);

    await signInInstead();

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(popup.location.href).toBe('https://api.notion.com/v1/oauth/authorize?state=s'));
    // Not opened with noopener: the callback page reports back through window.opener.
    expect(String(open.mock.calls[0][2])).not.toContain('noopener');

    // Another origin, or another connector's popup, is not this sign-in.
    window.dispatchEvent(
      new MessageEvent('message', { origin: 'https://evil.example', data: { type: 'CONNECTOR_OAUTH_SUCCESS' } })
    );
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        data: { type: 'CONNECTOR_OAUTH_SUCCESS', connectorId: 'c-9' },
      })
    );
    expect(api.getMyUserAccessConnectors).toHaveBeenCalledTimes(1);

    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        data: { type: 'CONNECTOR_OAUTH_SUCCESS', connectorId: 'c-1' },
      })
    );
    expect(await screen.findByText('Connected as dana@example.com')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull();
    expect(onConnected).toHaveBeenCalledTimes(1);
  });

  it('sends the sign-in window to a web address only', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([notion]);
    api.startUserAccessSignIn.mockResolvedValue('javascript:alert(1)');
    const popup = { closed: false, close: vi.fn(), location: { href: '' } };
    vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    await signInInstead();

    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(popup.location.href).toBe('');
    expect(popup.close).toHaveBeenCalled();
  });

  it('shows why a sign-in failed, and says so when the browser blocks the window', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([notion]);
    api.startUserAccessSignIn.mockResolvedValue('https://api.notion.com/v1/oauth/authorize?state=s');
    const popup = { closed: false, close: vi.fn(), location: { href: '' } };
    const open = vi.spyOn(window, 'open').mockReturnValue(popup as unknown as Window);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    await signInInstead();
    await waitFor(() => expect(popup.location.href).not.toBe(''));
    window.dispatchEvent(
      new MessageEvent('message', {
        origin: window.location.origin,
        data: { type: 'CONNECTOR_OAUTH_ERROR', error: 'Access denied' },
      })
    );
    expect((await screen.findByRole('alert')).textContent).toBe('Access denied');

    open.mockReturnValue(null);
    await signInInstead();
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/blocked the sign-in window/));
  });

  it('asks for a token in a dialog when the connector has no sign-in, and shows the server reason', async () => {
    const tokenOnly = { ...notion, signInAvailable: false };
    api.getMyUserAccessConnectors
      .mockResolvedValueOnce([tokenOnly])
      .mockResolvedValue([{ ...tokenOnly, connected: true, connection: connection() }]);
    api.connectUserAccess
      .mockRejectedValueOnce({
        type: 'VALIDATION_ERROR',
        message: 'This token belongs to another workspace.',
        statusCode: 400,
      })
      .mockResolvedValue(connection());
    const open = vi.spyOn(window, 'open');
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));
    const dialog = await screen.findByRole('dialog');
    expect(open).not.toHaveBeenCalled();
    fireEvent.change(within(dialog).getByLabelText('Personal access token'), { target: { value: ' secret ' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Connect' }));
    expect(await within(dialog).findByText('This token belongs to another workspace.')).toBeTruthy();

    fireEvent.click(within(dialog).getByRole('button', { name: 'Connect' }));
    expect(await screen.findByText('Connected as dana@example.com')).toBeTruthy();
    expect(api.connectUserAccess).toHaveBeenLastCalledWith('c-1', 'secret');
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('turns every button for that connector into Connected (one per reminder)', async () => {
    const tokenOnly = { ...notion, signInAvailable: false };
    api.getMyUserAccessConnectors
      .mockResolvedValueOnce([tokenOnly])
      .mockResolvedValueOnce([tokenOnly])
      .mockResolvedValue([{ ...tokenOnly, connected: true, connection: connection() }]);
    api.connectUserAccess.mockResolvedValue(connection());
    renderInTheme(
      <>
        <ConnectAccountAction connectorId="c-1" />
        <ConnectAccountAction connectorId="c-1" />
      </>
    );

    await waitFor(() => expect(screen.getAllByRole('button', { name: 'Connect' })).toHaveLength(2));
    fireEvent.click(screen.getAllByRole('button', { name: 'Connect' })[0]);
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Personal access token'), { target: { value: 'secret' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Connect' }));

    await waitFor(() => expect(screen.getAllByText('Connected as dana@example.com')).toHaveLength(2));
  });

  it('offers Reconnect when the connection stopped working', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([
      { ...notion, connected: true, connection: connection({ status: 'revoked', lastError: 'Token revoked' }) },
    ]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);
    expect(await screen.findByRole('button', { name: 'Reconnect' })).toBeTruthy();
  });
});

describe('Which workspace to choose', () => {
  it.each([
    ['Connect', notion],
    ['Reconnect', { ...notion, connection: connection({ status: 'revoked' }) }],
  ])('is named beside %s', async (name, item) => {
    api.getMyUserAccessConnectors.mockResolvedValue([{ ...item, workspaceName: 'Acme & Co' }]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    const button = await screen.findByRole('button', { name });
    const line = screen.getByText('Create the token in the Acme & Co workspace.');
    expect(document.getElementById(button.getAttribute('aria-describedby') ?? '')?.contains(line)).toBe(true);
  });

  it('is left to the admin when the name is not known', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([{ ...notion, workspaceName: null }]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    expect(
      await screen.findByText('Your admin can tell you which Notion workspace the Team Notion connector uses.')
    ).toBeTruthy();
  });

  it.each([
    [{ workspaceName: 'Acme Workspace' }, 'Create the token in Acme Workspace.'],
    [
      { workspaceName: null, name: 'Notion Connector' },
      'Your admin can tell you which Notion workspace Notion Connector uses.',
    ],
  ])('does not say a noun twice (%o)', async (given, line) => {
    api.getMyUserAccessConnectors.mockResolvedValue([{ ...notion, ...given }]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    expect(await screen.findByText(line)).toBeTruthy();
  });

  it('is not mentioned for a source that sends none', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([notion]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    await screen.findByRole('button', { name: 'Connect' });
    expect(screen.queryByText(/workspace/)).toBeNull();
  });

  it.each([
    ['Acme', 'Create the token in the Acme workspace.'],
    [null, 'Your admin can tell you which Notion workspace the Team Notion connector uses.'],
  ])('is in the token dialog too (name %s)', async (workspaceName, line) => {
    api.getMyUserAccessConnectors.mockResolvedValue([{ ...notion, signInAvailable: false, workspaceName }]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);

    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));
    expect(within(screen.getByRole('dialog')).getByText(line)).toBeTruthy();
  });
});

describe('Disconnecting your own account', () => {
  const connected = { ...notion, connected: true, connection: connection() };

  const confirmDisconnect = async () => {
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect your account from Team Notion' }));
    return screen.findByRole('alertdialog');
  };

  it('asks first, then removes only that connection, without counting as a connect', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([connected]);
    api.disconnectUserAccess.mockImplementation(async () => {
      api.getMyUserAccessConnectors.mockResolvedValue([notion]);
    });
    const onConnected = vi.fn();
    renderInTheme(
      <>
        <ConnectAccountAction connectorId="c-1" canDisconnect onConnected={onConnected} />
        {/* A notification row: no Disconnect of its own. */}
        <ConnectAccountAction connectorId="c-1" />
      </>
    );
    await waitFor(() => expect(screen.getAllByText('Connected as dana@example.com')).toHaveLength(2));
    expect(screen.getAllByRole('button', { name: /^Disconnect/ })).toHaveLength(1);

    const confirm = await confirmDisconnect();
    expect(api.disconnectUserAccess).not.toHaveBeenCalled();
    expect(confirm.querySelector('[data-ph-connect-account-dialog]')?.textContent).toBe(
      'You stop seeing results from this connector until you connect again.'
    );
    fireEvent.click(within(confirm).getByRole('button', { name: 'Disconnect' }));

    await waitFor(() => expect(screen.getAllByRole('button', { name: 'Connect' })).toHaveLength(2));
    expect(api.disconnectUserAccess).toHaveBeenCalledExactlyOnceWith('c-1');
    expect(screen.queryByText(/^Connected as/)).toBeNull();
    expect(toastTitles()).toContain('Disconnected from Team Notion');
    expect(onConnected).not.toHaveBeenCalled();
  });

  it('keeps the connection on cancel or a refusal', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([connected]);
    api.disconnectUserAccess.mockRejectedValue(serverRefusal(503, 'The connection could not be removed. Try again.'));
    renderInTheme(<ConnectAccountAction connectorId="c-1" canDisconnect />);

    fireEvent.click(within(await confirmDisconnect()).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(api.disconnectUserAccess).not.toHaveBeenCalled();

    fireEvent.click(within(await confirmDisconnect()).getByRole('button', { name: 'Disconnect' }));
    await waitFor(() => expect(api.disconnectUserAccess).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect((screen.getByRole('button', { name: 'Disconnect' }) as HTMLButtonElement).disabled).toBe(false)
    );
    expect(screen.getByText('Connected as dana@example.com')).toBeTruthy();
    expect(toastTitles()).not.toContain('Disconnected from Team Notion');
  });

  it('offers Reconnect and Disconnect, and says why, when the connection stopped working', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([
      { ...connected, signInAvailable: false, connection: connection({ status: 'revoked' }) },
    ]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" canDisconnect />);

    expect(await screen.findByRole('button', { name: 'Reconnect' })).toBeTruthy();
    expect(screen.getByText('Needs to reconnect')).toBeTruthy();
    expect(await confirmDisconnect()).toBeTruthy();
  });
});

describe('Your own connection: edges', () => {
  const connected = { ...notion, connected: true, connection: connection() };
  const disconnectButton = () => screen.findByRole('button', { name: 'Disconnect your account from Team Notion' });

  it('keeps Disconnect outside the live region', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([connected]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" canDisconnect />);
    const button = await disconnectButton();
    const status = screen.getByRole('status');
    expect(status.contains(button)).toBe(false);
    expect(status.textContent).toBe('Connected as dana@example.com');
  });

  it('marks the confirm overlay so a host panel stays open', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([connected]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" canDisconnect />);
    fireEvent.click(await disconnectButton());
    const dialog = await screen.findByRole('alertdialog');
    const overlay = document.querySelector('.rt-BaseDialogOverlay:has([data-ph-connect-account-dialog])');
    expect(overlay?.contains(dialog)).toBe(true);
  });

  it('sends one DELETE for a double click, and Escape does not close it while busy', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([connected]);
    let release: () => void = () => {};
    api.disconnectUserAccess.mockImplementation(() => new Promise<void>((r) => (release = r)));
    renderInTheme(<ConnectAccountAction connectorId="c-1" canDisconnect />);
    fireEvent.click(await disconnectButton());
    const dialog = await screen.findByRole('alertdialog');
    const confirm = within(dialog).getByRole('button', { name: 'Disconnect' });
    fireEvent.click(confirm);
    fireEvent.click(within(dialog).getByRole('button', { name: /Disconnect/ }));
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(screen.getByRole('alertdialog')).toBeTruthy();
    await act(async () => release());
    expect(api.disconnectUserAccess).toHaveBeenCalledTimes(1);
  });

  it('offers no Disconnect or state word on a notification, also when the connection stopped working', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([{ ...connected, connection: connection({ status: 'revoked' }) }]);
    renderInTheme(<ConnectAccountAction connectorId="c-1" />);
    await screen.findByRole('button', { name: 'Reconnect' });
    expect(screen.queryByRole('button', { name: /Disconnect/ })).toBeNull();
    expect(screen.queryByText('Needs to reconnect')).toBeNull();
  });

  it('wraps a long connector name and account', async () => {
    const long = 'N'.repeat(300);
    api.getMyUserAccessConnectors.mockResolvedValue([
      { ...connected, name: long, connection: connection({ sourceEmail: `${'x'.repeat(200)}@example.com` }) },
    ]);
    renderInTheme(<MyConnections />);
    expect((await screen.findByText(long)).style.overflowWrap).toBe('anywhere');
    expect((await screen.findByText(/^Connected as x+/)).style.overflowWrap).toBe('anywhere');
  });

  it('says so when the read after a disconnect fails, instead of dropping the action', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([connected]);
    api.disconnectUserAccess.mockImplementation(async () => {
      api.getMyUserAccessConnectors.mockRejectedValue(new Error('down'));
    });
    renderInTheme(<MyConnections />);
    fireEvent.click(await disconnectButton());
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Disconnect' }));
    const alert = await screen.findByRole('alert');
    expect(screen.queryByText(/^Connected as/)).toBeNull();
    api.getMyUserAccessConnectors.mockResolvedValue([notion]);
    fireEvent.click(within(alert).getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('button', { name: 'Connect' })).toBeTruthy();
  });

  it.each(['while the confirm closes', 'after the confirm has closed'])(
    'moves focus to Connect after a disconnect, when the row refreshes %s',
    async (when) => {
      let refresh: () => void = () => {};
      api.getMyUserAccessConnectors.mockResolvedValueOnce([connected]).mockImplementation(
        () =>
          new Promise((resolve) => {
            refresh = () => resolve([notion]);
          })
      );
      api.disconnectUserAccess.mockImplementation(async () => {
        if (when === 'while the confirm closes') setTimeout(() => refresh());
      });
      renderInTheme(<MyConnections />);
      const button = await disconnectButton();
      button.focus();
      fireEvent.click(button);
      fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Disconnect' }));
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
      await act(async () => refresh());
      const connect = await screen.findByRole('button', { name: 'Connect' });
      await waitFor(() => expect(document.activeElement).toBe(connect));
    }
  );
});

describe('MyConnections (Your connectors)', () => {
  it('lists each connector that needs your account, with its action', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([notion]);
    renderInTheme(<MyConnections />);

    expect(await screen.findByRole('heading', { name: 'Connectors that need your account' })).toBeTruthy();
    expect(screen.getByText('Team Notion')).toBeTruthy();
    expect(await screen.findByRole('button', { name: 'Connect' })).toBeTruthy();
  });

  it('reads the list once for every row, and once more after a disconnect', async () => {
    const two = [
      { ...notion, connected: true, connection: connection() },
      { ...notion, connectorId: 'c-2', name: 'Other Notion' },
    ];
    api.getMyUserAccessConnectors.mockResolvedValue(two);
    api.disconnectUserAccess.mockResolvedValue(undefined);
    renderInTheme(<MyConnections />);
    await screen.findByRole('button', { name: 'Connect' });
    expect(api.getMyUserAccessConnectors).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button', { name: 'Disconnect your account from Team Notion' }));
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Disconnect' }));
    await waitFor(() => expect(api.getMyUserAccessConnectors).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(api.getMyUserAccessConnectors).toHaveBeenCalledTimes(2);
  });

  it('ignores an older read that answers after a newer one', async () => {
    const stale = [{ ...notion, connected: true, connection: connection() }];
    let answerOld: () => void = () => {};
    api.getMyUserAccessConnectors
      .mockResolvedValueOnce(stale)
      .mockImplementationOnce(() => new Promise((resolve) => (answerOld = () => resolve(stale))))
      .mockResolvedValue([notion]);
    renderInTheme(<MyConnections />);
    await screen.findByText('Connected as dana@example.com');
    const changed = () => window.dispatchEvent(new CustomEvent(CONNECTED_EVENT, { detail: 'c-1' }));

    await act(async () => void changed());
    await act(async () => void changed());
    await act(async () => answerOld());

    expect(screen.getByRole('button', { name: 'Connect' })).toBeTruthy();
    expect(screen.queryByText(/^Connected as/)).toBeNull();
  });

  it('can retry a failed read, and renders nothing when there is no such connector', async () => {
    api.getMyUserAccessConnectors.mockRejectedValueOnce(new Error('down')).mockResolvedValue([]);
    const { container } = renderInTheme(<MyConnections />);

    expect((await screen.findByRole('alert')).textContent).toContain(
      "We couldn't load the connectors that need your account."
    );
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

    await waitFor(() => expect(container.querySelector('section')).toBeNull());
    expect(api.getMyUserAccessConnectors).toHaveBeenCalledTimes(2);
  });
});

const person = (over: Partial<UserAccessRoster['people'][number]>): UserAccessRoster['people'][number] => ({
  name: null,
  email: 'x@example.com',
  sourceUserId: null,
  userId: null,
  status: 'not_invited',
  connection: null,
  invite: null,
  ...over,
});

const roster = (over: Partial<UserAccessRoster> = {}): UserAccessRoster => ({
  membersUpdatedAt: Date.now() - 2 * 60 * 60 * 1000,
  people: [
    person({ name: 'Ada Lovelace', email: 'ada@example.com', userId: 'u-2', status: 'not_invited' }),
    person({
      email: 'bob@example.com',
      userId: 'u-3',
      status: 'invited',
      invite: { firstSentAt: 1, lastSentAt: Date.now() - 3 * 86400000, sendCount: 1, optedOut: false },
    }),
    person({ email: 'dana@example.com', userId: 'u-1', status: 'connected', connection: connection() }),
    person({ email: 'eve@example.com', sourceUserId: 'n-9', status: 'no_account' }),
    person({
      email: 'olga@example.com',
      userId: 'u-5',
      status: 'opted_out',
      invite: { firstSentAt: null, lastSentAt: null, sendCount: 0, optedOut: true },
    }),
  ],
  counts: { connected: 1, needs_reconnect: 0, invited: 1, not_invited: 1, opted_out: 1, no_account: 1 },
  total: 5,
  ...over,
});

const rowOf = (text: string) => screen.getByText(text).closest('li') as HTMLElement;

/** Render the admin view and wait for the people list. */
const openPeople = async () => {
  renderInTheme(<ConnectedUsers connectorId="c-1" />);
  await screen.findByText('Ada Lovelace');
};

describe('ConnectedUsers (admin)', () => {
  beforeEach(() => api.getMyUserAccessConnectors.mockResolvedValue([notion]));

  it('renders nothing for a connector that is not in per-user mode', async () => {
    api.getUserAccessRoster.mockRejectedValue({ type: 'NOT_FOUND', message: 'Connector not found', statusCode: 404 });
    const { container } = renderInTheme(<ConnectedUsers connectorId="c-1" />);
    await waitFor(() =>
      expect(api.getUserAccessRoster).toHaveBeenCalledWith('c-1', { q: undefined, offset: 0, limit: 20 })
    );
    expect(container.querySelector('section')).toBeNull();
  });

  it('shows the summary, the people and Invite all without a search, and no Disconnect on your own row', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([{ ...notion, connected: true, connection: connection() }]);
    api.getUserAccessRoster.mockResolvedValue(roster({ counts: { ...roster().counts, needs_reconnect: 2 } }));
    await openPeople();

    expect(screen.getByText('1 of 7 people connected · 2 need to reconnect')).toBeTruthy();
    expect(screen.getByText(/^Member list last read /)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Invite all (4)' })).toBeTruthy();
    const list = screen.getByRole('region', { name: 'People who can connect' });
    expect(list.getAttribute('tabindex')).toBe('0');
    expect(await screen.findByText('Connected as dana@example.com')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Disconnect/ })).toBeNull();
  });

  it('reads the roster once for the summary and the first page', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    await openPeople();
    await act(async () => {});
    expect(api.getUserAccessRoster).toHaveBeenCalledExactlyOnceWith('c-1', { q: undefined, offset: 0, limit: 20 });
  });

  it('reads the roster again after you connect your own account', async () => {
    api.getMyUserAccessConnectors.mockResolvedValue([{ ...notion, signInAvailable: false }]);
    api.connectUserAccess.mockResolvedValue(connection());
    api.getUserAccessRoster.mockResolvedValue(roster());
    await openPeople();

    fireEvent.click(await screen.findByRole('button', { name: 'Connect' }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.change(within(dialog).getByLabelText('Personal access token'), { target: { value: 'secret' } });
    fireEvent.click(within(dialog).getByRole('button', { name: 'Connect' }));

    await waitFor(() => expect(api.getUserAccessRoster).toHaveBeenCalledTimes(2));
  });

  it('brings Invite all back when the search is cleared', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    await openPeople();
    const box = screen.getByRole('textbox', { name: 'Search people by name or email' });
    fireEvent.change(box, { target: { value: 'a' } });
    expect(screen.queryByRole('button', { name: /^Invite all/ })).toBeNull();
    fireEvent.change(box, { target: { value: '' } });
    expect(screen.getByRole('button', { name: 'Invite all (2)' })).toBeTruthy();
  });

  it('resets the search and reads the new roster when the connector changes', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    const view = renderInTheme(<ConnectedUsers connectorId="c-1" />);
    await screen.findByText('Ada Lovelace');
    const name = 'Search people by name or email';
    fireEvent.change(screen.getByRole('textbox', { name }), { target: { value: 'ada' } });
    view.rerender(
      <Theme>
        <ConnectedUsers connectorId="c-2" />
      </Theme>
    );
    await waitFor(() =>
      expect(api.getUserAccessRoster).toHaveBeenCalledWith('c-2', { q: undefined, offset: 0, limit: 20 })
    );
    await new Promise((r) => setTimeout(r, 400)); // past the search debounce
    expect(api.getUserAccessRoster.mock.calls.filter((c) => c[1]?.q === 'ada')).toHaveLength(0);
    expect((screen.getByRole('textbox', { name }) as HTMLInputElement).value).toBe('');
    expect(api.getUserAccessRoster.mock.calls.filter((c) => c[0] === 'c-2')).toHaveLength(1);
  });

  it('puts the remove confirm in the drawer host', async () => {
    const host = document.createElement('div');
    document.body.appendChild(host);
    api.getUserAccessRoster.mockResolvedValue(roster());
    renderInTheme(<ConnectedUsers connectorId="c-1" container={host} />);
    await screen.findByText('Ada Lovelace');
    fireEvent.click(screen.getByRole('button', { name: 'Remove the connection of dana@example.com' }));
    expect(host.contains(await screen.findByRole('alertdialog'))).toBe(true);
    host.remove();
  });

  it('lists a page of people with statuses and labelled actions', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    await openPeople();

    expect(api.getUserAccessRoster).toHaveBeenLastCalledWith('c-1', { q: undefined, offset: 0, limit: 20 });
    expect(screen.getByRole('button', { name: 'Invite all (2)' })).toBeTruthy();
    expect(within(rowOf('Ada Lovelace')).getByText('Not invited')).toBeTruthy();
    expect(within(rowOf('Ada Lovelace')).getByRole('button', { name: 'Invite Ada Lovelace' })).toBeTruthy();
    expect(within(rowOf('bob@example.com')).getByRole('button', { name: 'Remind bob@example.com' })).toBeTruthy();
    expect(within(rowOf('bob@example.com')).getByText(/Last sent /)).toBeTruthy();
    expect(within(rowOf('eve@example.com')).getByText(/Invite them to PipesHub first/)).toBeTruthy();
    expect(within(rowOf('eve@example.com')).queryByRole('button')).toBeNull();
    expect(within(rowOf('olga@example.com')).queryByRole('button')).toBeNull();
    expect(
      within(rowOf('dana@example.com')).getByRole('button', { name: 'Remove the connection of dana@example.com' })
    ).toBeTruthy();
  });

  it('searches on the server, hides Invite all while searching, and says when no one matches', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    await openPeople();
    api.getUserAccessRoster.mockResolvedValue(roster({ people: [], total: 0 }));

    fireEvent.change(screen.getByRole('textbox', { name: 'Search people by name or email' }), {
      target: { value: 'zed' },
    });

    expect(await screen.findByText('No one matches “zed”')).toBeTruthy();
    expect(api.getUserAccessRoster).toHaveBeenLastCalledWith('c-1', { q: 'zed', offset: 0, limit: 20 });
    expect(screen.queryByRole('button', { name: /^Invite all/ })).toBeNull();
  });

  it('loads the next page when the list is scrolled to the end', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster({ total: 45 }));
    await openPeople();
    const list = screen.getByRole('list').parentElement as HTMLElement;
    Object.defineProperties(list, {
      scrollHeight: { value: 600, configurable: true },
      clientHeight: { value: 320, configurable: true },
      scrollTop: { value: 280, configurable: true },
    });
    fireEvent.scroll(list);
    await waitFor(() =>
      expect(api.getUserAccessRoster).toHaveBeenLastCalledWith('c-1', { q: undefined, offset: 20, limit: 20 })
    );
  });

  it('queues Invite all and reads the roster again', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    api.inviteUserAccess.mockResolvedValue({ sent: 2, emailed: null, queued: true, skipped: [] });
    await openPeople();
    const calls = api.getUserAccessRoster.mock.calls.length;

    fireEvent.click(screen.getByRole('button', { name: 'Invite all (2)' }));

    await waitFor(() => expect(api.inviteUserAccess).toHaveBeenCalledWith('c-1', { all: true }));
    await waitFor(() =>
      expect(toastTitles()).toContain("Sending to 2 people. They'll get a notification and an email.")
    );
    await waitFor(() => expect(api.getUserAccessRoster.mock.calls.length).toBeGreaterThan(calls));
  });

  it('reminds one person and reports mail that could not be sent', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    api.inviteUserAccess.mockResolvedValue({ sent: 1, emailed: 0, queued: false, skipped: [] });
    await openPeople();

    fireEvent.click(screen.getByRole('button', { name: 'Remind bob@example.com' }));

    await waitFor(() => expect(api.inviteUserAccess).toHaveBeenCalledWith('c-1', { userIds: ['u-3'] }));
    await waitFor(() => expect(toastTitles()).toContain('Sent to 1 person'));
    expect(toasts()[0].description).toBe(
      'Email could not be sent to 1 person; they still got an in-app notification.'
    );
  });

  it('explains why nothing was sent instead of "Sent to 0 people"', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    api.inviteUserAccess.mockResolvedValue({
      sent: 0,
      emailed: 0,
      queued: false,
      skipped: [{ userId: 'u-3', reason: 'recently_sent' }],
    });
    await openPeople();

    fireEvent.click(screen.getByRole('button', { name: 'Remind bob@example.com' }));

    await waitFor(() => expect(toastTitles()).toContain('Nothing was sent'));
    expect(toasts()[0].variant).toBe('warning');
    expect(toasts()[0].description).toBe('Already sent something in the last day.');
  });

  it('cannot invite all when nobody is left, and says when the member list is not read yet', async () => {
    api.getUserAccessRoster.mockResolvedValue(
      roster({
        membersUpdatedAt: null,
        counts: { connected: 1, needs_reconnect: 0, invited: 0, not_invited: 0, opted_out: 0, no_account: 0 },
      })
    );
    await openPeople();

    expect((screen.getByRole('button', { name: 'Invite all (0)' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText('The member list appears after the next sync')).toBeTruthy();
  });

  it('removes a connection after confirming, then reads the list again', async () => {
    api.getUserAccessRoster.mockResolvedValue(roster());
    api.removeUserAccessConnection.mockResolvedValue(undefined);
    await openPeople();
    const calls = api.getUserAccessRoster.mock.calls.length;

    fireEvent.click(screen.getByRole('button', { name: 'Remove the connection of dana@example.com' }));
    const confirm = await screen.findByRole('alertdialog');
    fireEvent.click(within(confirm).getByRole('button', { name: 'Remove' }));

    await waitFor(() => expect(api.removeUserAccessConnection).toHaveBeenCalledWith('c-1', 'u-1'));
    await waitFor(() => expect(api.getUserAccessRoster.mock.calls.length).toBeGreaterThan(calls));
    expect(screen.getByText('Ada Lovelace')).toBeTruthy();
  });
});

describe('connect-account landing page', () => {
  const originalLocation = window.location;
  const assign = vi.fn();
  const at = (search: string) =>
    Object.defineProperty(window, 'location', {
      value: {
        search,
        assign,
        origin: 'http://localhost',
        pathname: '/connect-account/',
        href: `http://localhost/connect-account/${search}`,
      },
      configurable: true,
    });
  const info = {
    connectorName: 'Team Notion',
    sourceType: 'Notion',
    email: 'ada@example.com',
    connected: false,
    signInAvailable: true,
    expiresAt: 0,
  };

  afterEach(() => {
    Object.defineProperty(window, 'location', { value: originalLocation, configurable: true });
    assign.mockReset();
    sessionStorage.clear();
    vi.restoreAllMocks();
  });

  it('takes the token out of the address bar but keeps it for a reload in this tab', async () => {
    let entryState: unknown = null;
    const replaceState = vi.spyOn(window.history, 'replaceState').mockImplementation((data) => {
      entryState = data;
    });
    at('?token=c-1.abc&optOut=1');
    api.getUserAccessLinkInfo.mockResolvedValue(info);
    const first = renderInTheme(<ConnectAccountClient />);
    await screen.findByText('Stop reminders for Team Notion?');
    expect(replaceState.mock.calls.map((c) => c[2])).toEqual(['/connect-account/?optOut=1']);
    first.unmount();

    // A reload of that history entry: same state, no token in the URL.
    vi.spyOn(window.history, 'state', 'get').mockReturnValue(entryState);
    at('');
    renderInTheme(<ConnectAccountClient />);
    expect(await screen.findByText('Connect your Notion account')).toBeTruthy();
    expect(api.getUserAccessLinkInfo).toHaveBeenLastCalledWith('c-1.abc');
  });

  it('sends the person to the app for a token first, takes none here, and can sign in with the source in this tab', async () => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockResolvedValue(info);
    api.authorizeUserAccessLink.mockResolvedValue('https://api.notion.com/v1/oauth/authorize?state=s');
    renderInTheme(<ConnectAccountClient />);

    expect(await screen.findByText('Connect your Notion account')).toBeTruthy();
    expect(screen.getByText('for ada@example.com')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open PipesHub' }).getAttribute('href')).toMatch(/^\/workspace\/connectors\/personal/);
    // Nobody is signed in to PipesHub here: a forwarded link must not store a colleague's token.
    expect(screen.queryByLabelText('Personal access token')).toBeNull();
    expect(screen.getByText(/lists only pages you have full access to/)).toBeTruthy();
    expect(api.getUserAccessLinkInfo).toHaveBeenCalledWith('c-1.abc');

    fireEvent.click(screen.getByRole('button', { name: 'Sign in with Notion instead' }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://api.notion.com/v1/oauth/authorize?state=s'));
    expect(api.authorizeUserAccessLink).toHaveBeenCalledWith('c-1.abc');
  });

  it.each([
    ['Acme', 'Create the token in the Acme workspace.'],
    [null, 'Your admin can tell you which Notion workspace the Team Notion connector uses.'],
  ])('says which workspace to use (name %s)', async (workspaceName, line) => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockResolvedValue({ ...info, workspaceName });
    renderInTheme(<ConnectAccountClient />);
    expect(await screen.findByText(line)).toBeTruthy();
  });

  it('leaves this page for a web address only', async () => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockResolvedValue(info);
    api.authorizeUserAccessLink.mockResolvedValue('javascript:alert(1)');
    renderInTheme(<ConnectAccountClient />);

    fireEvent.click(await screen.findByRole('button', { name: 'Sign in with Notion instead' }));

    expect(await screen.findByText('The sign-in address is not a valid web address, so it was not opened.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sign in with Notion instead' })).toBeNull();
    expect(assign).not.toHaveBeenCalled();
  });

  it('stops the spinner when Back restores the page from the back/forward cache', async () => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockResolvedValue(info);
    api.authorizeUserAccessLink.mockResolvedValue('https://api.notion.com/v1/oauth/authorize?state=s');
    renderInTheme(<ConnectAccountClient />);

    const button = await screen.findByRole('button', { name: 'Sign in with Notion instead' });
    fireEvent.click(button);
    await waitFor(() => expect(assign).toHaveBeenCalled());
    expect((button as HTMLButtonElement).disabled).toBe(true);

    const restored = new Event('pageshow') as PageTransitionEvent;
    Object.defineProperty(restored, 'persisted', { value: true });
    act(() => void window.dispatchEvent(restored));
    expect((button as HTMLButtonElement).disabled).toBe(false);
  });

  it('offers no sign-in for a connector without one', async () => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockResolvedValue({ ...info, signInAvailable: false });
    renderInTheme(<ConnectAccountClient />);
    expect(await screen.findByText(/select Connect to paste yours/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Sign in with Notion instead' })).toBeNull();
  });

  it('says when the account is already connected', async () => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockResolvedValue({ ...info, connected: true });
    renderInTheme(<ConnectAccountClient />);
    expect(await screen.findByText('Your Notion account is already connected.')).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Open PipesHub' }).getAttribute('href')).toBe('/');
    expect(screen.queryByRole('button', { name: 'Sign in with Notion instead' })).toBeNull();
  });

  it('explains an expired or used link', async () => {
    at('?token=c-1.old');
    api.getUserAccessLinkInfo.mockRejectedValue(serverRefusal(404, { error: { code: 'HTTP_NOT_FOUND', message: 'Link not found' } }));
    renderInTheme(<ConnectAccountClient />);
    expect(await screen.findByText(/This link has expired or was already used/)).toBeTruthy();
  });

  it('asks to wait after too many attempts', async () => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockRejectedValue(serverRefusal(429));
    renderInTheme(<ConnectAccountClient />);
    expect(await screen.findByText('Too many attempts, try again in a minute.')).toBeTruthy();
  });

  it("shows the server's reason when the link check fails for another reason", async () => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockRejectedValue(
      serverRefusal(503, { error: { code: 'HTTP_SERVICE_UNAVAILABLE', message: 'Notion is not reachable right now.' } }),
    );
    renderInTheme(<ConnectAccountClient />);
    expect(await screen.findByText('Notion is not reachable right now.')).toBeTruthy();
  });

  it("shows the server's reason when continuing to the source is refused", async () => {
    at('?token=c-1.abc');
    api.getUserAccessLinkInfo.mockResolvedValue(info);
    api.authorizeUserAccessLink.mockRejectedValue(
      serverRefusal(403, { error: { code: 'HTTP_FORBIDDEN', message: 'Your account has no email address, so Notion cannot be matched to you.' } }),
    );
    renderInTheme(<ConnectAccountClient />);
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in with Notion instead' }));
    expect(await screen.findByText('Your account has no email address, so Notion cannot be matched to you.')).toBeTruthy();
  });

  it('asks before turning reminders off with &optOut=1 (mail scanners open links)', async () => {
    at('?token=c-1.abc&optOut=1');
    api.getUserAccessLinkInfo.mockResolvedValue(info);
    api.optOutUserAccessLink.mockResolvedValue(undefined);
    renderInTheme(<ConnectAccountClient />);

    expect(await screen.findByText('Stop reminders for Team Notion?')).toBeTruthy();
    expect(api.optOutUserAccessLink).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Stop reminders' }));
    expect(await screen.findByText("You won't get more reminders for this connector.")).toBeTruthy();
    expect(api.optOutUserAccessLink).toHaveBeenCalledWith('c-1.abc');
  });
});

describe('connector OAuth callback from an emailed link', () => {
  const linkState = btoa(JSON.stringify({ state: 's', connector_id: 'c-1', userAccess: true, linkUser: 'u-1' }))
    .replace(/\+/g, '-')
    .replace(/\//g, '_');
  const at = (query: string) => window.history.replaceState(null, '', `/connectors/oauth/callback/notion?${query}`);

  it('completes through the public route and shows the result in the page', async () => {
    at(`code=abc&state=${linkState}`);
    api.completeUserAccessLink.mockResolvedValue({ success: true, connectorName: 'Notion' });
    renderInTheme(<ConnectorOAuthCallbackClient />);

    expect(
      await screen.findByText('Notion is connected. Your pages will appear in PipesHub search in a few minutes.')
    ).toBeTruthy();
    expect(api.completeUserAccessLink).toHaveBeenCalledWith('abc', linkState);
    expect(api.completeConnectorOAuthCallback).not.toHaveBeenCalled();
    expect(screen.getByRole('link', { name: 'Open PipesHub' }).getAttribute('href')).toBe('/');
  });

  it('shows the reason and points back to the email when it fails', async () => {
    at(`code=abc&state=${linkState}`);
    api.completeUserAccessLink.mockResolvedValue({ success: false, error_message: 'This sign-in link expired.' });
    renderInTheme(<ConnectorOAuthCallbackClient />);

    expect(await screen.findByText('This sign-in link expired.')).toBeTruthy();
    expect(screen.getByText('Use the link in your email to try again.')).toBeTruthy();
    expect(api.completeConnectorOAuthCallback).not.toHaveBeenCalled();
  });

  it('says the user cancelled instead of showing the provider error code', async () => {
    at(`error=access_denied&state=${linkState}`);
    renderInTheme(<ConnectorOAuthCallbackClient />);

    expect(await screen.findByText('You cancelled the sign-in.')).toBeTruthy();
    expect(screen.queryByText('access_denied')).toBeNull();
    expect(api.completeUserAccessLink).not.toHaveBeenCalled();
  });

  it('gives a translated message when no code came back', async () => {
    at(`state=${linkState}`);
    renderInTheme(<ConnectorOAuthCallbackClient />);
    expect(await screen.findByText('The sign-in did not finish. Try again.')).toBeTruthy();
  });
});
