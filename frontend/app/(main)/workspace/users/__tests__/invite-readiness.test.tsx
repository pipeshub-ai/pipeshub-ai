import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, act, fireEvent, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

// What the Invite button asks before it opens the panel: email first, then an embedding model.
const push = vi.hoisted(() => vi.fn());
// The address bar: the page reads it through useSearchParams, the same object until the address changes.
let url = '';
let params = { url: '', value: new URLSearchParams() };
vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push }),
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

const smtp = vi.hoisted(() => ({ isConfigured: vi.fn(async () => true) }));
vi.mock('../../mail/api', () => ({ SmtpApi: smtp }));
vi.mock('../../profile/api', () => ({ ProfileApi: {} }));

const isInviteReady = vi.hoisted(() => vi.fn(async () => true));
vi.mock('../api', () => ({
  UsersApi: {
    fetchMergedUsers: async () => ({ users: [], totalCount: 0 }),
    findListedUser: async () => null,
    isInviteReady,
  },
}));

vi.mock('../components', () => ({
  InviteUsersSidebar: () => null,
  UserProfileSidebar: () => null,
}));

import UsersPage from '../page';
import { useUsersStore } from '../store';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';

const page = () => (
  <Theme>
    <UsersPage />
  </Theme>
);

const pressInvite = async () => {
  render(page());
  await act(async () => undefined);
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: /^invite$/i }));
  });
};

describe('Users page — Invite asks what an invitation needs before the panel opens', () => {
  beforeEach(() => {
    push.mockReset();
    url = '';
    isInviteReady.mockReset().mockResolvedValue(true);
    smtp.isConfigured.mockReset().mockResolvedValue(true);
    useSetupRequiredStore.getState().dismiss?.();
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

  it('opens the panel when email is set and an embedding model is set up', async () => {
    await pressInvite();
    expect(isInviteReady).toHaveBeenCalledTimes(1);
    expect(push).toHaveBeenCalledWith('/workspace/users/?panel=invite');
  });

  it('opens no panel while no embedding model is set up (its card is already open)', async () => {
    isInviteReady.mockResolvedValue(false);
    await pressInvite();
    expect(isInviteReady).toHaveBeenCalledTimes(1);
    expect(push).not.toHaveBeenCalled();
  });

  it('opens no invite panel when the answer comes after another panel was chosen', async () => {
    let answer: (ready: boolean) => void = () => undefined;
    isInviteReady.mockImplementation(() => new Promise<boolean>((resolve) => (answer = resolve)));
    const { rerender } = render(page());
    await act(async () => undefined);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^invite$/i }));
    });
    url = 'panel=profile&userId=9';
    await act(async () => rerender(page()));
    await act(async () => answer(true));
    expect(push).not.toHaveBeenCalled();
  });

  it('asks for email first, and does not ask about the embedding model until email is set', async () => {
    smtp.isConfigured.mockResolvedValue(false);
    await pressInvite();
    expect(isInviteReady).not.toHaveBeenCalled();
    expect(push).not.toHaveBeenCalled();
    expect(useSetupRequiredStore.getState().missing).toEqual(['smtp']);
  });
});
