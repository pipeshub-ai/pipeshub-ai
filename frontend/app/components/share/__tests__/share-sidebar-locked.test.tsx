import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => null }));
vi.mock('@/app/components/team', () => ({ CreateTeamForm: () => null }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock('@/config', async () => ({ useAuthStore: (sel: (s: unknown) => unknown) => sel({ user: { id: 'me' } }) }));

import { ShareSidebar } from '../share-sidebar';
import type { ShareAdapter, SharedMember } from '../types';

const member = (id: string, name: string, extra: Partial<SharedMember> = {}): SharedMember => ({
  id, type: 'user', name, email: `${id}@x.com`, role: 'OWNER', isOwner: true, isCurrentUser: false, ...extra,
});

const adapter: ShareAdapter = {
  entityType: 'collection',
  entityId: 'kb1',
  sidebarTitle: 'Share Collection',
  supportsRoles: true,
  supportsTeams: false,
  roleOptions: {
    roles: ['OWNER', 'WRITER', 'READER'],
    labels: {
      OWNER: { label: 'Full access', description: '' },
      WRITER: { label: 'Can edit', description: '' },
      READER: { label: 'Can view', description: '' },
    },
  },
  getSharedMembers: vi.fn().mockResolvedValue([
    member('creator', 'Cora Creator', { isLocked: true }),
    member('me', 'Mia Me', { isCurrentUser: true }),
    member('other', 'Otto Other'),
  ]),
  share: vi.fn(),
  removeMember: vi.fn(),
  getSharingUsersPaginated: vi.fn().mockResolvedValue({ users: [], totalCount: 0 }),
};

beforeEach(() => installBrowserShims());
afterEach(cleanup);

describe('share sidebar: a locked member', () => {
  it('shows the creator as Owner with no role menu to another owner, and keeps the menu on other owners', async () => {
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter} />);
    await screen.findByText('Cora Creator');
    // Only Otto's row offers a role menu: the creator's row and your own row do not.
    expect(screen.getAllByRole('button', { name: /Full access/ })).toHaveLength(1);
    expect(screen.getAllByText('Owner')).toHaveLength(2);
  });
});
