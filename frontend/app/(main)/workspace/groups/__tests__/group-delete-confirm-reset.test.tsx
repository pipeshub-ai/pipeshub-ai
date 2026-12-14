import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

import en from '@/lib/i18n/locales/en-US.json';

// Delete lives in edit mode. The detail panel stays mounted while it is closed and while it shows another
// group, so a delete confirmation opened for one group must not come back on
// the next one: closing the panel (browser Back) or switching groups drops it.

const api = vi.hoisted(() => ({
  getGroup: vi.fn(),
  getGroupUsers: vi.fn(),
  deleteGroup: vi.fn(),
  updateGroup: vi.fn(),
  addUsersToGroups: vi.fn(),
  removeUsersFromGroups: vi.fn(),
}));
vi.mock('../api', () => ({ GroupsApi: api }));

// Every render of the confirmation, to catch one that is open on the wrong group even for a single commit.
const dialogRenders = vi.hoisted(() => [] as { open: boolean; message: string }[]);

// The panel stays mounted whatever `open` says, as the real one does between groups.
vi.mock('../../components', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../components')>();
  const ReactModule = await import('react');
  return {
    ...actual,
    WorkspaceRightPanel: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
    SearchableCheckboxDropdown: () => null,
    AvatarCell: () => null,
    PaginatedMembersList: ReactModule.forwardRef(() => null),
    ConfirmationDialog: (props: React.ComponentProps<typeof actual.ConfirmationDialog>) => {
      dialogRenders.push({ open: Boolean(props.open), message: String(props.message) });
      return <actual.ConfirmationDialog {...props} />;
    },
  };
});
vi.mock('../../hooks/use-paginated-user-options', () => ({
  usePaginatedUserOptions: () => ({
    options: [],
    isLoading: false,
    hasMore: false,
    onSearch: () => {},
    onLoadMore: () => {},
  }),
}));
vi.mock('@/config', () => ({
  useAuthStore: (select: (s: { user: null }) => unknown) => select({ user: null }),
}));

import { GroupDetailSidebar } from '../components/group-detail-sidebar';
import { useGroupsStore } from '../store';
import { installDomShims, renderInTheme, clearToasts } from '../../connectors/__tests__/fixtures';

const groupA = { _id: 'gA', name: 'Contractors', type: 'custom', orgId: 'o1', users: [] } as never;
const groupB = { _id: 'gB', name: 'Designers', type: 'custom', orgId: 'o1', users: [] } as never;
const confirmTitle = en.workspace.groups.actions.deleteConfirmTitle;

async function openConfirmationFor() {
  fireEvent.click(await screen.findByRole('button', { name: en.workspace.groups.edit.deleteButton }));
  expect(await screen.findByText(confirmTitle)).toBeTruthy();
}

beforeEach(() => {
  installDomShims();
  clearToasts();
  for (const fn of Object.values(api)) fn.mockReset();
  dialogRenders.length = 0;
  api.getGroupUsers.mockResolvedValue({ users: [], totalCount: 0 });
  useGroupsStore.setState({
    isDetailPanelOpen: true, isEditMode: true, detailGroup: groupA, editGroupName: 'Contractors', editAddUserIds: [],
  });
});

afterEach(() => {
  cleanup();
  useGroupsStore.setState({ isDetailPanelOpen: false, isEditMode: false, detailGroup: null });
});

describe('the delete confirmation in the group detail panel', () => {
  it('is gone when the panel closes and another group opens', async () => {
    renderInTheme(<GroupDetailSidebar />);
    await openConfirmationFor();

    act(() => useGroupsStore.setState({ isDetailPanelOpen: false }));
    act(() => useGroupsStore.setState({ isDetailPanelOpen: true, detailGroup: groupB }));

    await waitFor(() => expect(screen.queryByText(confirmTitle)).toBeNull());
    expect(api.deleteGroup).not.toHaveBeenCalled();
  });

  it('is gone when the panel switches to another group while open', async () => {
    renderInTheme(<GroupDetailSidebar />);
    await openConfirmationFor();

    act(() => useGroupsStore.setState({ detailGroup: groupB }));

    await waitFor(() => expect(screen.queryByText(confirmTitle)).toBeNull());
    expect(dialogRenders.filter((r) => r.open && r.message.includes('Designers'))).toEqual([]);
  });

  it('never renders open with an empty name when the panel closes', async () => {
    renderInTheme(<GroupDetailSidebar />);
    await openConfirmationFor();
    dialogRenders.length = 0;

    act(() => useGroupsStore.setState({ isDetailPanelOpen: false, detailGroup: null }));

    await waitFor(() => expect(screen.queryByText(confirmTitle)).toBeNull());
    expect(dialogRenders.filter((r) => r.open)).toEqual([]);
  });

  it('stays open after a failed delete so it can be retried', async () => {
    api.deleteGroup.mockRejectedValue(new Error('network down'));
    renderInTheme(<GroupDetailSidebar />);
    await openConfirmationFor();

    fireEvent.click(screen.getByRole('button', { name: en.workspace.groups.actions.deleteConfirmButton }));

    await waitFor(() => expect(api.deleteGroup).toHaveBeenCalledWith('gA'));
    expect(screen.getByText(confirmTitle)).toBeTruthy();
  });
});
