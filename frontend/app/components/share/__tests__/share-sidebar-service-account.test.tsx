/** A service account is marked in the share window, both as a suggestion and once it has access, so it cannot pass for a colleague. */
import React from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div>loading</div> }));
vi.mock('@/app/components/team', () => ({ CreateTeamForm: () => null }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));
vi.mock('@/config', async () => ({ useAuthStore: (sel: (s: unknown) => unknown) => sel({ user: { id: 'me' } }) }));
vi.mock('../api', () => ({ ShareCommonApi: { listUserTeams: vi.fn(async () => []), getAllUsers: vi.fn(async () => []) } }));

import { ShareSidebar } from '../share-sidebar';
import type { ShareAdapter } from '../types';

beforeEach(installBrowserShims);
afterEach(cleanup);

it('marks service accounts and nobody else', async () => {
  const adapter: ShareAdapter = {
    entityType: 'collection',
    entityId: 'kb1',
    sidebarTitle: 'Share collection',
    supportsRoles: true,
    supportsTeams: false,
    getSharedMembers: async () => [
      { id: 'm1', type: 'user', name: 'Release digest', role: 'READER', isOwner: false, isCurrentUser: false, isServiceAccount: true },
      { id: 'm2', type: 'user', name: 'Ann', role: 'READER', isOwner: false, isCurrentUser: false },
    ],
    getSharingUsersPaginated: async () => ({
      users: [
        { id: 'u1', name: 'Nightly sync', isInOrg: true, isServiceAccount: true },
        { id: 'u2', name: 'Ben', isInOrg: true },
      ],
      totalCount: 2,
    }),
    share: vi.fn(),
    removeMember: vi.fn(),
  };
  renderInTheme(<ShareSidebar open onOpenChange={vi.fn()} adapter={adapter} />);
  await screen.findByText('Ann');
  await screen.findByText('Ben');
  const marked = screen.getAllByText('Service account').map((b) => b.previousElementSibling?.textContent);
  expect(marked.sort()).toEqual(['Nightly sync', 'Release digest']);

  // Picked, it leaves the list for the search box: the mark goes with it.
  fireEvent.click(screen.getByText('Nightly sync'));
  await screen.findByRole('button', { name: /Remove Nightly sync/i });
  expect(screen.getAllByText('Service account').map((b) => b.previousElementSibling?.textContent)).toContain('Nightly sync');
});
