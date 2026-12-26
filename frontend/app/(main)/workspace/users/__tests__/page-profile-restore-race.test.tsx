import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, act } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

import type { User } from '../types';

function user(id: string, name: string): User {
  return { id, userId: id, name, email: `${name.toLowerCase()}@example.com`, hasLoggedIn: true, isActive: true } as User;
}

// The address bar: the page reads it through useSearchParams (the same object until the address changes, as Next
// gives it), and Invite or a row changes it.
let url = '';
let params = { url: '', value: new URLSearchParams() };
const lookup: { resolve: (u: User | null) => void } = { resolve: () => undefined };

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => {
    if (params.url !== url) params = { url, value: new URLSearchParams(url) };
    return params.value;
  },
}));

vi.mock('@/config', () => ({
  useAuthStore: (selector: (s: { user: null }) => unknown) => selector({ user: null }),
  UsersPageHeaderActions: () => null,
  useMemberAccountActions: () => ({ action: () => false, dialog: null }),
  useUserRowExtras: () => ({ memberActions: () => [], element: null }),
}));

vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isProfileInitialized: boolean; profile: null }) => unknown) =>
    selector({ isAdmin: true, isProfileInitialized: true, profile: null }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isProfileInitialized: boolean }) => s.isProfileInitialized,
}));

const addToast = vi.hoisted(() => vi.fn());
vi.mock('@/lib/store/toast-store', () => ({
  useToastStore: (selector: (s: { addToast: () => void }) => unknown) => selector({ addToast }),
}));

vi.mock('../api', () => ({
  UsersApi: {
    // The person the address names is on no page of the list: the page looks them up.
    fetchMergedUsers: async () => ({ users: [user('1', 'Alice')], totalCount: 1 }),
    findListedUser: () => new Promise<User | null>((resolve) => (lookup.resolve = resolve)),
  },
}));

vi.mock('../../mail/api', () => ({ SmtpApi: { isConfigured: vi.fn(async () => true) } }));
vi.mock('../../profile/api', () => ({ ProfileApi: {} }));

vi.mock('../components', () => ({
  InviteUsersSidebar: () => null,
  UserProfileSidebar: () => null,
}));

import UsersPage from '../page';
import { useUsersStore } from '../store';

const page = () => (
  <Theme>
    <UsersPage />
  </Theme>
);

describe('Users page — a profile opened from the address while its person is looked up', () => {
  beforeEach(() => {
    url = 'panel=profile&userId=9';
    useUsersStore.setState({
      searchQuery: '',
      page: 1,
      users: [],
      totalCount: 0,
      error: null,
      isLoading: false,
      isInvitePanelOpen: false,
      isProfilePanelOpen: false,
      profileUser: null,
    } as never);
  });
  afterEach(() => cleanup());

  it('Invite chosen meanwhile: the lookup answering late opens no profile beside it', async () => {
    const { rerender } = render(page());
    await act(async () => undefined);
    url = 'panel=invite';
    await act(async () => rerender(page()));
    expect(useUsersStore.getState().isInvitePanelOpen).toBe(true);
    await act(async () => lookup.resolve(user('9', 'Ivan')));
    expect(useUsersStore.getState().isInvitePanelOpen).toBe(true);
    expect(useUsersStore.getState().isProfilePanelOpen).toBe(false);
  });

  it('nothing chosen meanwhile: the lookup opens the profile the address names', async () => {
    render(page());
    await act(async () => undefined);
    await act(async () => lookup.resolve(user('9', 'Ivan')));
    expect(useUsersStore.getState().isProfilePanelOpen).toBe(true);
    expect(useUsersStore.getState().profileUser?.userId).toBe('9');
  });

  it('says so when the address names nobody', async () => {
    render(page());
    await act(async () => undefined);
    await act(async () => lookup.resolve(null));
    expect(useUsersStore.getState().isProfilePanelOpen).toBe(false);
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ title: 'This person was not found' }));
  });
});
