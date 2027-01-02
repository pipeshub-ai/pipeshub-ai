import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { AxiosError, AxiosHeaders } from 'axios';
import '@/lib/__tests__/test-i18n';

const usersApi = vi.hoisted(() => ({
  inviteUsers: vi.fn(),
  updateUser: vi.fn(),
  checkInviteStatus: vi.fn(),
}));
vi.mock('../api', () => ({ UsersApi: usersApi }));
const xlsxRead = vi.hoisted(() => ({ fail: null as Error | null }));
vi.mock('xlsx', async (importOriginal) => {
  const actual = await importOriginal<typeof import('xlsx')>();
  return {
    ...actual,
    read: (...args: Parameters<typeof actual.read>) => {
      if (xlsxRead.fail) throw xlsxRead.fail;
      return actual.read(...args);
    },
  };
});
vi.mock('../../groups/api', () => ({
  GroupsApi: { listGroups: vi.fn().mockResolvedValue({ groups: [] }) },
}));

// The panel chrome and the tag editor are covered elsewhere; these tests are
// about what the invite panel sends and what it tells the person afterwards.
vi.mock('../../components', () => ({
  WorkspaceRightPanel: ({
    open,
    primaryLabel,
    primaryDisabled,
    primaryTooltip,
    onPrimaryClick,
    headerActions,
    children,
  }: {
    open: boolean;
    primaryLabel: string;
    primaryDisabled?: boolean;
    primaryTooltip?: string;
    onPrimaryClick: () => void;
    headerActions?: React.ReactNode;
    children: React.ReactNode;
  }) =>
    open ? (
      <div>
        {headerActions}
        <button type="button" disabled={primaryDisabled} title={primaryTooltip} onClick={onPrimaryClick}>
          {primaryLabel}
        </button>
        {children}
      </div>
    ) : null,
  FormField: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  TagInput: ({
    tags,
    error,
    warnings,
    warningsSummary,
  }: {
    tags: Array<{ id: string; value: string; isValid?: boolean }>;
    error?: string;
    warnings?: Record<string, string>;
    warningsSummary?: string;
  }) => (
    <div>
      <p data-testid="summary">{warningsSummary}</p>
      {Object.entries(warnings ?? {}).map(([email, note]) => (
        <p key={email} data-testid="warning" data-email={email}>
          {note}
        </p>
      ))}
      {tags.map((tag) => (
        <span key={tag.id} data-testid="tag" data-invalid={tag.isValid === false ? 'true' : 'false'}>
          {tag.value}
        </span>
      ))}
      {error ? <p role="alert">{error}</p> : null}
    </div>
  ),
  SelectDropdown: () => null,
  SearchableCheckboxDropdown: () => null,
}));

import { processError } from '@/lib/api/api-error';
import { InviteUsersSidebar } from '../components/invite-users-sidebar';
import { useUsersStore } from '../store';
import { installDomShims, renderInTheme, signInAs, toasts, clearToasts } from '../../connectors/__tests__/fixtures';

function httpError(status: number, data: unknown) {
  const error = new AxiosError(`Request failed with status code ${status}`);
  error.response = {
    status,
    statusText: '',
    data,
    headers: new AxiosHeaders(),
    config: { headers: new AxiosHeaders() },
  } as never;
  return processError(error as AxiosError<never>);
}

function tags(...values: Array<[string, boolean]>) {
  return values.map(([value, isValid], i) => ({ id: `t${i}`, value, isValid }));
}

function openPanel(emails: ReturnType<typeof tags>, inviteRole = 'Member') {
  useUsersStore.setState({
    isInvitePanelOpen: true,
    inviteEmails: emails,
    inviteRole,
    inviteGroupIds: [],
    editingInviteUser: null,
  });
  renderInTheme(<InviteUsersSidebar />);
}

function sendButton() {
  return screen.getByRole('button', { name: 'Send invite' });
}

function csvFile(name: string, text: string) {
  const bytes = new TextEncoder().encode(text);
  return { name, arrayBuffer: async () => bytes.buffer } as unknown as File;
}

async function importFile(file: File) {
  const input = document.querySelector('input[type="file"]') as HTMLInputElement;
  Object.defineProperty(input, 'files', { value: [file], configurable: true });
  await act(async () => {
    fireEvent.change(input);
  });
}

beforeEach(() => {
  installDomShims();
  clearToasts();
  signInAs('admin');
  usersApi.inviteUsers.mockReset();
  usersApi.checkInviteStatus.mockReset();
  usersApi.checkInviteStatus.mockResolvedValue({});
  xlsxRead.fail = null;
});

afterEach(() => {
  cleanup();
  useUsersStore.setState({ isInvitePanelOpen: false, inviteEmails: [] });
});

describe('inviting admins', () => {
  const warning = /becomes a full org admin/;

  it('warns that everyone on the list becomes an admin when the role is Admin', () => {
    openPanel(tags(['a@x.com', true], ['b@x.com', true]), 'Admin');

    expect(screen.getByRole('alert').textContent).toMatch(warning);
  });

  it('shows no warning for members', () => {
    openPanel(tags(['a@x.com', true], ['b@x.com', true]));

    expect(screen.queryByText(warning)).toBeNull();
  });
});

describe('warning about addresses already in the workspace', () => {
  it('asks the server which typed addresses already belong, and passes a note for each', async () => {
    usersApi.checkInviteStatus.mockResolvedValue({
      'dave@x.com': 'member',
      'pat@x.com': 'invited',
    });
    openPanel(tags(['Dave@x.com', true], ['pat@x.com', true], ['new@x.com', true]));

    await waitFor(() => expect(screen.getAllByTestId('warning')).toHaveLength(2));
    expect(usersApi.checkInviteStatus).toHaveBeenCalledWith(['dave@x.com', 'pat@x.com', 'new@x.com']);
    const notes = Object.fromEntries(
      screen.getAllByTestId('warning').map((el) => [el.getAttribute('data-email'), el.textContent]),
    );
    expect(notes['dave@x.com']).toBe('dave@x.com is already a member, so no invite will be sent to this address.');
    expect(notes['pat@x.com']).toBe('pat@x.com has already been invited. Sending again will resend their invite.');
    // Sending stays possible: a resend is a real outcome.
    expect((sendButton() as HTMLButtonElement).disabled).toBe(false);
  });

  it('says that an invite brings a removed account back, and that one being deleted cannot be invited', async () => {
    usersApi.checkInviteStatus.mockResolvedValue({ 'gone@x.com': 'removed', 'dave@x.com': 'member' });
    openPanel(tags(['gone@x.com', true], ['dave@x.com', true]));

    await waitFor(() => expect(screen.getAllByTestId('warning')).toHaveLength(2));
    expect(screen.getAllByTestId('warning')[0].textContent).toBe(
      'gone@x.com was removed from this workspace. Inviting them brings back their old account and any data still kept for it.',
    );
    expect(screen.getByTestId('summary').textContent).toMatch(/bring back/);

    usersApi.checkInviteStatus.mockResolvedValue({ 'going@x.com': 'erasing' });
    act(() => {
      useUsersStore.setState({ inviteEmails: tags(['gone@x.com', true], ['going@x.com', true]) });
    });
    await waitFor(() => expect(screen.getByTestId('summary').textContent).toMatch(/^going@x\.com is being permanently deleted/));
  });

  it('does not ask again for an address it already knows, and skips invalid ones', async () => {
    usersApi.checkInviteStatus.mockResolvedValue({});
    openPanel(tags(['a@x.com', true], ['not-an-email', false]));
    await waitFor(() => expect(usersApi.checkInviteStatus).toHaveBeenCalledTimes(1));
    expect(usersApi.checkInviteStatus).toHaveBeenCalledWith(['a@x.com']);

    act(() => {
      useUsersStore.setState({ inviteEmails: tags(['a@x.com', true], ['b@x.com', true]) });
    });
    await waitFor(() => expect(usersApi.checkInviteStatus).toHaveBeenCalledTimes(2));
    expect(usersApi.checkInviteStatus).toHaveBeenLastCalledWith(['b@x.com']);
  });

  it('shows no note, and no error, when the check fails', async () => {
    usersApi.checkInviteStatus.mockRejectedValue(new Error('offline'));
    openPanel(tags(['a@x.com', true]));
    await waitFor(() => expect(usersApi.checkInviteStatus).toHaveBeenCalled());
    expect(screen.queryAllByTestId('warning')).toHaveLength(0);
    expect(toasts()).toHaveLength(0);
  });
});

describe('sending invites', () => {
  it('says nobody was invited when every address already belongs to a member', async () => {
    usersApi.inviteUsers.mockRejectedValue(
      httpError(409, { error: { code: 'HTTP_CONFLICT', message: 'All provided emails already have active accounts' } }),
    );
    openPanel(tags(['a@x.com', true], ['b@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0]).toMatchObject({
      variant: 'info',
      title: 'Already members — no invites sent',
      description: 'Every address already belongs to an active member.',
    });
    expect(useUsersStore.getState().isInvitePanelOpen).toBe(true);
  });

  it('adds no error beside the setup card when the server wants an embedding model first', async () => {
    usersApi.inviteUsers.mockRejectedValue(
      httpError(424, {
        error: { code: 'SETUP_REQUIRED', message: 'Set up an embedding model first', details: { missing: ['embedding'] } },
      }),
    );
    openPanel(tags(['a@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(usersApi.inviteUsers).toHaveBeenCalledTimes(1));
    await act(async () => undefined);
    expect(toasts()).toHaveLength(0);
    expect(useUsersStore.getState().isInvitePanelOpen).toBe(true);
  });

  it('shows the reason, not "already members", when an account is being permanently deleted', async () => {
    const message = 'This account is being permanently deleted; try again later.';
    usersApi.inviteUsers.mockRejectedValue(httpError(409, { error: { code: 'HTTP_CONFLICT', message } }));
    openPanel(tags(['a@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0]).toMatchObject({ variant: 'error', description: message });
  });

  it('ties the notice of a refused invite to the failed call, with its reason and reference', async () => {
    const refusal = httpError(403, {
      error: { code: 'HTTP_FORBIDDEN', message: 'Only admins can invite people.', requestId: 'ref-403' },
    });
    usersApi.inviteUsers.mockRejectedValue(refusal);
    openPanel(tags(['a@example.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0]).toMatchObject({
      variant: 'error',
      title: 'Failed to send invite',
      description: 'Only admins can invite people. Reference: ref-403',
    });
    expect(useUsersStore.getState().isInvitePanelOpen).toBe(true);
  });

  it('tells a member nothing about an account being permanently deleted', async () => {
    signInAs('member');
    usersApi.inviteUsers.mockRejectedValue(
      httpError(409, { error: { code: 'HTTP_CONFLICT', message: 'This account is being permanently deleted; try again later.' } }),
    );
    openPanel(tags(['a@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0]).toMatchObject({ variant: 'info', title: 'Already members — no invites sent' });
  });

  it('reports how many were invited and how many were already members', async () => {
    usersApi.inviteUsers.mockResolvedValue({
      queued: true,
      invited: 2,
      reinvited: 0,
      restored: 0,
      alreadyActive: 1,
    });
    openPanel(tags(['a@x.com', true], ['b@x.com', true], ['c@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0].title).toBe('Invites queued');
    expect(toasts()[0].description).toContain('Emails to 2 users are being sent');
    expect(toasts()[0].description).toContain(
      '1 address already belongs to a member, so no invite was sent to it.',
    );
  });

  it('pluralises the invited count instead of "2 users has been invited"', async () => {
    usersApi.inviteUsers.mockResolvedValue({ queued: false, invited: 2, reinvited: 0, restored: 0, alreadyActive: 0 });
    openPanel(tags(['a@x.com', true], ['b@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0]).toMatchObject({
      variant: 'success',
      title: 'Invite sent!',
      description: '2 users have been invited',
    });
  });

  it('keeps the addresses without a free seat listed, and says so', async () => {
    usersApi.inviteUsers.mockResolvedValue({
      queued: false,
      invited: 1,
      reinvited: 0,
      restored: 0,
      alreadyActive: 0,
      refused: ['b@x.com', 'c@x.com'],
    });
    openPanel(tags(['a@x.com', true], ['B@x.com', true], ['c@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(2));
    expect(toasts().map((toast) => toast.title).sort()).toEqual(['Invite sent!', 'Not everyone was invited']);
    expect(screen.getAllByTestId('tag').map((tag) => tag.textContent)).toEqual(['B@x.com', 'c@x.com']);
    expect(useUsersStore.getState().isInvitePanelOpen).toBe(true);
  });

  it('gives the reason the server names for an address it left out', async () => {
    usersApi.inviteUsers.mockResolvedValue({
      queued: false, invited: 1, reinvited: 0, restored: 0, alreadyActive: 0,
      refused: ['b@x.com'],
      refusedReason: 'Only an admin can bring back a person who was removed.',
    });
    openPanel(tags(['a@x.com', true], ['b@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(2));
    expect(toasts().map((toast) => toast.description)).toContain('Only an admin can bring back a person who was removed.');
  });

  it('keeps the addresses that could not be brought back listed, and names them', async () => {
    usersApi.inviteUsers.mockResolvedValue({
      queued: true,
      invited: 1,
      reinvited: 0,
      restored: 0,
      alreadyActive: 0,
      refused: [],
      notRestored: ['b@x.com'],
    });
    openPanel(tags(['a@x.com', true], ['B@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(2));
    const warning = toasts().find((toast) => toast.title === 'Not everyone was invited');
    expect(warning?.description).toBe('These people could not be brought back just now: b@x.com. Send again in a moment.');
    expect(screen.getAllByTestId('tag').map((tag) => tag.textContent)).toEqual(['B@x.com']);
    expect(useUsersStore.getState().isInvitePanelOpen).toBe(true);
  });

  it('gives each address left out its own reason: no free seat, or not brought back', async () => {
    usersApi.inviteUsers.mockResolvedValue({
      queued: true,
      invited: 1,
      reinvited: 0,
      restored: 0,
      alreadyActive: 0,
      refused: ['b@x.com'],
      notRestored: ['c@x.com'],
    });
    openPanel(tags(['a@x.com', true], ['b@x.com', true], ['c@x.com', true]));

    fireEvent.click(sendButton());

    await waitFor(() => expect(toasts()).toHaveLength(2));
    const warning = toasts().find((toast) => toast.title === 'Not everyone was invited');
    expect(warning?.description).toBe(
      'There was no free seat for these addresses: b@x.com. Once users are removed or seats are added, send again. ' +
        'These people could not be brought back just now: c@x.com. Send again in a moment.',
    );
    expect(screen.getAllByTestId('tag').map((tag) => tag.textContent)).toEqual(['b@x.com', 'c@x.com']);
  });

  it('will not send while an invalid address is listed', () => {
    openPanel(tags(['a@x.com', true], ['"user@example.com")', false]));

    expect((sendButton() as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole('alert').textContent).toBe(
      '1 invalid address is marked in red. Fix or remove it to send invites.',
    );
    fireEvent.click(sendButton());
    expect(usersApi.inviteUsers).not.toHaveBeenCalled();
  });
});

describe('importing a file', () => {
  it('refuses a file that is not CSV or Excel, whatever the picker allowed', async () => {
    openPanel([]);

    await importFile(csvFile('people.txt', 'a@x.com\n'));

    expect(toasts()).toHaveLength(1);
    expect(toasts()[0]).toMatchObject({
      variant: 'error',
      description: 'Only .csv, .xlsx and .xls files can be imported.',
    });
    expect(useUsersStore.getState().inviteEmails).toEqual([]);
  });

  it('marks a formula cell split at its comma as invalid', async () => {
    openPanel([]);

    await importFile(csvFile('people.csv', 'email\na@x.com\n=HYPERLINK("http://evil","user@example.com")\n'));

    await waitFor(() => expect(useUsersStore.getState().inviteEmails.length).toBeGreaterThan(0));
    const listed = useUsersStore.getState().inviteEmails;
    expect(listed.find((t) => t.value === 'a@x.com')?.isValid).toBe(true);
    const fromFormula = listed.filter((t) => t.value.includes('user@example.com'));
    expect(fromFormula.length).toBeGreaterThan(0);
    expect(fromFormula.every((t) => t.isValid === false)).toBe(true);
    expect((sendButton() as HTMLButtonElement).disabled).toBe(true);
  });

  it('counts an over-long address among the invalid ones', async () => {
    openPanel([]);
    const long = `${'a'.repeat(250)}@example.com`;

    await importFile(csvFile('people.csv', `a@x.com\n${long}\n`));

    await waitFor(() => expect(toasts()).toHaveLength(2));
    const warning = toasts().find((t) => t.variant === 'warning');
    expect(warning?.title).toBe('1 invalid, 0 duplicate address(es)');
    expect(warning?.description).toBe('1 entry longer than 254 characters was left out.');
    expect(toasts().every((t) => t.placement === 'top')).toBe(true);
  });

  it('shows a plain message, not the parser error, for a file it cannot read', async () => {
    xlsxRead.fail = new Error('Unsupported ZIP encryption');
    openPanel([]);

    await importFile(csvFile('people.xlsx', 'not really a workbook'));

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0]).toMatchObject({
      variant: 'error',
      title: 'Import failed',
      description: 'Could not read the file. Upload a valid CSV or Excel file.',
    });
  });

  it('keeps its own message when the file has no addresses', async () => {
    openPanel([]);

    await importFile(csvFile('people.csv', 'name\nAlice\n'));

    await waitFor(() => expect(toasts()).toHaveLength(1));
    expect(toasts()[0].description).toBe('No email addresses found in the file');
  });
});
