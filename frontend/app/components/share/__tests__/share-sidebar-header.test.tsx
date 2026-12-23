import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/team', () => ({ CreateTeamForm: () => null }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));
vi.mock('@/config', async () => ({ useAuthStore: (sel: (s: unknown) => unknown) => sel({ user: { id: 'me' } }) }));
const apiMock = vi.hoisted(() => ({ listUserTeams: vi.fn() }));
vi.mock('../api', () => ({ ShareCommonApi: apiMock }));

import { ShareSidebar } from '../share-sidebar';
import type { ShareAdapter } from '../types';

function adapter(): ShareAdapter {
  return {
    entityType: 'kb',
    entityId: 'kb1',
    sidebarTitle: 'Share project',
    supportsRoles: true,
    supportsTeams: true,
    getSharedMembers: vi.fn().mockResolvedValue([]),
    share: vi.fn(),
    removeMember: vi.fn().mockResolvedValue({ removed: true }),
    getSharingUsersPaginated: vi.fn().mockResolvedValue({ users: [], totalCount: 0 }),
  };
}

beforeEach(() => {
  installBrowserShims();
  vi.clearAllMocks();
  apiMock.listUserTeams.mockResolvedValue([{ id: 't1', name: 'Design team', memberCount: 3 }]);
});
afterEach(cleanup);

describe('share sidebar settings and search', () => {
  it('draws the settings it is given above the search, so who can find the thing is read before adding people', async () => {
    renderInTheme(
      <ShareSidebar
        open
        onOpenChange={() => undefined}
        adapter={adapter()}
        headerContent={<div data-testid="sharing-settings">Who can find this project</div>}
      />,
    );
    await screen.findByText('Design team');
    const settings = screen.getByTestId('sharing-settings');
    const search = screen.getByRole('textbox', { name: 'Emails, teams or names (separated by commas)' });
    expect(settings.compareDocumentPosition(search) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(settings.compareDocumentPosition(screen.getByText('Design team')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('asks the browser not to offer saved addresses over the people search', async () => {
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={adapter()} />);
    await screen.findByText('Design team');
    expect(screen.getByRole('textbox', { name: 'Emails, teams or names (separated by commas)' }).getAttribute('autocomplete')).toBe('off');
  });
});
