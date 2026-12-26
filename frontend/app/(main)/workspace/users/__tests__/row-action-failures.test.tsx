/**
 * Row actions on the users page say why the server refused them: the server's
 * reason under the action's own title, with the reference.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AxiosError, AxiosHeaders } from 'axios';
import '@/lib/__tests__/test-i18n';
import { processError } from '@/lib/api/api-error';

import type { User, UsersFilter } from '../types';

const PENDING = {
  id: 'p1',
  userId: 'p1',
  name: '',
  email: 'pat@example.com',
  hasLoggedIn: false,
  // As the server sends it for someone who has never signed in
  isActive: false,
  role: 'Member',
} as User;

const resendInvite = vi.fn<(id: string) => Promise<void>>();
const deleteUser = vi.fn<(id: string) => Promise<void>>();

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock('@/config', () => ({
  useAuthStore: (selector: (s: { user: null }) => unknown) => selector({ user: null }),
  UsersPageHeaderActions: () => null,
  useMemberAccountActions: () => ({ action: () => false, dialog: null }),
}));

vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isProfileInitialized: boolean; profile: null }) => unknown) =>
    selector({ isAdmin: true, isProfileInitialized: true, profile: null }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isProfileInitialized: boolean }) => s.isProfileInitialized,
}));

vi.mock('../api', () => ({
  UsersApi: {
    fetchMergedUsers: vi.fn(async () => ({ users: [PENDING], totalCount: 1 })),
    resendInvite: (id: string) => resendInvite(id),
    deleteUser: (id: string) => deleteUser(id),
  },
}));

vi.mock('../../mail/api', () => ({ SmtpApi: { isConfigured: vi.fn(async () => true) } }));
vi.mock('../../profile/api', () => ({ ProfileApi: { updateUser: vi.fn(async () => ({})) } }));
vi.mock('../components', () => ({
  InviteUsersSidebar: () => null,
  UserProfileSidebar: () => null,
}));

// The real menu is a Radix popover; plain buttons keep the test on what the actions do.
vi.mock('../../components', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../components')>();
  return {
    ...actual,
    EntityRowActionMenu: ({ actions }: { actions: (false | { label: string; onClick?: () => void; subMenu?: { onValueChange: (v: string) => void } })[] }) => (
      <div>
        {actions.filter(Boolean).map((a) =>
          a ? (
            <button key={a.label} type="button" onClick={() => (a.subMenu ? a.subMenu.onValueChange('Admin') : a.onClick?.())}>
              {`row:${a.label}`}
            </button>
          ) : null
        )}
      </div>
    ),
  };
});

import UsersPage from '../page';
import { useUsersStore } from '../store';
import { UsersApi } from '../api';
import { ProfileApi } from '../../profile/api';
import { useToastStore } from '@/lib/store/toast-store';

function refusal(message: string) {
  const error = new AxiosError('Request failed with status code 400');
  error.response = {
    status: 400,
    statusText: '',
    data: { error: { code: 'HTTP_BAD_REQUEST', message, requestId: 'req-3' } },
    headers: new AxiosHeaders(),
    config: { headers: new AxiosHeaders() },
  } as never;
  return processError(error as AxiosError<never>);
}

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => [t.variant, t.title, t.description]);

function renderPage() {
  render(
    <Theme>
      <UsersPage />
    </Theme>
  );
}

describe('Users page — row actions the server refuses', () => {
  beforeEach(() => {
    resendInvite.mockReset();
    deleteUser.mockReset();
    useToastStore.getState().clearAll();
    useUsersStore.setState({ users: [], totalCount: 0, selectedUsers: new Set() });
  });
  afterEach(() => cleanup());

  it('resend invite shows the reason', async () => {
    resendInvite.mockRejectedValue(refusal('SMTP is not configured'));
    renderPage();

    fireEvent.click(await screen.findByText('row:Resend invite'));

    await waitFor(() =>
      expect(shown()).toEqual([['error', 'Failed to resend invite', 'SMTP is not configured. Reference: req-3']])
    );
  });

  it('a pending invite can be edited, and ticked ones offer the invite actions, not removal', async () => {
    renderPage();
    expect(await screen.findByText('row:Edit invite')).toBeTruthy();

    fireEvent.click(screen.getByRole('checkbox', { name: 'pat@example.com' }));
    expect(await screen.findByRole('button', { name: /^(?!row:).*Cancel invite/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Remove from workspace/ })).toBeNull();

    // A search can hide the ticked row, so it is no longer ticked
    act(() => useUsersStore.getState().setSearchQuery('ada'));
    expect(useUsersStore.getState().selectedUsers.size).toBe(0);
    act(() => useUsersStore.getState().setSearchQuery(''));
  });

  it('a list that cannot be read says so and loads on "Try again"', async () => {
    vi.mocked(UsersApi.fetchMergedUsers).mockRejectedValueOnce(refusal('Down'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('row:Resend invite')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  });

  it('a pending person becomes admin only after a question, and the search stays', async () => {
    act(() => useUsersStore.getState().setSearchQuery('pat@'));
    renderPage();
    fireEvent.click(await screen.findByText('row:Change role'));
    const dialog = await screen.findByRole('alertdialog', { name: 'Change role?' });
    expect(ProfileApi.updateUser).not.toHaveBeenCalled();
    vi.mocked(UsersApi.fetchMergedUsers).mockClear();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Change role' }));
    await waitFor(() => expect(UsersApi.fetchMergedUsers).toHaveBeenCalled());
    expect(vi.mocked(UsersApi.fetchMergedUsers).mock.lastCall?.[0]).toMatchObject({ search: 'pat@' });
    act(() => useUsersStore.getState().setSearchQuery(''));
  });

  it('the Status filter keeps deactivated people out of Active and lists them on their own', async () => {
    renderPage();
    const asked = async (statuses: NonNullable<UsersFilter['statuses']>) => {
      act(() => useUsersStore.getState().setFilters({ statuses }));
      await act(async () => undefined);
      const { hasLoggedIn, isBlocked, isDisabled } = vi.mocked(UsersApi.fetchMergedUsers).mock.lastCall?.[0] ?? {};
      return { hasLoggedIn, isBlocked, isDisabled };
    };
    expect(await asked(['Active'])).toEqual({ hasLoggedIn: 'true', isBlocked: 'false', isDisabled: 'false' });
    expect(await asked(['Deactivated'])).toEqual({ isDisabled: 'true' });
    expect(await asked(['Active', 'Deactivated'])).toEqual({ hasLoggedIn: 'true', isBlocked: 'false', isDisabled: 'true' });
    expect(await asked(['Active', 'Pending', 'Blocked'])).toEqual({ isDisabled: 'false' });
    expect(await asked(['Active', 'Pending', 'Blocked', 'Deactivated'])).toEqual({});
    act(() => useUsersStore.getState().clearFilters());
  });

  it('steps back to the last page when the page it is on has nobody left', async () => {
    useUsersStore.setState({ page: 2, limit: 10 });
    vi.mocked(UsersApi.fetchMergedUsers).mockResolvedValueOnce({ users: [], totalCount: 10 });
    renderPage();
    expect(await screen.findByText('row:Resend invite')).toBeTruthy();
    expect(useUsersStore.getState().page).toBe(1);
    useUsersStore.setState({ limit: 25 });
  });

  it('cancel invite shows the reason', async () => {
    deleteUser.mockRejectedValue(refusal('Invite already accepted'));
    renderPage();

    fireEvent.click(await screen.findByText('row:Cancel invite'));
    await screen.findByText('Cancel invite?');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel invite' }));

    await waitFor(() =>
      expect(shown()).toEqual([['error', 'Failed to cancel invite', 'Invite already accepted. Reference: req-3']])
    );
  });
});
