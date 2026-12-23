import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

import type { User } from '../types';
import type { BulkResult } from '../api';

function user(id: string, name: string): User {
  return { id, userId: id, name, email: `${name.toLowerCase()}@example.com`, hasLoggedIn: true, isActive: true, role: 'Member' } as User;
}

const USERS = [user('u1', 'Alice'), user('u2', 'Bob'), user('u3', 'Carol')];
const bulkRemoveUsers = vi.fn<(ids: string[]) => Promise<BulkResult>>();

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
    fetchMergedUsers: vi.fn(async () => ({ users: USERS, totalCount: USERS.length })),
    bulkRemoveUsers: (ids: string[]) => bulkRemoveUsers(ids),
  },
}));

vi.mock('../../mail/api', () => ({ SmtpApi: { isConfigured: vi.fn(async () => true) } }));
vi.mock('../../profile/api', () => ({ ProfileApi: {} }));
vi.mock('../components', () => ({
  InviteUsersSidebar: () => null,
  UserProfileSidebar: () => null,
}));

import UsersPage from '../page';
import { UsersApi } from '../api';
import { useUsersStore } from '../store';
import { useToastStore } from '@/lib/store/toast-store';

const shown = () =>
  useToastStore
    .getState()
    .toasts.filter((t) => !t.isExiting)
    .map((t) => ({ variant: t.variant, title: t.title, description: t.description }));

async function removeSelected(ids: string[]) {
  render(
    <Theme>
      <UsersPage />
    </Theme>
  );
  await waitFor(() => expect(useUsersStore.getState().users).toHaveLength(3));
  await act(async () => {
    useUsersStore.getState().setSelectedUsers(new Set(ids));
  });
  fireEvent.click(await screen.findByRole('button', { name: /Remove from workspace/i }));
  // Asks first, saying how many people and what is lost.
  const dialog = await screen.findByRole('alertdialog', { name: ids.length === 1 ? 'Remove 1 user?' : `Remove ${ids.length} users?` });
  expect(dialog.textContent).toContain("This can't be undone.");
  expect(bulkRemoveUsers).not.toHaveBeenCalled();
  fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
  await waitFor(() => expect(bulkRemoveUsers).toHaveBeenCalledWith(ids));
}

describe('Users page — bulk remove', () => {
  beforeEach(() => {
    bulkRemoveUsers.mockReset();
    useToastStore.getState().clearAll();
    useUsersStore.setState({ users: [], totalCount: 0, selectedUsers: new Set(), page: 1 });
  });
  afterEach(() => cleanup());

  it('shows one toast naming who was not removed and why, and keeps them selected', async () => {
    bulkRemoveUsers.mockResolvedValue({
      succeeded: 2,
      failed: [{ id: 'u2', message: 'Cannot remove the account owner' }],
    });

    await removeSelected(['u1', 'u2', 'u3']);

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: 'Failed to remove 1 user',
          description: '2 users removed from workspace. Bob: Cannot remove the account owner.',
        },
      ])
    );
    expect([...useUsersStore.getState().selectedUsers]).toEqual(['u2']);
  });

  it('shows the success toast and clears the selection when everyone was removed', async () => {
    bulkRemoveUsers.mockResolvedValue({ succeeded: 2, failed: [] });

    await removeSelected(['u1', 'u3']);

    await waitFor(() =>
      expect(shown()).toEqual([
        { variant: 'success', title: '2 users removed from workspace', description: undefined },
      ])
    );
    expect(useUsersStore.getState().selectedUsers.size).toBe(0);
  });

  it('says nothing, and keeps the selection, when no call was answered (signed out or cancelled)', async () => {
    bulkRemoveUsers.mockResolvedValue({ succeeded: 0, failed: [] });

    await removeSelected(['u1', 'u3']);
    await act(async () => {});

    expect(shown()).toEqual([]);
    expect([...useUsersStore.getState().selectedUsers].sort()).toEqual(['u1', 'u3']);
  });

  it('leaves the selection made on another page alone when the result arrives after a page change', async () => {
    let settle: (r: BulkResult) => void = () => {};
    bulkRemoveUsers.mockReturnValue(new Promise<BulkResult>((r) => { settle = r; }));

    await removeSelected(['u1', 'u2']);
    await act(async () => {
      useUsersStore.getState().setPage(2);
    });
    await act(async () => {
      useUsersStore.getState().setSelectedUsers(new Set(['u3']));
    });
    await act(async () => {
      settle({ succeeded: 1, failed: [{ id: 'u2', message: 'Cannot remove the account owner' }] });
    });

    await waitFor(() =>
      expect(shown()).toEqual([
        {
          variant: 'error',
          title: 'Failed to remove 1 user',
          description: '1 user removed from workspace. Bob: Cannot remove the account owner.',
        },
      ])
    );
    expect([...useUsersStore.getState().selectedUsers]).toEqual(['u3']);
  });

  it('refreshes the page the user moved to, not the one the action started on', async () => {
    let settle: (r: BulkResult) => void = () => {};
    bulkRemoveUsers.mockReturnValue(new Promise<BulkResult>((r) => { settle = r; }));
    const fetchMergedUsers = vi.mocked(UsersApi.fetchMergedUsers);

    await removeSelected(['u1']);
    await act(async () => {
      useUsersStore.getState().setPage(2);
    });
    await waitFor(() => expect(fetchMergedUsers.mock.lastCall?.[0]).toMatchObject({ page: 2 }));
    const callsBefore = fetchMergedUsers.mock.calls.length;
    await act(async () => {
      settle({ succeeded: 1, failed: [] });
    });

    await waitFor(() => expect(fetchMergedUsers.mock.calls.length).toBeGreaterThan(callsBefore));
    expect(fetchMergedUsers.mock.lastCall?.[0]).toMatchObject({ page: 2 });
  });
});
