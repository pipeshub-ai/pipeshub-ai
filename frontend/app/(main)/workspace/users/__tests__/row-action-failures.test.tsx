/**
 * Row actions on the users page say why the server refused them: the server's
 * reason under the action's own title, with the reference.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AxiosError, AxiosHeaders } from 'axios';
import '@/lib/__tests__/test-i18n';
import { processError } from '@/lib/api/api-error';

import type { User } from '../types';

const PENDING = {
  id: 'p1',
  userId: 'p1',
  name: '',
  email: 'pat@example.com',
  hasLoggedIn: false,
  isActive: true,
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
vi.mock('../../profile/api', () => ({ ProfileApi: {} }));
vi.mock('../components', () => ({
  InviteUsersSidebar: () => null,
  UserProfileSidebar: () => null,
}));

// The real menu is a Radix popover; plain buttons keep the test on what the actions do.
vi.mock('../../components', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../components')>();
  return {
    ...actual,
    EntityRowActionMenu: ({ actions }: { actions: (false | { label: string; onClick?: () => void })[] }) => (
      <div>
        {actions.filter(Boolean).map((a) =>
          a ? (
            <button key={a.label} type="button" onClick={() => a.onClick?.()}>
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
