import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useUserStore } from '@/lib/store/user-store';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/components/team', () => ({ CreateTeamForm: () => null }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
// GET /users/:id answers a document keyed by `_id`, so the auth store's user has no `id`.
vi.mock('@/config', async () => ({ useAuthStore: (sel: (s: unknown) => unknown) => sel({ user: { _id: 'owner' } }) }));

import { ShareSidebar } from '../share-sidebar';
import { ShareCommonApi } from '../api';
import type { ShareAdapter } from '../types';

const USERS = [
  { id: 'owner', name: 'Olive Owner', email: 'o@x.com', isInOrg: true },
  { id: 'u2', name: 'Rita Reader', email: 'r@x.com', isInOrg: true },
];

const adapter: ShareAdapter = {
  entityType: 'connector',
  entityId: 'c1',
  sidebarTitle: 'Share',
  supportsRoles: false,
  supportsTeams: false,
  getSharedMembers: vi.fn().mockResolvedValue([]),
  share: vi.fn().mockResolvedValue(undefined),
  removeMember: vi.fn(),
  getSharingUsersPaginated: vi.fn().mockResolvedValue({ users: USERS, totalCount: 2 }),
};

beforeEach(() => {
  installBrowserShims();
  useUserStore.setState({ profile: { userId: 'owner' } as never });
});
afterEach(cleanup);

describe('share sidebar suggestions', () => {
  it('never suggests the signed-in user', async () => {
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter} />);
    expect(await screen.findByText('Rita Reader')).toBeTruthy();
    expect(screen.queryByText('Olive Owner')).toBeNull();
  });
});

describe('share sidebar without permission to share', () => {
  const member = { id: 'u2', type: 'user' as const, name: 'Rita Reader', email: 'r@x.com', role: 'READER' as const, isOwner: false };
  const removeOnly: ShareAdapter = {
    ...adapter,
    canAdd: false,
    notice: 'You can still remove people who have access.',
    getSharedMembers: vi.fn().mockResolvedValue([member]),
    getSharingUsersPaginated: vi.fn().mockResolvedValue({ users: [...USERS, { id: 'u3', name: 'Sam Suggested', email: 's@x.com', isInOrg: true }], totalCount: 3 }),
  };

  it('lists who has access with no way to add anyone', async () => {
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={removeOnly} />);
    expect(await screen.findByText('Rita Reader')).toBeTruthy();
    expect(screen.getByText('You can still remove people who have access.')).toBeTruthy();
    expect(screen.queryByText('Sam Suggested')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    expect(screen.queryByRole('combobox')).toBeNull();
    expect(screen.queryByRole('textbox')).toBeNull();
  });

  it('shows who has access without waiting for the people and team reads it does not need', async () => {
    // A slow or stuck suggestions read must not hide the list someone came to remove people from.
    const never = () => new Promise<never>(() => undefined);
    const getSharingUsers = vi.fn(never);
    const getSharingUsersPaginated = vi.fn(never);
    const listUserTeams = vi.spyOn(ShareCommonApi, 'listUserTeams').mockImplementation(never);
    const unpaginated: ShareAdapter = { ...removeOnly, supportsTeams: true, getSharingUsersPaginated: undefined, getSharingUsers };
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={unpaginated} />);
    expect(await screen.findByText('Rita Reader')).toBeTruthy();
    expect(getSharingUsers).not.toHaveBeenCalled();
    expect(listUserTeams).not.toHaveBeenCalled();

    cleanup();
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={{ ...removeOnly, getSharingUsersPaginated }} />);
    expect(await screen.findByText('Rita Reader')).toBeTruthy();
    expect(getSharingUsersPaginated).not.toHaveBeenCalled();
    listUserTeams.mockRestore();
  });
});
