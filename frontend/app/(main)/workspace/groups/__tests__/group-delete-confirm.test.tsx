import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

import en from '@/lib/i18n/locales/en-US.json';
import type { Group } from '../types';

// Deleting a group takes its permissions away from every member at once and
// cannot be undone, so the row menu must ask before it deletes.

const GROUP: Group = {
  _id: '507f1f77bcf86cd799439013',
  name: 'Contractors',
  type: 'custom',
  orgId: '507f1f77bcf86cd799439012',
  userCount: 2,
  isDeleted: false,
  createdAt: '2026-11-01T00:00:00.000Z',
  updatedAt: '2026-11-01T00:00:00.000Z',
  slug: 'contractors',
};

const listGroups = vi.fn();
const deleteGroup = vi.fn();

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isProfileInitialized: boolean; profile: null }) => unknown) =>
    selector({ isAdmin: true, isProfileInitialized: true, profile: null }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isProfileInitialized: boolean }) => s.isProfileInitialized,
}));

// Stable across renders: the page's fetch callback depends on addToast.
vi.mock('@/lib/store/toast-store', () => {
  const state = { addToast: vi.fn() };
  return { useToastStore: (selector: (s: typeof state) => unknown) => selector(state) };
});

vi.mock('../api', () => ({
  GroupsApi: {
    listGroups: (...a: unknown[]) => listGroups(...a),
    deleteGroup: (...a: unknown[]) => deleteGroup(...a),
  },
}));

vi.mock('../components/create-group-sidebar', () => ({ CreateGroupSidebar: () => null }));
vi.mock('../components/group-detail-sidebar', () => ({ GroupDetailSidebar: () => null }));

import GroupsPage from '../groupsPage';

// jsdom has no matchMedia; the row menu needs it to size its touch targets.
Object.defineProperty(window, 'matchMedia', {
  configurable: true,
  writable: true,
  value: (query: string) => ({
    matches: false,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
  }),
});

const actions = en.workspace.groups.actions;

async function clickRowDelete() {
  fireEvent.click(await screen.findByRole('button', { name: en.common.moreOptions }));
  fireEvent.click(await screen.findByText(actions.delete));
}

describe('Groups page — deleting a group from the row menu', () => {
  beforeEach(() => {
    listGroups.mockResolvedValue({ groups: [GROUP], totalCount: 1 });
    deleteGroup.mockResolvedValue(undefined);
    render(
      <Theme>
        <GroupsPage />
      </Theme>,
    );
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    vi.restoreAllMocks();
  });

  it('asks first and deletes nothing until confirmed', async () => {
    await clickRowDelete();

    expect(await screen.findByText(actions.deleteConfirmTitle)).toBeTruthy();
    expect(deleteGroup).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: actions.deleteConfirmButton }));

    await waitFor(() => expect(deleteGroup).toHaveBeenCalledWith(GROUP._id));
  });

  it('deletes nothing when cancelled', async () => {
    await clickRowDelete();
    await screen.findByText(actions.deleteConfirmTitle);

    fireEvent.click(screen.getByRole('button', { name: en.common.cancel }));

    await waitFor(() => expect(screen.queryByText(actions.deleteConfirmTitle)).toBeNull());
    expect(deleteGroup).not.toHaveBeenCalled();
  });

  it('puts keyboard focus back on the row menu button after cancel', async () => {
    // jsdom lays nothing out; the focus-return hook only refocuses rendered elements.
    vi.spyOn(Element.prototype, 'getClientRects').mockReturnValue([{}] as unknown as DOMRectList);
    const menuButton = await screen.findByRole('button', { name: en.common.moreOptions });
    fireEvent.click(menuButton);
    // A keyboard user has the menu item focused when they choose it.
    const item = (await screen.findByText(actions.delete)).closest<HTMLElement>('[role="menuitem"]')!;
    item.focus();
    fireEvent.click(item);
    await screen.findByText(actions.deleteConfirmTitle);

    fireEvent.click(screen.getByRole('button', { name: en.common.cancel }));

    await waitFor(() => expect(document.activeElement).toBe(menuButton));
  });
});
