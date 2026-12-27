import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { en } from '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useUserStore } from '@/lib/store/user-store';
import type { OAuthClient } from '../../types';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/chat/components/chat-panel/expansion-panels/connectors-collections', () => ({
  CollectionsTab: () => null,
}));

const getOAuthClient = vi.hoisted(() => vi.fn());
const updateOAuthClient = vi.hoisted(() => vi.fn());
const regenerateOAuthClientSecret = vi.hoisted(() => vi.fn());
const setOAuthClientTokenIdentity = vi.hoisted(() => vi.fn());
const listServiceAccounts = vi.hoisted(() => vi.fn().mockResolvedValue({ serviceAccounts: [] }));
vi.mock('../../api', () => ({
  Oauth2Api: {
    getOAuthClient,
    updateOAuthClient,
    getScopes: vi.fn().mockResolvedValue({ scopes: {} }),
    regenerateOAuthClientSecret,
    setOAuthClientTokenIdentity,
  },
}));
vi.mock('../../../../service-accounts/api', () => ({
  ServiceAccountsApi: { list: listServiceAccounts },
}));

import { ManageOAuthApplicationPanel } from '../manage-oauth-application-panel';

const ME = '507f1f77bcf86cd799439011';
const SOMEONE_ELSE = '507f1f77bcf86cd799439013';
const text = en.workspace.oauth2;

const app = (createdBy: string): OAuthClient => ({
  id: 'a1',
  clientId: 'cid',
  name: 'Payroll',
  redirectUris: ['https://app.example/cb'],
  allowedGrantTypes: ['authorization_code'],
  allowedScopes: [],
  status: 'active',
  createdBy,
});

async function openPanelFor(
  createdBy: string,
  { profileLoaded = true, isAdmin = true, grants = app(createdBy).allowedGrantTypes } = {}
) {
  installBrowserShims();
  useUserStore.setState({
    profile: !profileLoaded ? null : {
      userId: ME,
      firstName: null,
      lastName: null,
      fullName: 'Admin',
      email: 'admin@example.com',
      isAdmin,
      avatarUrl: null,
      hasLoggedIn: true,
    },
  });
  getOAuthClient.mockResolvedValue({ ...app(createdBy), allowedGrantTypes: grants });
  renderInTheme(
    <ManageOAuthApplicationPanel open onOpenChange={() => {}} clientId="a1" onSaved={() => {}} />
  );
  await screen.findAllByRole('tab');
}

function nameInput(): HTMLInputElement {
  return screen.getByDisplayValue('Payroll') as HTMLInputElement;
}

describe('ManageOAuthApplicationPanel for an app someone else created', () => {
  afterEach(() => {
    cleanup();
    useUserStore.setState({ profile: null });
  });

  it('says only the creator can change it and offers no way to', async () => {
    await openPanelFor(SOMEONE_ELSE);

    expect(screen.getByText(text.manageApplication.creatorOnlyNotice)).toBeTruthy();
    expect(screen.queryByText(text.manageApplication.generateSecret)).toBeNull();
    // Switched off by the surrounding <fieldset disabled>, which jsdom reports through :disabled.
    expect(nameInput().matches(':disabled')).toBe(true);
    expect(screen.queryByText(text.manageApplication.saveChanges)).toBeNull();
  });

  it('still lets the admin suspend it', async () => {
    await openPanelFor(SOMEONE_ELSE);
    const advanced = document.querySelector('[role="tab"][id$="-trigger-advanced"]') as HTMLElement;
    fireEvent.mouseDown(advanced);
    fireEvent.click(advanced);

    const suspend = await screen.findByRole('button', {
      name: text.manageApplication.suspendApplicationButton,
    });
    expect((suspend as HTMLButtonElement).disabled).toBe(false);
  });

  it('shows it read-only until the signed-in profile has loaded', async () => {
    await openPanelFor(SOMEONE_ELSE, { profileLoaded: false });

    expect(screen.queryByText(text.manageApplication.generateSecret)).toBeNull();
    expect(nameInput().matches(':disabled')).toBe(true);
  });

  it('keeps everything editable for the app\'s creator', async () => {
    await openPanelFor(ME);

    expect(screen.queryByText(text.manageApplication.creatorOnlyNotice)).toBeNull();
    expect(screen.getByText(text.manageApplication.generateSecret)).toBeTruthy();
    expect(nameInput().matches(':disabled')).toBe(false);
  });
});

describe('ManageOAuthApplicationPanel, an admin and an app of another person with no service account', () => {
  const manage = text.manageApplication;

  afterEach(() => {
    cleanup();
    setOAuthClientTokenIdentity.mockReset();
    useUserStore.setState({ profile: null });
  });

  it('chooses the account for it, and nothing else of the app', async () => {
    listServiceAccounts.mockResolvedValueOnce({
      serviceAccounts: [{ id: 's1', fullName: 'Export robot', email: 'robot@example.com', isDisabled: false }],
    });
    setOAuthClientTokenIdentity.mockResolvedValue({ ...app(SOMEONE_ELSE), tokenIdentityUserId: 's1' });
    await openPanelFor(SOMEONE_ELSE, { grants: ['client_credentials'] });

    // The select of the picker, opened from the keyboard: jsdom has no pointer capture.
    const picker = await screen.findByRole('combobox');
    expect(picker.matches(':disabled')).toBe(false);
    // Said before anything is saved: who will be able to act as the chosen account.
    expect(screen.getByText(manage.identityBindHolder, { exact: false })).toBeTruthy();
    // The notice does not say "only the creator" about the one thing this administrator can do.
    expect(screen.getByText(manage.creatorOnlyNoticeAccount)).toBeTruthy();
    expect(screen.queryByText(manage.creatorOnlyNotice)).toBeNull();
    fireEvent.keyDown(picker, { key: 'Enter' });
    fireEvent.click(await screen.findByRole('option', { name: /Export robot/ }));
    const use = screen.getByRole('button', { name: manage.identityBindAction }) as HTMLButtonElement;
    expect(use.matches(':disabled')).toBe(false);
    fireEvent.click(use);

    await waitFor(() => expect(setOAuthClientTokenIdentity).toHaveBeenCalledWith('a1', 's1'));
    expect(await screen.findByText(manage.identityBoundNote)).toBeTruthy();
    // With an account chosen there is no picker, and the notice says so no longer.
    expect(screen.getByText(manage.creatorOnlyNotice)).toBeTruthy();
    expect(nameInput().matches(':disabled')).toBe(true);
    expect(screen.queryByText(manage.generateSecret)).toBeNull();
  });
});

describe('ManageOAuthApplicationPanel, an account chosen for an app that is closed before the answer', () => {
  const manage = text.manageApplication;

  afterEach(() => {
    cleanup();
    setOAuthClientTokenIdentity.mockReset();
    listServiceAccounts.mockReset().mockResolvedValue({ serviceAccounts: [] });
    useUserStore.setState({ profile: null });
  });

  it.each([['closed first', true], ['switched straight to it', false]])('changes nothing in the app opened next, %s', async (_name, closes) => {
    listServiceAccounts.mockResolvedValue({
      serviceAccounts: [{ id: 's1', fullName: 'Export robot', email: 'robot@example.com', isDisabled: false }],
    });
    await openPanelFor(SOMEONE_ELSE);
    cleanup();
    const unbound = { ...app(SOMEONE_ELSE), allowedGrantTypes: ['client_credentials'] };
    getOAuthClient.mockImplementation(async (id: string) =>
      id === 'a1' ? unbound : { ...unbound, id: 'a2', clientId: 'cid2', name: 'Docs' },
    );
    let answer: (client: OAuthClient) => void = () => {};
    setOAuthClientTokenIdentity.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    const onSaved = vi.fn();
    const panel = (open: boolean, id: string) => (
      <ManageOAuthApplicationPanel open={open} onOpenChange={() => {}} clientId={id} onSaved={onSaved} />
    );
    const view = renderInTheme(panel(true, 'a1'));
    fireEvent.keyDown(await screen.findByRole('combobox'), { key: 'Enter' });
    fireEvent.click(await screen.findByRole('option', { name: /Export robot/ }));
    fireEvent.click(screen.getByRole('button', { name: manage.identityBindAction }));
    await waitFor(() => expect(setOAuthClientTokenIdentity).toHaveBeenCalledWith('a1', 's1'));

    if (closes) view.rerender(<Theme>{panel(false, 'a1')}</Theme>);
    view.rerender(<Theme>{panel(true, 'a2')}</Theme>);
    await screen.findByDisplayValue('Docs');
    await screen.findByRole('combobox');
    answer({ ...unbound, tokenIdentityUserId: 's1' });
    await waitFor(() => expect(onSaved).toHaveBeenCalled());

    expect(screen.getByRole('combobox')).toBeTruthy();
    expect(screen.queryByText(manage.identityBoundNote)).toBeNull();
    // The next app's own choice is free to be made.
    expect(screen.getByRole('combobox').matches(':disabled')).toBe(false);
  });
});

describe('ManageOAuthApplicationPanel, a creator who is not an admin', () => {
  afterEach(() => {
    cleanup();
    listServiceAccounts.mockClear();
    useUserStore.setState({ profile: null });
  });

  it('is offered no account to choose', async () => {
    listServiceAccounts.mockClear();
    await openPanelFor(ME, { isAdmin: false, grants: ['client_credentials'] });

    expect(screen.queryByRole('combobox')).toBeNull();
    expect(screen.queryByRole('button', { name: text.manageApplication.identityBindAction })).toBeNull();
    expect(listServiceAccounts).not.toHaveBeenCalled();
  });
});

describe('ManageOAuthApplicationPanel generating a new client secret', () => {
  const manage = text.manageApplication;

  afterEach(() => {
    cleanup();
    regenerateOAuthClientSecret.mockReset();
    useUserStore.setState({ profile: null });
  });

  async function askForNewSecret() {
    await openPanelFor(ME);
    fireEvent.click(screen.getByRole('button', { name: manage.generateSecret }));
  }

  const confirmButton = () => screen.getByRole('button', { name: manage.regenerateConfirmAction }) as HTMLButtonElement;

  it('says what stops working and changes nothing until it is confirmed', async () => {
    await askForNewSecret();

    expect(regenerateOAuthClientSecret).not.toHaveBeenCalled();
    expect(await screen.findByText(manage.regenerateTypedConfirmBodyLine2)).toBeTruthy();
    expect(screen.getByText(manage.regenerateTypedConfirmBodyLine1.replace('{{name}}', 'Payroll'))).toBeTruthy();
    expect(confirmButton().disabled).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: text.create.cancel }));
    await waitFor(() => expect(screen.queryByText(manage.regenerateTypedConfirmBodyLine2)).toBeNull());
    expect(regenerateOAuthClientSecret).not.toHaveBeenCalled();
  });

  it('shows the new secret once confirmed', async () => {
    regenerateOAuthClientSecret.mockResolvedValue({ clientSecret: 'new-value', message: 'Done' });
    await askForNewSecret();
    fireEvent.change(await screen.findByTestId('typed-confirm-input'), { target: { value: 'Payroll' } });
    fireEvent.click(confirmButton());

    await waitFor(() => expect(regenerateOAuthClientSecret).toHaveBeenCalledWith('a1'));
    await waitFor(() => expect(screen.queryByText(manage.regenerateTypedConfirmBodyLine2)).toBeNull());
    expect(await screen.findByText(manage.newSecretLabel)).toBeTruthy();
  });

  it('stays open to try again when it fails', async () => {
    regenerateOAuthClientSecret.mockRejectedValue(new Error('no'));
    await askForNewSecret();
    fireEvent.change(await screen.findByTestId('typed-confirm-input'), { target: { value: 'Payroll' } });
    fireEvent.click(confirmButton());

    await waitFor(() => expect(regenerateOAuthClientSecret).toHaveBeenCalled());
    await waitFor(() => expect(confirmButton().disabled).toBe(false));
    expect(screen.queryByText(manage.newSecretLabel)).toBeNull();
  });
});

describe('ManageOAuthApplicationPanel when another app is opened in it', () => {
  afterEach(() => {
    cleanup();
    useUserStore.setState({ profile: null });
  });

  it("does not carry one app's picks to the next app", async () => {
    await openPanelFor(ME);
    getOAuthClient.mockReset();
    getOAuthClient.mockImplementation(async (id: string) =>
      id === 'a1'
        ? { ...app(ME), knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: [] } }
        : { ...app(ME), id: 'a2', clientId: 'cid2', name: 'Docs', knowledgeLimit: undefined },
    );
    cleanup();
    const view = renderInTheme(
      <ManageOAuthApplicationPanel open onOpenChange={() => {}} clientId="a1" onSaved={() => {}} />
    );
    await screen.findByDisplayValue('Payroll');
    const granular = document.querySelector('[role="tab"][id$="-trigger-granular"]') as HTMLElement;
    fireEvent.mouseDown(granular);
    fireEvent.click(granular);
    const only = () => document.getElementById('oauth-app-manage-knowledge-limit-only') as HTMLInputElement;
    await waitFor(() => expect(only().checked).toBe(true));

    view.rerender(
      <Theme>
        <ManageOAuthApplicationPanel open onOpenChange={() => {}} clientId="a2" onSaved={() => {}} />
      </Theme>
    );
    // The name field is on another tab; the second app has loaded once "only" is no longer chosen.
    await waitFor(() => expect(getOAuthClient).toHaveBeenCalledWith('a2'));
    await waitFor(() => expect(only().checked).toBe(false));
    fireEvent.click(only());

    // Nothing is picked for this app yet.
    expect(screen.getAllByText(en.knowledgeLimit.pickOne).length).toBeGreaterThan(0);
  });
});

describe('ManageOAuthApplicationPanel redirect URI check on save', () => {
  afterEach(() => {
    cleanup();
    updateOAuthClient.mockReset();
    useUserStore.setState({ profile: null });
  });

  async function addRedirect(value: string) {
    await openPanelFor(ME);
    fireEvent.click(screen.getByText(text.create.addRedirectUri));
    const fields = screen.getAllByPlaceholderText('https://yourapp.com/callback');
    fireEvent.change(fields[fields.length - 1], { target: { value } });
    fireEvent.click(screen.getByRole('button', { name: text.manageApplication.saveChanges }));
  }

  it('saves when every redirect URI is accepted', async () => {
    await addRedirect('https://other.example/cb');
    await waitFor(() => expect(updateOAuthClient).toHaveBeenCalled());
  });

  it('names the https rule for a plain http URI and does not save', async () => {
    await addRedirect('http://example.com/cb');
    expect(await screen.findByText(text.create.errorRedirectInsecure)).toBeTruthy();
    expect(updateOAuthClient).not.toHaveBeenCalled();
  });
});

describe('ManageOAuthApplicationPanel knowledge limit on save', () => {
  afterEach(() => {
    cleanup();
    updateOAuthClient.mockReset();
    useUserStore.setState({ profile: null });
  });

  // A stored limit the API would now refuse must not block an edit to another field.
  it('leaves an unchanged limit out of the update', async () => {
    await openPanelFor(ME);
    getOAuthClient.mockResolvedValue({
      ...app(ME),
      knowledgeLimit: { apps: ['app-1'], recordGroups: [], records: [] },
    });
    cleanup();
    renderInTheme(
      <ManageOAuthApplicationPanel open onOpenChange={() => {}} clientId="a1" onSaved={() => {}} />
    );
    fireEvent.change(await screen.findByDisplayValue('Payroll'), { target: { value: 'Payroll 2' } });
    fireEvent.click(screen.getByRole('button', { name: text.manageApplication.saveChanges }));

    await waitFor(() => expect(updateOAuthClient).toHaveBeenCalled());
    expect(updateOAuthClient.mock.calls[0][1]).not.toHaveProperty('knowledgeLimit');
    expect(updateOAuthClient.mock.calls[0][1]).toMatchObject({ name: 'Payroll 2' });
  });
});
